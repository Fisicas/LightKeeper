"""Acquisition engine: one background thread owns the spectrometer. The GUI talks to it only through queues.

States
  DISCONNECTED  no device             IDLE      connected, not scanning
  PREVIEW       live view, nothing stored
  DARK          dark set in progress (input must be covered)      LAMP  calibration acquisition
  AWAIT_UNCOVER pre-run darks done; waiting for the user to uncover the input and press Continue
  STANDBY       run armed, live view, waiting for the scheduled start (nothing stored)
  RECORDING     storing one row per time slot             BURST  storing every scan as well (fast burst)
  POST_RUN      recording finished; live view; waiting for post-run darks (or Skip)
Commands (tuples): connect(id, edc, nlc) | connect_serial(serial, edc, nlc, hint_id) | disconnect | preview(on, auto, int_ms)
                   lamp(kind, int_ms, n, lamp_name) | start(plan_dict) | resume(run_dir) | continue | stop | post_dark
                   finish | interrupt | quit
Run journal (0.2.0): run_state.json in the run folder is rewritten atomically at every state change and every data flush;
'resume' rebuilds a run from it (and run_metadata.json + the HDF5 files) after the recorder was stopped or crashed.
Each resumed stretch of recording is a new 'segment' (column in the blocks table); gaps are logged in events.csv.
Covered run darks use the whole integration ladder. An attended pause requires explicit cover and uncover confirmations.
Open-port night spectra are archived separately from covered detector darks.
Two kinds of burst (0.3.13): at the slot's own integration time the slots simply go on and every frame is saved too (an inline
raw window: no gap in 'blocks', no exposure command, no discarded frames); at another time, slots pause as before (_burst).
"""
from __future__ import annotations

import ctypes
import datetime as dt
import json
import math
import platform
import queue
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath

import h5py
import numpy as np

from . import VERSION
from . import background, clock, hotpix, runview
from .devices import PAIRED_BACKENDS, levels, open_by_serial, open_device, wavelength_digest
from .locations import remember_path, resolve_path
from .procs import read_json, recovery_deadline, restart_phase_ok, write_json_atomic
from .schedule import SETUP_FIELDS, RunPlan, burst_times, burst_us, dark_ladder_us, dark_scan_count, ladder_us, sun_events
from .schedule import DAY_SUFFIX, dark_session_seconds, first_day_label, following_day, night_background_window
from .storage import LOCAL_TZ, Events, Writer, iso_local, local_dt, mono_ns, now_local, unique_dir, wall_ns

# 16-bit defaults (Maya2000 Pro). 0.4.0: each device brings its own (devices.levels), scaled to its range; Engine.lv holds them.
SAT_LEVEL = 60000.0
STEP_DOWN_MAX = 55000.0
TARGET_HIGH = 40000.0
LOW_P995 = 15000.0
SD_MANTISSA_BITS = 10            # 0.4.0: per-slot SD rounded to 10 mantissa bits (0.05 %), far below its own uncertainty
N_LOW = 10
BACKOFF_UP_SLOTS = 30          # 0.3.9: slots in a row that must fit under TARGET_HIGH at the next longer time
AE_WINDOW_NM = (400.0, 1050.0)
DISCARD = 2
FORMAT_VERSION = 2               # 0.3.1: HDF5/run_metadata format; 0.1.0 files have no attribute = format 1
CLOCK_EVERY_NS = 3600 * 10 ** 9
STREAM_MIN_FRAMES = 8             # with at least this many frames per slot the frame loop never idles (see _record_slot)
GIL_SWITCH_S = 0.001              # how long the file thread can keep the frame loop waiting for Python (default 5 ms)
RAW_SUBMIT_FRAMES = 400           # hand frames to the file thread this often: one chunk at a time cost no frames in tests, 200 did
WRITE_BACKLOG_BYTES = 512 * 2 ** 20   # acquisition pauses, logged, if the disk falls this far behind; rows are never dropped
MAX_HOT_PIXEL_SCANS = 200         # scans kept in memory for the hot-pixel search of a long dark set
NIGHT_PROMPT_S = 600


JOURNAL_FIELDS = ("stop_req", "dark_pause_from", "dark_resume_int_us", "dark_target", "post_wait_ns", "post_uncover", "series_cancelled",
                  "recovery_until_local", "next_day_dir", "next_day_plan", "night_window_reported",
                  "night_prompt_deadline", "night_answer")


def _backoff_meta(plan, lv=None):
    if plan.auto_exposure or plan.backoff_step_ms <= 0:
        return None
    lv = lv or levels()
    return dict(step_ms=plan.backoff_step_ms, min_ms=plan.backoff_min_ms, from_ms=plan.int_ms, step_down_at=lv["step_down"],
                step_up_below=lv["target_high"], step_up_after_slots=BACKOFF_UP_SLOTS)


def round_mantissa(a, bits=SD_MANTISSA_BITS):
    """float32 copy of a with the mantissa rounded to `bits` bits (relative error <= 2**-(bits+1)). Compresses far better;
    readers see ordinary float32."""
    a = np.ascontiguousarray(a, dtype=np.float32)
    i = a.view(np.uint32)
    drop = 23 - bits
    r = ((i + np.uint32(1 << (drop - 1))) >> np.uint32(drop)) << np.uint32(drop)
    r = np.where(np.isfinite(a), r, i).astype(np.uint32)
    return r.view(np.float32)


def despiked(y):
    """3-pixel running minimum: single hot pixels (which grow with integration time) cannot drive auto-exposure."""
    return np.minimum(np.minimum(y[:-2], y[1:-1]), y[2:])


def prevent_sleep(on: bool):
    if sys.platform.startswith("linux"):
        from .linux import prevent_sleep as inhibit
        inhibit(on)
        return
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x00000001 if on else 0))
    except Exception:
        pass


def time_sync_status() -> str:
    if sys.platform.startswith("linux"):
        try:
            r = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized"], capture_output=True, text=True, timeout=3)
            return r.stdout.strip() if r.returncode == 0 else "Linux time service status unavailable"
        except (OSError, subprocess.SubprocessError):
            return "Linux time service status unavailable"
    try:
        r = subprocess.run(["w32tm", "/query", "/status"], capture_output=True, text=True, timeout=10)
        return (r.stdout + r.stderr).strip()
    except Exception as e:
        return f"unavailable: {e!r}"


class Engine(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="LightKeeperEngine")
        self._report_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="LightKeeperReports")
        self._report_jobs = {}
        self.cmd: queue.Queue = queue.Queue()
        self.evt: queue.Queue = queue.Queue()
        self._clock_q: queue.Queue = queue.Queue()
        self.dev = None
        self.state = "DISCONNECTED"
        self.auto = True
        self.backoff = False     # 0.3.9: fixed exposure with back-off (set per run)
        self.low_count = 0
        self.lv = levels()       # 0.4.0: saturation and exposure thresholds of the open device
        self.darks: dict[int, np.ndarray] = {}
        self._quit = False
        self._last_scan_emit = 0
        self.ctx = None          # run context dict
        self.conn = None         # Serial and connection options, used to reopen the device after USB faults.

    # ---------------------------------------------------------------- plumbing
    def send(self, *command):
        self.cmd.put(command)

    def emit(self, typ, **kw):
        self.evt.put(dict(type=typ, **kw))

    def log(self, event, detail=""):
        line = self.ctx["events"](event, detail) if self.ctx else f"[{now_local():%H:%M:%S}] {event}: {detail}"
        self.emit("log", text=line)

    def set_state(self, s, detail=""):
        self.state = s
        self.emit("state", state=s, detail=detail)
        if self.ctx is not None:
            self._save_state()

    def emit_scan(self, y, force=False):
        t = mono_ns()
        if force or t - self._last_scan_emit > 100_000_000:
            self._last_scan_emit = t
            self.emit("scan", y=y.astype(np.float32), int_us=self.dev.int_us, t_ns=wall_ns())

    # ---------------------------------------------------------------- thread main
    def run(self):
        sys.setswitchinterval(GIL_SWITCH_S)
        while not self._quit:
            try:
                self._drain()
                if self.dev is None or self.state in ("IDLE", "DISCONNECTED"):
                    time.sleep(0.03); continue
                if self.state in ("RECORDING", "BURST"):
                    self._record_slot()
                elif self.state == "ROLLOVER":
                    if time.monotonic() >= self.ctx.get("retry_rollover_at", 0):
                        self.ctx["retry_rollover_at"] = time.monotonic() + 60
                        self._advance_day()
                    else:
                        time.sleep(0.1)
                elif self.state == "NIGHT_PROMPT":
                    # The recorder owns the decision even when every window is closed.
                    self._tick_post_run()
                    time.sleep(0.05)
                elif self.state in ("PREVIEW", "STANDBY", "POST_RUN", "AWAIT_UNCOVER"):
                    y = self._scan()
                    self.emit_scan(y)
                    if self.auto and self.state != "AWAIT_UNCOVER":
                        m = float(despiked(y[self._win()]).max())
                        self._auto_exposure(m, float(np.percentile(despiked(y[self._win()]), 99.5)), per_scan=True)
                    if self.state == "POST_RUN":
                        self._tick_post_run()
                    elif self.state == "STANDBY" and now_local() >= self.ctx["t_start"]:
                        self._begin_recording()
                else:
                    time.sleep(0.03)
            except Exception as e:  # keep the thread alive; report
                self.emit("error", text=f"{type(e).__name__}: {e}")
                if self.ctx and self.state in ("RECORDING", "BURST"):
                    self.log("error", repr(e))
                    try:
                        self.ctx["writer"].flush()
                    except Exception:
                        pass
                time.sleep(0.5)
        self._shutdown()

    def _drain(self):
        while True:
            try:
                c = self.cmd.get_nowait()
            except queue.Empty:
                return
            getattr(self, "_c_" + c[0])(*c[1:])

    # ---------------------------------------------------------------- helpers
    def _win(self):
        wl = self.dev.wavelengths
        return (wl >= AE_WINDOW_NM[0]) & (wl <= AE_WINDOW_NM[1])

    def _scan(self):
        for attempt in range(6):
            try:
                return self.dev.scan()
            except Exception as e:
                self.emit("error", text=f"scan failed (attempt {attempt + 1}): {e!r}")
                if self.ctx:
                    self.log("scan_error", repr(e))
                time.sleep(1.0)
                if attempt in (2, 4):
                    self._reopen()
        raise RuntimeError("six consecutive scan failures")

    def _reopen(self):
        """Close and reopen the spectrometer by serial (USB glitch, unplug/replug). Keeps integration time."""
        if self.conn is None or self.dev is None or self.dev.simulated:
            return
        us = self.dev.int_us
        try:
            self.dev.close()
        except Exception:
            pass
        time.sleep(2.0)
        replacement = None
        try:
            replacement = open_by_serial(*self.conn)
            if (len(self.conn) > 3 and not np.array_equal(replacement.wavelengths, self.dev.wavelengths)):
                raise RuntimeError("The reopened spectrometer has a different wavelength axis")
            replacement.set_int(us)
            self.dev = replacement
            msg = f"reopened {self.conn[0]} as device id {getattr(self.dev, 'device_id', '?')}"
            self.log("device_reopened", msg) if self.ctx else self.emit("log", text=msg)
        except Exception as e:
            if replacement is not None:
                replacement.close()
            self.emit("error", text=f"reopen failed: {e!r}")

    def _set_int(self, us, why="", log=True):
        old = self.dev.int_us
        new = self.dev.set_int(us)
        for _ in range(DISCARD):
            self._scan()
        if self.ctx:
            self.ctx["used_us"].add(new)
        if log and new != old:
            msg = f"{old / 1000:g} -> {new / 1000:g} ms ({why})"
            self.log("integration", msg) if self.ctx else self.emit("log", text=f"[{now_local():%H:%M:%S}] integration {msg}")
        self.emit("int", int_us=new)
        return new

    def _ladder(self):
        if self.ctx:
            return self.ctx["ladder"]
        plan = RunPlan()
        return ladder_us(plan, self.dev.min_us, self.dev.max_us)

    def _auto_exposure(self, bmax, p995, per_scan=False):
        lad = self._ladder(); cur = self.dev.int_us
        i = int(np.argmin(np.abs(np.array(lad) - cur)))
        if bmax >= self.lv['step_down'] and cur > lad[0]:
            target = cur * min(0.5, 0.8 * self.lv['target_high'] / max(bmax, 1))
            j = max([k for k, v in enumerate(lad) if v <= target] or [0])
            self.low_count = 0
            self._set_int(lad[j], f"peak {bmax:.0f} counts")
        elif p995 < self.lv['low_p995']:
            self.low_count += 1
            if self.low_count >= (5 if per_scan else N_LOW) and cur < lad[-1]:
                ok = [k for k, v in enumerate(lad) if v > cur and bmax * v / cur <= self.lv['target_high']]
                if ok:
                    self._set_int(lad[max(ok)], f"p99.5 {p995:.0f}, peak {bmax:.0f} counts")
                self.low_count = 0
        else:
            self.low_count = 0

    def _backoff(self, bmax):
        """Fixed exposure with back-off (0.3.9): one step down right after a slot that reaches STEP_DOWN_MAX, one step back up
        (never above the run's fixed time) after BACKOFF_UP_SLOTS slots in a row that would stay under TARGET_HIGH there."""
        lad = self.ctx["ladder"]; cur = self.dev.int_us
        lower = [v for v in lad if v < cur]; higher = [v for v in lad if v > cur]
        if bmax >= self.lv['step_down']:
            self.low_count = 0
            if lower:
                self._set_int(max(lower), f"back-off, peak {bmax:.0f} counts")
        elif higher and bmax * min(higher) / cur <= self.lv['target_high']:
            self.low_count += 1
            if self.low_count >= BACKOFF_UP_SLOTS:
                self.low_count = 0
                self._set_int(min(higher), f"back-off released, peak {bmax:.0f} counts")
        else:
            self.low_count = 0

    # ---------------------------------------------------------------- commands
    def _c_connect(self, dev_id, edc=True, nlc=True):
        if self.ctx is not None:   # a run owns the device; a late reconnect would drop it to IDLE
            self.log("connect_ignored", "connect requested while a run is active; ignored"); return
        if self.dev is not None:
            self._c_disconnect()
        try:
            self.dev = open_device(dev_id, edc, nlc)
            self.dev.set_corrections(edc, nlc)
            self.dev.set_int(100_000)
        except Exception as e:
            if self.dev is not None:
                self.dev.close()
            self.dev = None
            self.emit("error", text=f"connect failed: {e!r}  (close OceanView; only one program can hold the spectrometer)")
            self.set_state("DISCONNECTED"); return
        self._device_connected(edc, nlc)

    def _c_connect_serial(self, serial, edc=True, nlc=True, hint_id=None, backend=""):
        """Open by serial (the background recorder: device ids are per-process). Emits 'device' or 'connect_failed'."""
        if self.ctx is not None:   # a run owns the device; a late reconnect would drop it to IDLE
            self.log("connect_ignored", "connect requested while a run is active; ignored"); return
        if self.dev is not None:
            self._c_disconnect()
        try:
            if backend:
                self.dev = open_by_serial(serial, edc, nlc, hint_id, (backend,))
            else:
                self.dev = open_by_serial(serial, edc, nlc, hint_id)
            self.dev.set_corrections(edc, nlc)
            self.dev.set_int(100_000)
        except Exception as e:
            if self.dev is not None:
                self.dev.close()
            self.dev = None
            self.emit("connect_failed", text=f"{e!r}")
            self.set_state("DISCONNECTED"); return
        self._device_connected(edc, nlc)

    def _device_connected(self, edc, nlc):
        info = self.dev.info()
        self.conn = (self.dev.serial, edc, nlc)
        if not self.dev.simulated and (sys.platform.startswith("linux") or info["kind"] in PAIRED_BACKENDS):
            self.conn += (None, (info["kind"],))
        self.lv = dict(getattr(self.dev, "levels", None) or levels())
        self.emit("device", info=info, wavelengths=self.dev.wavelengths.copy())
        self._emit_saved_hot()
        self.set_state("IDLE", "connected")

    def _emit_saved_hot(self):
        """The last hot/cold pixel list recorded for this spectrometer, so the live view can hide them outside a run."""
        h = hotpix.load(self.dev.serial)
        if h and len(self.dev.wavelengths) == int(h.get("pixels", -1)):
            self.emit("hot_pixels", hot=h.get("hot", []), cold=h.get("cold", []), int_us=h.get("int_us"),
                      source=f"saved {h.get('saved_local', '')[:16]} ({h.get('label', '')} darks {h.get('run', '')})".strip())
        else:
            why = "pixel count differs" if h else "none saved yet"
            self.emit("log", text=f"[{now_local():%H:%M:%S}] hot pixels for {self.dev.serial!r}: {why} "
                                  f"({hotpix.path_for(self.dev.serial)}); take a dark set to find them")

    def _c_disconnect(self):
        if self.ctx is not None:
            self.emit("error", text="stop the run before disconnecting"); return
        if self.dev is not None:
            self.dev.close(); self.dev = None
        self.conn = None
        self.set_state("DISCONNECTED")

    def _c_preview(self, on, auto=True, int_ms=None):
        if self.dev is None or self.state not in ("IDLE", "PREVIEW"):
            return
        self.auto = bool(auto)
        if int_ms:
            self._set_int(int(int_ms * 1000), "preview setting")
        self.set_state("PREVIEW" if on else "IDLE")

    def _c_live_dark(self, hot_us, live_us=None, n=5, more_us=(), dark_s=0.0, purpose="live view"):
        """Dark set outside a run (the input must be covered): n scans at hot_us find the hot and cold pixels, which are
        saved for this spectrometer; mean darks at hot_us, live_us and every time in more_us (dark_s seconds each, at
        least n scans) serve as matched darks for the live view and the calibration. Nothing is written to a run folder."""
        if self.dev is None or self.ctx is not None or self.state not in ("IDLE", "PREVIEW"):
            self.emit("error", text="a dark set outside a run needs a connected spectrometer and no active run"); return
        prev, restore = self.state, self.dev.int_us
        times = []
        for u in [hot_us, live_us, *sorted(more_us or (), reverse=True)]:
            if u and int(u) not in times:
                times.append(int(u))
        counts = [max(int(n), dark_scan_count(u, dark_s) if dark_s else 0) for u in times]
        self.set_state("DARK", "dark set: keep the input covered")
        if self.dev.simulated:
            self.dev.mode = "dark"
        scans, got_hot, done, new = [], None, 0, {}
        try:
            for k, (us, cnt) in enumerate(zip(times, counts)):
                got = self._set_int(us, "dark set", log=False); acc = 0
                for _ in range(cnt):
                    y = self._scan(); acc = acc + y; done += 1
                    if k == 0 and len(scans) < MAX_HOT_PIXEL_SCANS:
                        scans.append(y)
                    self.emit_scan(y)
                    self.emit("progress", what=f"dark set {got / 1000:g} ms", frac=done / sum(counts))
                self.darks[got] = new[got] = acc / cnt
                if k == 0:
                    got_hot = got
        finally:
            if self.dev.simulated:
                self.dev.mode = "sky"
            self._set_int(restore, "after dark set", log=False)
            self.set_state(prev)
        self.emit("darks", darks={k: v.astype(np.float32) for k, v in self.darks.items()})
        self.emit("dark_set_done", purpose=purpose, darks={k: v.astype(np.float32) for k, v in new.items()})
        hot, cold = hotpix.find(scans)
        hotpix.save(self.dev.serial, dict(hot=hot, cold=cold, int_us=got_hot, n_scans=len(scans), label=purpose,
                                          run="", pixels=len(self.dev.wavelengths), k=hotpix.K,
                                          min_fraction=hotpix.MIN_FRACTION))
        wl = self.dev.wavelengths
        self.emit("log", text=f"[{now_local():%H:%M:%S}] dark set at {', '.join(f'{u / 1000:g}' for u in times)} ms: "
                              f"{len(hot)} hot, {len(cold)} cold pixels; hot at " + ", ".join(f"{wl[i]:.1f}" for i in hot[:40]) + " nm")
        self.emit("hot_pixels", hot=hot, cold=cold, int_us=got_hot, source=f"dark set at {now_local():%H:%M}")

    def _acquire_late_dark(self, folder):
        from .late_dark import acquire

        self.set_state("DARK", f"Covered dark for {Path(folder).name}")

        def report(us, done, total):
            self.emit("progress", what=f"Covered dark {us / 1000:g} ms", frac=done / total)

        # On a USB fault abort this append. Reopening would invalidate the validated device handle.
        path = acquire(folder, self.dev, self.dev.scan, DISCARD, report)
        self.log("late_covered_dark", f"Saved {path}")
        self.emit("late_dark_saved", dir=str(path.parent), file=str(path))
        return path

    def _c_late_dark(self, folder):
        if self.dev is None or self.ctx is not None or self.state not in ("IDLE", "PREVIEW"):
            self.emit("error", text="Connect the run's spectrometer before collecting a covered dark.")
            return
        prev = self.state
        try:
            self._acquire_late_dark(folder)
        finally:
            self.set_state(prev, "Finished covered-dark acquisition. Uncover the input.")

    def _c_lamp(self, kind, int_ms, n, lamp_name=""):
        """kind 'dark' or 'lamp': average n scans at int_ms; emits mean, sd and per-pixel raw max."""
        if self.dev is None or self.state not in ("IDLE", "PREVIEW"):
            self.emit("error", text="calibration acquisitions need an idle/preview spectrometer"); return
        prev = self.state
        self.set_state("LAMP", f"{kind}, {int_ms:g} ms x {n}")
        if self.dev.simulated:
            self.dev.mode = "dark" if kind == "dark" else "lamp"
            if kind == "lamp":
                from .calibration import LAMPS, load_species
                L = np.concatenate([load_species(s) for s in LAMPS.get(lamp_name, ["Hg I", "Ar I"])])
                L = L[L["rel"] >= 0.02]; self.dev.lamp_lines = (L["wl"], L["rel"])
        self._set_int(int(int_ms * 1000), f"calibration {kind}", log=False)
        acc = 0; acc2 = 0; mx = None
        for k in range(int(n)):
            y = self._scan(); acc = acc + y; acc2 = acc2 + y * y
            mx = y if mx is None else np.maximum(mx, y)
            self.emit_scan(y)
            self.emit("progress", what=f"{kind} {k + 1}/{n}", frac=(k + 1) / n)
        mean = acc / n; sd = np.sqrt(np.maximum(acc2 / n - mean ** 2, 0) * n / max(n - 1, 1))
        if self.dev.simulated:
            self.dev.mode = "sky"
        self.emit("lamp_result", kind=kind, mean=mean, sd=sd, raw_max=mx, int_us=self.dev.int_us, n=int(n), lamp=lamp_name,
                  t_ns=wall_ns())
        self.set_state(prev)

    @staticmethod
    def _daily_dir(out, start, label):
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label).strip("_") or "run"
        return unique_dir(out / f"{start:%Y-%m-%d}_{safe}")

    def _c_start(self, plan_dict, *, previous_day=None, reserved_dir=None):
        if self.dev is None or self.state not in ("IDLE", "PREVIEW"):
            self.emit("error", text="connect a spectrometer (and stop any other activity) before starting a run"); return
        plan = RunPlan.from_dict(plan_dict)
        self.darks = {}                      # a live-view dark never stands in for a run reference
        t_start, t_stop = plan.start_dt(), plan.stop_dt()
        if not 1 <= plan.day_index <= plan.run_days <= 366:
            self.emit("error", text="Number of acquisition days must be between 1 and 366"); return
        if plan.run_days > 1 and previous_day is None:
            plan.series_id = uuid.uuid4().hex
            plan.series_pre_darks = plan.pre_darks
            plan.label = first_day_label(plan.label)
            if plan.start_now:
                plan.start_local = t_start.isoformat()
            # Check every day's clock or solar window before opening the first file.
            last, first, stop = plan, t_start, t_stop
            while (candidate := following_day(last, first, stop)) is not None:
                last = candidate
                first, stop = last.start_dt(), last.stop_dt()
            plan.series_until_local = (night_background_window(stop)[1] if plan.post_darks and plan.auto_background else stop).isoformat()
        if t_stop.timestamp() <= max(t_start.timestamp(), now_local().timestamp()):
            self.emit("error", text="stop time must be after the start time and in the future"); return
        out = resolve_path(plan.out_dir_location if plan.out_dir_location is not None else plan.out_dir)
        if out is None:
            self.emit("error", text="The selected run folder is unavailable. Reconnect its drive or choose a folder."); return
        if reserved_dir is not None and reserved_dir.parent != out:
            if "relative_path" in (plan.out_dir_location or {}):
                raise OSError("The data volume moved during the daily handoff; retrying with its current location")
            out = reserved_dir.parent   # A legacy series may have been resumed from a relocated folder.
        plan.out_dir = str(out)
        self.dev.set_corrections(plan.edc, plan.nlc)
        info = self.dev.info()
        if ((plan.device_backend and info["kind"] != plan.device_backend) or
                (plan.device_axis_sha256 and wavelength_digest(self.dev.wavelengths) != plan.device_axis_sha256)):
            self.emit("error", text="The recorder's backend or detector axis differs from the preview. Reconnect the spectrometer.")
            return
        out.mkdir(parents=True, exist_ok=True)
        run_dir = reserved_dir or self._daily_dir(out, t_start, plan.label)
        run_dir.mkdir(parents=True, exist_ok=False)
        lad = ladder_us(plan, self.dev.min_us, self.dev.max_us)
        dl = dark_ladder_us(plan, self.dev.min_us, self.dev.max_us)
        temp_src = getattr(self.dev, "temperature_source", "")
        meta = dict(app=f"LightKeeper {VERSION}", python=sys.version, platform=platform.platform(), numpy=np.__version__,
                    h5py=h5py.__version__, plan=plan.to_dict(), device=info, ladder_us=lad, dark_ladder_us=dl,
                    burst_int_us=min(burst_us(plan, self.dev.min_us, self.dev.max_us), max(lad)),     # 0.3.13: the time bursts use
                    burst_requested_int_us=burst_us(plan, self.dev.min_us, self.dev.max_us),
                    background_correction=dict(units="counts", method="raw minus exact-exposure mean background at acquisition",
                                               unmatched="NaN and background_matched=0", inherited_file=runview.INHERITED_DARK_FILE),
                    raw_frames=dict(save_all_frames=plan.save_all_frames,
                                    inline_when="the burst time equals the slot time: slots go on, and each of those slots "
                                                "summarizes frames that are also stored in 'burst'; do not count them twice"),
                    temperature_source=temp_src or "none (no readable sensor on this device)",
                    previous_day=previous_day, planned_start_local=t_start.isoformat(), planned_stop_local=t_stop.isoformat(),
                    sun_events_local={k: (v.isoformat() if v else None) for k, v in sun_events(
                        t_start.date(), plan.site_lat, plan.site_lon).items()},
                    time_note=f"all stored times are UTC ns; folder/file names use local time ({LOCAL_TZ})",
                    time_sync_status=time_sync_status(), format_version=FORMAT_VERSION,
                    auto_exposure=dict(step_down_above=self.lv['step_down'], target_high=self.lv['target_high'], low_p995=self.lv['low_p995'],
                                       n_low_slots=N_LOW, window_nm=AE_WINDOW_NM, discard_after_change=DISCARD),
                    backoff=_backoff_meta(plan, self.lv),
                    saturation_level_counts=self.lv['sat'], native_max_counts=info.get('native_max_counts'),
                    sd_storage=f'float32, mantissa rounded to {SD_MANTISSA_BITS} bits (relative error <= {2 ** -(SD_MANTISSA_BITS + 1):.1e})',
                    exposure_timing_note="Each scan timestamp is the host time when its read returns. "
                                         "Return intervals include device, transport and software overhead.")
        if plan.setup_photo:
            try:
                src = Path(plan.setup_photo); dst = run_dir / f"setup_photo{src.suffix.lower()}"
                shutil.copy2(src, dst); meta["setup_photo_copy"] = dst.name
            except Exception as e:
                meta["setup_photo_copy"] = f"failed: {e!r}"
        (run_dir / "run_metadata.json").write_text(json.dumps(meta, indent=1, default=str))
        attrs = dict(app=meta["app"], serial=info.get("serial", ""), model=info.get("model", ""), label=plan.label,
                     notes=plan.notes, geometry=plan.geometry, edc=str(info.get("electric_dark_correction")),
                     nlc=str(info.get("nonlinearity_correction")), format_version=FORMAT_VERSION,
                     **{k: getattr(plan, k) for k in SETUP_FIELDS})
        if plan.dual_run_id:
            attrs.update(dual_run_id=plan.dual_run_id, dual_stream=plan.dual_stream)
        if plan.series_id:
            attrs.update(series_id=plan.series_id, day_index=plan.day_index, day_number=DAY_SUFFIX.search(plan.label).group(2))
        self.ctx = dict(plan=plan, dir=run_dir, meta=meta, events=Events(run_dir / "events.csv"),
                        writer=Writer(run_dir, self.dev.wavelengths, attrs, plan.rotate_min, plan.flush_s, block_rows=round(plan.flush_s / plan.slot_s)),
                        t_start=t_start, t_stop=t_stop, ladder=lad, dark_ladder=dl, used_us=set(), n_slots=0, n_sat=0, burst_id=0,
                        dark_session=0, bursts=[] if plan.save_all_frames else burst_times(plan, t_start, t_stop), stop_req=False,
                        segment=0, dark_sets=[], pre_done=False, last_slot_ns=None, uncovered=False, temp=bool(temp_src))
        self.ctx["events"].defer = self.ctx["writer"].defer
        self.auto = plan.auto_exposure
        self.backoff = _backoff_meta(plan, self.lv) is not None; self.low_count = 0
        self.ctx["next_plan"] = following_day(plan, t_start, t_stop)
        self.ctx["recovery_until_local"] = plan.series_until_local or (
            night_background_window(t_stop)[1].isoformat() if plan.auto_background and plan.post_darks else None)
        if previous_day and not plan.pre_darks:
            self._prepare_inherited_dark(previous_day, info)
        elif plan.reuse_background and not plan.pre_darks:
            self._prepare_inherited_dark(None, info)
        self._save_state(status="open")
        self.emit("run", dir=str(run_dir), plan=plan.to_dict(), ladder_us=lad, t_start=t_start.isoformat(), t_stop=t_stop.isoformat(),
                  previous_day=previous_day, recovery_until_local=self.ctx["recovery_until_local"])
        self.log("run_created", f"{run_dir}")
        if str(meta.get("setup_photo_copy", "")).startswith("failed"):
            self.log("setup_photo_failed", meta["setup_photo_copy"])
        self._clock_check("start", sync=True)
        prevent_sleep(True)
        if not plan.auto_exposure:
            self._set_int(int(plan.int_ms * 1000), "fixed")
        if plan.pre_darks:
            try:
                self._dark_set("pre")
            except Exception as exc:
                self.ctx["dark_pause_from"] = "STANDBY"
                self.set_state("AWAIT_UNCOVER", "Pre-run dark failed. Uncover to continue; Take covered dark can retry.")
                self.emit("error", text=f"Pre-run dark incomplete: {exc}")
                return
            self.set_state("AWAIT_UNCOVER", "pre-run darks done: uncover the input, then Continue")
        else:
            self._restore_inherited_dark(info)
            self._arm_run()

    def _c_pause_dark(self, folder=None):
        c = self.ctx
        if not c or self.state not in ("RECORDING", "BURST", "STANDBY", "POST_RUN", "NIGHT_PROMPT"):
            return
        if self.state == "NIGHT_PROMPT" and (folder or c.get("night_answer") != "cover_requested"):
            return
        if self.state == "BURST" and not c.get("raw"):
            # The separate-exposure burst drains commands inside its frame loop. Restore
            # its integration before telling the operator that covering the port is safe.
            c["pending_dark_pause"] = folder
            return
        self._close_raw()
        c.pop("carry", None)
        c["dark_pause_from"] = "POST_RUN" if self.state == "NIGHT_PROMPT" else self.state
        c["dark_resume_int_us"] = self.dev.int_us
        if folder:
            c["dark_target"] = str(folder)
        c["uncovered"] = False
        self.set_state("AWAIT_COVER", f"Cover the input to record a dark for {Path(folder or c['dir']).name}.")
        c["writer"].maybe_flush(force=True)
        self.log("dark_pause", f"acquisition paused for a covered dark of {folder or c['dir']}")

    def _c_collect_dark(self):
        c = self.ctx
        if not c or self.state != "AWAIT_COVER":
            return
        target = c.pop("dark_target", None)
        if target:
            try:
                self._acquire_late_dark(target)
            finally:
                self.set_state("AWAIT_UNCOVER", "Uncover the input, then continue.")
            return
        if c.get("dark_pause_from") == "POST_RUN":
            self.set_state("POST_RUN")
            self._c_post_dark()
            return
        try:
            self._dark_set("manual")
        finally:
            self.set_state("AWAIT_UNCOVER", "Uncover the input, then continue.")

    def _c_cancel_dark(self):
        if self.ctx and self.state == "AWAIT_COVER":
            self.ctx.pop("dark_target", None)
            self._resume_after_dark()

    def _resume_after_dark(self):
        c = self.ctx
        previous = c["dark_pause_from"]
        # A crash or failed restore can leave the device at an auxiliary long-dark integration.
        # Discard the first returned frames after uncovering, also when re-arming before dawn.
        resume_us = c.get("dark_resume_int_us", self.dev.int_us)
        if self._set_int(resume_us, "restore exposure after uncover", log=False) != resume_us:
            raise RuntimeError(f"Could not restore the pre-pause integration of {resume_us} µs")
        c.pop("dark_resume_int_us", None)
        c.pop("dark_pause_from")
        c["uncovered"] = True
        self.log("dark_pause_end", "operator confirmed that the input is open")
        now = now_local()
        if previous == "POST_RUN":
            self.set_state("POST_RUN", "post-run background pending")
            if c.get("night_prompt_deadline"):
                self._tick_post_run()
            else:
                self.emit("need_post_dark")
        elif now >= c["t_stop"] or c["stop_req"]:
            self._end_recording()
        elif now < c["t_start"]:
            self.set_state("STANDBY", f"waiting for {c['t_start']:%H:%M:%S}")
        else:
            c["bursts"] = [b for b in c["bursts"] if b > now]
            if previous == "RECORDING":
                c["segment"] += 1
            self._begin_recording()

    def _c_continue(self):
        if self.ctx is None or self.state != "AWAIT_UNCOVER":
            return
        if self.ctx.get("dark_pause_from"):
            self._resume_after_dark()
            return
        if self.ctx.pop("post_uncover", False):
            self.ctx["uncovered"] = True
            self._finalize("covered post-run darks recorded")
            return
        self._arm_run()

    def _arm_run(self):
        p = self.ctx["plan"]
        self.ctx["uncovered"] = True
        if self.ctx["segment"] > 0 and now_local() >= self.ctx["t_start"]:   # resumed run that was waiting for 'uncover'
            self._begin_recording(); return
        self._set_int(int(p.int_ms * 1000), "run start setting")
        self.log("armed", f"start {self.ctx['t_start']:%Y-%m-%d %H:%M:%S}, stop {self.ctx['t_stop']:%H:%M:%S}")
        self.set_state("STANDBY", f"waiting for {self.ctx['t_start']:%H:%M:%S}")

    def _c_stop(self):
        if self.ctx is None:
            return
        self.ctx["series_cancelled"] = True
        self.ctx["stop_req"] = True
        self.ctx["next_plan"] = None
        plan = self.ctx["plan"]
        self.ctx["recovery_until_local"] = (night_background_window(now_local())[1].isoformat()
                                             if plan.auto_background and plan.post_darks else None)
        self._save_state()
        if self.state in ("POST_RUN", "NIGHT_PROMPT", "ROLLOVER"):
            self.ctx.pop("next_day_dir", None)
            self.ctx.pop("next_day_plan", None)
            self._finalize("remaining acquisition days stopped by user"); return
        if self.state in ("AWAIT_COVER", "AWAIT_UNCOVER"):
            self.ctx.pop("dark_pause_from", None)
            self.ctx.pop("dark_target", None)
            self.ctx["post_uncover"] = False
            self.ctx["uncovered"] = False
            self._end_recording()
            return
        if self.state == "STANDBY":
            self.log("cancelled", "stopped before recording began")
            self._end_recording()

    def _c_post_dark(self):
        if self.ctx is None or self.state != "POST_RUN":
            return
        if self.ctx.get("post_wait_ns"):
            self.ctx["meta"]["post_darks_delay_min"] = round((wall_ns() - self.ctx["post_wait_ns"]) / 6e10, 1)
        self.ctx["post_uncover"] = bool(self.ctx.get("next_plan") or self.ctx.get("night_answer") == "cover_requested")
        # Keep the operator's cover guard in the journal until the capture establishes its own.
        self.ctx.pop("dark_pause_from", None)
        try:
            self._dark_set("post")
        except Exception:
            self.ctx.pop("post_uncover", None)
            self.ctx["dark_pause_from"] = "POST_RUN"
            self.set_state("AWAIT_UNCOVER", "Covered dark acquisition failed. Uncover the input before continuing.")
            raise
        if self.ctx["post_uncover"]:
            self.set_state("AWAIT_UNCOVER", "Covered dark saved. Restore the fiber and confirm the input is open.")
        else:
            self._finalize("post-run darks recorded")

    def _c_finish(self):
        if self.ctx is not None and self.state == "POST_RUN":
            self.log("post_darks_skipped", "user skipped post-run darks")
            self._finalize("post-run darks skipped")

    def _c_quit(self, mode="finalize"):
        """mode 'finalize' (0.1 behaviour: close the run) or 'interrupt' (leave it open and resumable)."""
        if self.ctx is not None:
            if mode != "interrupt":
                self.ctx["series_cancelled"] = True
                self.ctx["next_plan"] = None
            if mode == "interrupt":
                self._c_interrupt("recorder shutting down")
            else:
                if self.state in ("RECORDING", "BURST"):
                    self.ctx["stop_req"] = True
                    self._end_recording()
                if self.ctx is not None:
                    self._finalize("application closed")
        self._quit = True

    def _c_interrupt(self, why="interrupted by user (resume later)"):
        """Stop acquiring but leave the run OPEN: everything is flushed, run_state.json says 'interrupted', and the run can be
        resumed (it continues as a new segment) until its scheduled stop, then gets its post-run darks."""
        c = self.ctx
        if c is None:
            return
        self._close_raw()
        if not c["writer"].closed:
            c["writer"].maybe_flush(force=True)
        self.log("interrupted", why)
        c["meta"].setdefault("interruptions", []).append(dict(local=iso_local(wall_ns()), phase=self.state, why=why))
        (c["dir"] / "run_metadata.json").write_text(json.dumps(c["meta"], indent=1, default=str))
        self._save_state(status="interrupted")
        self._close_writer()
        self._wait_for_reports()
        self.emit("run_interrupted", dir=str(c["dir"]))
        self.ctx = None
        prevent_sleep(False)
        self.set_state("PREVIEW" if self.dev is not None else "DISCONNECTED")

    # ---------------------------------------------------------------- run journal / resume
    def _save_state(self, status=None):
        c = self.ctx
        if c is None:
            return
        if status is not None:
            c["status"] = status
        rows, files = c["writer"].snapshot()
        st = dict(app=f"LightKeeper {VERSION}", status=c.get("status", "open"), phase=self.state, run_dir=str(c["dir"]),
                  serial=c["meta"].get("device", {}).get("serial", ""), planned_start_local=c["t_start"].isoformat(),
                  planned_stop_local=c["t_stop"].isoformat(), segment=c["segment"], last_slot_wall_ns=c["last_slot_ns"],
                  last_slot_local=iso_local(c["last_slot_ns"]) if c["last_slot_ns"] else None, n_slots=c["n_slots"],
                  n_sat=c["n_sat"], burst_id=c["burst_id"], dark_session=c["dark_session"], dark_sets=c["dark_sets"],
                  pre_done=c["pre_done"], uncovered=c["uncovered"], int_us=int(self.dev.int_us) if self.dev else None,
                  used_us=sorted(c["used_us"]), rows=rows, files=files, updated_local=iso_local(wall_ns()))
        plan = c["plan"]
        st.update(series_id=plan.series_id, day_index=plan.day_index, run_days=plan.run_days,
                  previous_day=c["meta"].get("previous_day"), auto_background=plan.auto_background and plan.post_darks)
        if plan.dual_run_id:
            st.update(dual_run_id=plan.dual_run_id, dual_stream=plan.dual_stream)
        st.update({key: c[key] for key in JOURNAL_FIELDS if c.get(key) is not None})
        path = c["dir"] / "run_state.json"
        if status is None and self.state in ("RECORDING", "BURST"):   # the file thread, in order with the data it describes
            c["writer"].defer(lambda: write_json_atomic(path, st), retry=False)
            return
        try:
            c["writer"].worker.drain(30)                              # an earlier queued state must not land on top of this one
            write_json_atomic(path, st)
        except Exception as e:  # never let bookkeeping stop acquisition
            self.emit("error", text=f"run_state.json not written: {e!r}")

    def _save_meta(self):
        """run_metadata.json as it is now; on the file thread while recording, so a slow disk does not cost frames."""
        c = self.ctx
        path, text = c["dir"] / "run_metadata.json", json.dumps(c["meta"], indent=1, default=str)
        if self.state in ("RECORDING", "BURST"):
            c["writer"].defer(lambda: path.write_text(text), retry=False)
        else:
            c["writer"].worker.drain(30)
            path.write_text(text)

    def _close_writer(self):
        if self.ctx["writer"].closed:
            return
        try:
            self.ctx["writer"].close()
        except Exception as e:      # the rows stay queued on the file thread, which keeps trying
            self.emit("error", text=f"closing the data files: {e!r}")

    def _load_darks(self, run_dir: Path, sets: list) -> dict:
        """Mean dark per integration time from the most recent COMPLETE dark session in the run's HDF5 files."""
        done = [d for d in sets if d.get("complete") and d.get("label") in ("pre", "manual", "post", "late_covered")
                and d.get("covered", True) and d.get("use_for_background", True)]
        if not done:
            return {}
        sid = done[-1]["session"]; acc: dict[int, list] = {}
        for f in sorted(run_dir.glob("spectra_*.h5")):
            try:
                with h5py.File(f, "r") as h:
                    if "dark_scans" not in h:
                        continue
                    g = h["dark_scans"]
                    m = (g["session"][:] == sid) & (g["label"].asstr()[:] == done[-1]["label"])
                    if m.any():
                        us = g["int_us"][:][m]; sp = g["spectrum"][np.where(m)[0]]
                        for u, y in zip(us, sp):
                            acc.setdefault(int(u), []).append(y)
            except Exception as e:
                self.emit("error", text=f"reading darks from {f.name}: {e!r}")
        return {u: np.mean(v, 0) for u, v in acc.items()}

    def _prepare_inherited_dark(self, previous_day, info):
        c = self.ctx
        try:
            if not previous_day:
                runview.latest_background(c["dir"], c["plan"], info, self.dev.wavelengths, c["dark_ladder"])
                return
            runview.inherit_post_dark(c["dir"], previous_day, c["plan"], info, self.dev.wavelengths, c["dark_ladder"])
        except (KeyError, OSError, TypeError, ValueError) as exc:
            self.log("inherited_dark_unavailable", str(exc))

    def _restore_inherited_dark(self, info):
        c = self.ctx
        path = c["dir"] / runview.INHERITED_DARK_FILE
        if not path.is_file():
            if c['meta'].get('previous_day') or c['plan'].reuse_background:
                self.log('inherited_dark_unavailable', 'No compatible background found. Unmatched spectra remain raw.')
            return
        reference = runview.inherited_dark(c["dir"], self.dev.wavelengths, info, c["plan"].series_id,
                                           c["meta"].get("previous_day"))
        if reference is None:
            self.log("inherited_dark_unavailable", "Saved reference is unreadable or differs from this detector")
            return
        self.darks = {u: v for u, v in reference["means"].items() if u in c["dark_ladder"]}
        if not self.darks:
            return
        missing = sorted(set(c["dark_ladder"]) - self.darks.keys())
        if missing:
            self.log("inherited_dark_unavailable", f"No matching background at {missing} µs. These exposures remain raw.")
        source = reference["source"]
        self.emit("darks", darks={u: v.astype(np.float32) for u, v in self.darks.items()}, inherited=True, source=source)
        if h := reference["hot"]:
            self.emit("hot_pixels", hot=h["hot"], cold=h["cold"], int_us=h["int_us"], inherited=True, source=source)
        self.log("inherited_dark", source)

    @staticmethod
    def _close_predecessor(folder, child):
        """Repair a handoff if the recorder died after advertising the child but before closing its parent."""
        name = child.get("previous_day")
        if not child.get("series_id") or not name or Path(name).name != name or name in (".", "..", folder.name):
            return
        path = folder.parent / name / "run_state.json"
        old = read_json(path) or {}
        if (old.get("next_day_dir") != folder.name or old.get("series_id") != child["series_id"]
                or old.get("serial") != child.get("serial") or old.get("run_days") != child.get("run_days")
                or (old.get("next_day_plan") or {}).get("day_index") != child.get("day_index")
                or not 1 <= old.get("day_index", 0) < child.get("day_index", 0) <= old.get("run_days", 0)):
            return
        if old.get("status") == "open" and old.get("phase") == "ROLLOVER":
            old.update(status="closed", updated_local=iso_local(wall_ns()))
            write_json_atomic(path, old)
        if old.get("status") == "closed":
            return path.parent, old

    def _c_resume(self, run_dir, source="manual"):
        run_dir = Path(run_dir)
        if self.dev is None or self.ctx is not None:
            self.emit("resume_refused", text="connect the spectrometer first (and no other run may be active)"); return
        meta = read_json(run_dir / "run_metadata.json"); st = read_json(run_dir / "run_state.json")
        if not meta or not st:
            self.emit("resume_refused", text=f"{run_dir}: run_metadata.json or run_state.json missing (runs from LightKeeper "
                                             f"0.1.x cannot be resumed)"); return
        if st.get("status") == "closed":
            self.emit("resume_refused", text=f"{run_dir.name} is already closed"); return
        if source != "manual" and (st.get("status") != "open" or (run_dir / "watchdog_off.json").exists()):
            self.emit("resume_refused", text=f"{run_dir.name} is not set to resume automatically"); return
        plan = RunPlan.from_dict(meta["plan"])
        if plan.dual_run_id:
            if st.get("dual_run_id") != plan.dual_run_id or st.get("dual_stream") != plan.dual_stream:
                self.emit("resume_refused", text="The paired run ID or instrument role differs between the metadata and journal.")
                return
            # The drive may use a new volume ID or mount name on the laptop that resumes it.
            plan.out_dir = str(run_dir.parent)
            plan.out_dir_location = remember_path(run_dir.parent)
            if plan.setup_photo:
                plan.setup_photo = str(run_dir.parent / PureWindowsPath(plan.setup_photo).name)
        t_start = dt.datetime.fromisoformat(meta["planned_start_local"]); t_stop = dt.datetime.fromisoformat(meta["planned_stop_local"])
        info = self.dev.info()
        if str(info.get("serial")) != str(meta.get("device", {}).get("serial")):
            self.emit("resume_refused", text=f"Device serial {info.get('serial')} differs from the run's "
                                            f"{meta.get('device', {}).get('serial')}")
            return
        if ((plan.device_backend and info["kind"] != plan.device_backend) or
                (plan.device_axis_sha256 and wavelength_digest(self.dev.wavelengths) != plan.device_axis_sha256)):
            self.emit("resume_refused", text="The spectrometer backend or detector axis differs from this run.")
            return
        if source in ("windows_restart", "linux_restart"):
            if not plan.auto_resume_logon or not restart_phase_ok(st):
                self.emit("resume_refused", text="The run is not set to resume after an operating system restart."); return
            if now_local() >= recovery_deadline(st):
                self.emit("resume_refused", text="The scheduled stop passed before the spectrometer became available."); return
        # Requeue any finished day whose report was interrupted by a crash. Only follow
        # backward links verified against the same device, series, day number and successor.
        predecessor = self._close_predecessor(run_dir, st)
        while predecessor:
            previous, previous_state = predecessor
            if not (previous / "run_summary.json").exists():
                self._queue_report(previous)
            predecessor = self._close_predecessor(previous, previous_state)
        lad = sorted({int(u) for u in meta["ladder_us"]} | set(ladder_us(plan, self.dev.min_us, self.dev.max_us)))
        dl = sorted({int(u) for u in meta.get("dark_ladder_us", meta["ladder_us"])} | set(dark_ladder_us(plan, self.dev.min_us, self.dev.max_us)))
        widened = lad != [int(u) for u in meta["ladder_us"]]
        meta.update(ladder_us=lad, dark_ladder_us=dl, backoff=_backoff_meta(plan, self.lv))
        attrs = dict(app=meta["app"], serial=info.get("serial", ""), model=info.get("model", ""), label=plan.label,
                     notes=plan.notes, geometry=plan.geometry, edc=str(info.get("electric_dark_correction")),
                     nlc=str(info.get("nonlinearity_correction")), format_version=FORMAT_VERSION,
                     **{k: getattr(plan, k) for k in SETUP_FIELDS})
        if plan.dual_run_id:
            attrs.update(dual_run_id=plan.dual_run_id, dual_stream=plan.dual_stream)
        if plan.series_id:
            attrs.update(series_id=plan.series_id, day_index=plan.day_index, day_number=DAY_SUFFIX.search(plan.label).group(2))
        files = sorted(str(f) for f in run_dir.glob("spectra_*.h5"))
        w = Writer(run_dir, self.dev.wavelengths, attrs, plan.rotate_min, plan.flush_s, files=files, rows=st.get("rows"),
                   block_rows=round(plan.flush_s / plan.slot_s))
        repairs = w.repair(); w.notes.clear()
        now = now_local(); seg = int(st.get("segment", 0)) + 1
        last = st.get("last_slot_wall_ns")
        gap_s = (wall_ns() - int(last)) / 1e9 if last else None
        self.ctx = dict(plan=plan, dir=run_dir, meta=meta, events=Events(run_dir / "events.csv"), writer=w,
                        t_start=t_start, t_stop=t_stop, ladder=lad, used_us=set(st.get("used_us", [])),
                        dark_ladder=dl,
                        temp=bool(getattr(self.dev, "temperature_source", "")) and "none" not in str(meta.get("temperature_source", "none")),
                        n_slots=int(st.get("n_slots", 0)), n_sat=int(st.get("n_sat", 0)), burst_id=int(st.get("burst_id", 0)),
                        dark_session=int(st.get("dark_session", 0)),
                        bursts=[] if plan.save_all_frames else [b for b in burst_times(plan, t_start, t_stop) if b > now],
                        stop_req=False, segment=seg, dark_sets=list(st.get("dark_sets", [])), pre_done=bool(st.get("pre_done")),
                        last_slot_ns=int(last) if last else None, uncovered=bool(st.get("uncovered")), status="open")
        self.ctx["events"].defer = w.defer
        self.ctx.update({key: st[key] for key in JOURNAL_FIELDS if key in st})
        if plan.dual_run_id and self.ctx.get("next_day_plan"):
            self.ctx["next_day_plan"] = dict(self.ctx["next_day_plan"], out_dir=plan.out_dir,
                                             out_dir_location=plan.out_dir_location, setup_photo=plan.setup_photo)
        self.ctx["next_plan"] = None if st.get("series_cancelled") else following_day(plan, t_start, t_stop)
        meta.setdefault("resumes", []).append(dict(segment=seg, resumed_local=iso_local(wall_ns()), previous_phase=st.get("phase"),
                                                   previous_status=st.get("status"), last_slot_local=st.get("last_slot_local"),
                                                   gap_since_last_slot_s=gap_s, source=source, app=f"LightKeeper {VERSION}"))
        write_json_atomic(run_dir / "run_metadata.json", meta)
        self.auto = plan.auto_exposure
        self.backoff = _backoff_meta(plan, self.lv) is not None; self.low_count = 0
        self.emit("run", dir=str(run_dir), plan=plan.to_dict(), ladder_us=lad, t_start=t_start.isoformat(), t_stop=t_stop.isoformat(),
                  resumed=True, segment=seg, previous_day=meta.get("previous_day"),
                  recovery_until_local=self.ctx.get("recovery_until_local"))
        self.log("resumed", f"segment {seg}; source {source}; previous phase {st.get('phase')} ({st.get('status')}); last slot {st.get('last_slot_local')}"
                            + (f"; gap {gap_s:.0f} s" if gap_s is not None else ""))
        for r in repairs:
            self.log("storage_repair", r)
        if widened:
            self.log("plan_amended", f"integration times now {', '.join(f'{u / 1000:g}' for u in lad)} ms; darks at "
                                     f"{', '.join(f'{u / 1000:g}' for u in dl)} ms")
        prevent_sleep(True)
        self.darks = self._load_darks(run_dir, self.ctx["dark_sets"])
        own_darks = bool(self.darks)
        if own_darks:
            self.emit("darks", darks={k: v.astype(np.float32) for k, v in self.darks.items()})
        else:
            if (meta.get("previous_day") and not plan.pre_darks
                    and not (run_dir / runview.INHERITED_DARK_FILE).exists()):
                self._prepare_inherited_dark(meta["previous_day"], info)
            self._restore_inherited_dark(info)
        if (own_darks or not self.darks) and (h := meta.get("hot_pixels")):
            self.emit("hot_pixels", hot=h.get("hot", []), cold=h.get("cold", []), int_us=(h.get("sets") or [{}])[-1].get("int_us"),
                      source="dark sets of this run")
        resume_us = st.get("dark_resume_int_us") if st.get("dark_pause_from") else None
        self._set_int(int(resume_us or st.get("int_us") or plan.int_ms * 1000), "resume")
        phase = st.get("phase")
        # The HDF5 set can be durable before the recorder has forwarded its desktop notification.
        for record in reversed(self.ctx["dark_sets"]):
            if record.get("label") == "night" and record.get("complete") and record.get("end_local"):
                self._notify_night_saved(record)
                break
        if phase == "ROLLOVER" and st.get("next_day_plan"):
            self.set_state("ROLLOVER", "Resuming transition to the next acquisition day")
            return
        if st.get("post_uncover"):
            if not any(d["label"] == "post" and d.get("complete") for d in self.ctx["dark_sets"]):
                self.ctx["dark_pause_from"] = "POST_RUN"
                self.ctx["post_uncover"] = False
                self.set_state("AWAIT_UNCOVER", "Post-run dark interrupted; uncover to return to the background prompt")
                return
            self.ctx.pop("dark_pause_from", None)
            self.set_state("AWAIT_UNCOVER", "Restore the fiber and confirm the input is open.")
            return
        if st.get("dark_pause_from"):
            if st.get("dark_target"):
                self.ctx.pop("dark_target", None)
                phase = "AWAIT_UNCOVER"
            paused = "AWAIT_COVER" if phase == "AWAIT_COVER" else "AWAIT_UNCOVER"
            self.set_state(paused, "Recording is paused; confirm the input position before continuing")
            return
        if st.get("night_prompt_deadline") and self.ctx["uncovered"]:
            # Re-use the journaled deadline/decision. An interrupted raw set may be retried
            # within the window, and a fully written set is recognized before starting another.
            self.set_state("POST_RUN", "Resuming the nighttime spectrum decision")
            self._tick_post_run()
            return
        if phase == "DARK" and not self.ctx["uncovered"] and not st.get("pre_done") and plan.pre_darks:
            self.ctx["dark_pause_from"] = "STANDBY"
            self.set_state("AWAIT_UNCOVER", "Pre-run dark interrupted; uncover the input before continuing")
            return
        if any(d["label"] == "post" and d.get("complete") for d in self.ctx["dark_sets"]):
            self._finalize("covered post-run darks recorded before interruption")
            return
        ended = (phase == "POST_RUN" or st.get("stop_req") or "recording_end_local" in meta
                 or any(d.get("label") == "post" for d in self.ctx["dark_sets"]))
        if ended:
            self.log("resume_post_run", "recording had already ended; post-run dark set still needed")
            self._end_recording(); return
        if now >= t_stop:
            if "recording_end_local" not in meta and last:
                meta["recording_end_local"] = iso_local(int(last))
            self.log("resume_after_stop", "scheduled stop passed while interrupted")
            self._end_recording(); return
        if plan.pre_darks and not self.ctx["pre_done"]:
            self.log("warning", "pre-run dark set was not completed before the interruption; rely on the post-run set")
        if not self.ctx["uncovered"] and self.ctx["pre_done"]:
            self.set_state("AWAIT_UNCOVER", "resumed: uncover the input, then Continue"); return
        if now < t_start:
            self.set_state("STANDBY", f"resumed; waiting for {t_start:%H:%M:%S}")
        else:
            self._begin_recording()

    # ---------------------------------------------------------------- darks
    def _sky_is_dim(self):
        """Screen just the optional early USB650 opportunity; midnight spectra accept any light level."""
        c = self.ctx
        if not c or self.state != "POST_RUN":
            return False
        restore = self.dev.int_us
        longest = max(c["dark_ladder"])
        mask = self._win()
        native_max = self.dev.max_counts
        short = None
        covered = self.darks if any(s.get("complete") and s["label"] != "night" for s in c["dark_sets"]) else {}
        try:
            if any(u not in covered for u in c["dark_ladder"]) and longest >= 2 * self.dev.min_us:
                self._set_int(self.dev.min_us, "night screening baseline", log=False)
                short = np.mean([self._scan() for _ in range(background.PROBE_FRAMES)], axis=0)

            got = self._set_int(longest, "night screening probe", log=False)
            for _ in range(background.PROBE_FRAMES):
                background.screen_counts(self._scan(), covered.get(got, short), mask, native_max, self.lv["sat"])
            return True
        except background.BrightBackground as exc:
            self.log("night_background_rejected", str(exc))
            return False
        finally:
            self._set_int(restore, "restore after night screening", log=False)

    def _archive_night_spectra(self):
        self._dark_set("night")
        self._notify_night_saved(self.ctx["dark_sets"][-1])

    def _notify_night_saved(self, record):
        c = self.ctx
        when, model = record["end_local"], self.dev.model
        text = (f"Raw open-port night spectra saved at {when} on {model} for later analysis. "
                "Eligible as the next day's background. Outdoor lighting may contribute. A covered dark can be added later.")
        notice = dict(text=text, acquired_local=when, session=record["session"], model=model,
                      covered=False, use_for_background=False, eligible_for_next_day=True, dir=str(c["dir"]))
        if c["meta"].get("background_notification") != notice:
            c["meta"]["background_notification"] = notice
            self._save_meta()
            self.log("night_background_recorded", text)
        self.emit("background_notification", **notice)

    def _dark_set(self, label):
        c = self.ctx
        c["dark_session"] += 1
        sid = c["dark_session"]
        covered = label != "night"
        table = "dark_scans" if covered else "night_spectra"
        record = dict(session=sid, label=label, covered=covered, use_for_background=covered,
                      hdf5_group=table, complete=False, start_local=iso_local(wall_ns()))
        if not covered:
            record.update(purpose="open_port_spectrum", eligible_for_next_day=True, port_state="presumed_open", consent=c.get("night_answer"),
                          prompt_deadline=c.get("night_prompt_deadline"))
        c["dark_sets"].append(record)
        restore = self.dev.int_us
        lad = c.get("dark_ladder") or c["ladder"]
        description = f"{label} dark" if covered else "raw open-port night spectra"
        self.set_state("DARK", f"{description}: {len(lad)} integration times")
        self.log("dark_start", f"session {sid} ({label}); integration times {[u / 1000 for u in lad]} ms")
        previous_mode = self.dev.mode if self.dev.simulated else None
        if self.dev.simulated and covered:
            self.dev.mode = "dark"
        total = sum(dark_scan_count(u, c["plan"].dark_s_per_int) for u in lad)
        done = 0
        means, longest = {}, []
        try:
            for us in lad:
                got = self._set_int(us, "dark set", log=False)
                n = dark_scan_count(got, c["plan"].dark_s_per_int)
                acc = 0.0
                for _ in range(n):
                    y = self._scan()
                    returned_ns = wall_ns()
                    done += 1
                    acc = acc + y
                    if covered and us == max(lad) and len(longest) < MAX_HOT_PIXEL_SCANS:
                        longest.append(y)
                    c["writer"].add(table, dict(t_wall_ns=np.int64(returned_ns), int_us=np.int32(got),
                                                session=np.int32(sid), label=label, spectrum=y.astype(np.float32)))
                    self.emit_scan(y)
                    self.emit("progress", what=f"{description} {got / 1000:g} ms", frac=done / total)
                    if done % RAW_SUBMIT_FRAMES == 0:
                        c["writer"].submit()
                means[got] = acc / n
                c["writer"].maybe_flush(force=True)
            record.update(complete=True, n_scans=done, end_local=iso_local(wall_ns()))
            if label == "pre":
                c["pre_done"] = True
            if covered:
                self.darks = means
                self.emit("darks", darks={k: v.astype(np.float32) for k, v in means.items()})
            self.log("dark_end", f"session {sid} ({label}), {done} scans")
            if longest:
                self._hot_from_darks(sid, label, longest, got)
        except Exception as exc:
            record.update(error=str(exc), n_scans=done, end_local=iso_local(wall_ns()))
            self.log("dark_set_failed", f"session {sid} ({label}): {exc}")
            raise
        finally:
            if self.dev.simulated:
                self.dev.mode = previous_mode
            try:
                c["meta"]["dark_sets"] = c["dark_sets"]
                self._save_meta()
                self._save_state()
            finally:
                self._set_int(restore, "after darks", log=False)

    def _hot_from_darks(self, sid, label, scans, int_us):
        """Hot/cold pixels from one dark set; the run keeps the union over its sets (metadata only, raw data untouched)."""
        c = self.ctx
        try:
            hot, cold = hotpix.find(scans)
        except Exception as e:
            self.emit("error", text=f"hot-pixel search failed: {e!r}"); return
        h = c["meta"].setdefault("hot_pixels", dict(method=hotpix.METHOD, k=hotpix.K, min_fraction=hotpix.MIN_FRACTION,
                                                     window_px=hotpix.WINDOW, sets=[], hot=[], cold=[]))
        h["sets"].append(dict(session=sid, label=label, int_us=int_us, n_scans=len(scans), hot=hot, cold=cold))
        h["hot"] = sorted(set(h["hot"]) | set(hot)); h["cold"] = sorted(set(h["cold"]) | set(cold))
        (c["dir"] / "run_metadata.json").write_text(json.dumps(c["meta"], indent=1, default=str))
        c["writer"].set_attrs(hot_pixels=h["hot"], cold_pixels=h["cold"])
        hotpix.save(self.dev.serial, dict(hot=hot, cold=cold, int_us=int_us, n_scans=len(scans), label=label,
                                          run=c["dir"].name, pixels=len(self.dev.wavelengths), k=hotpix.K,
                                          min_fraction=hotpix.MIN_FRACTION))
        wl = self.dev.wavelengths
        self.log("hot_pixels", f"{label} darks at {int_us / 1000:g} ms: {len(hot)} hot, {len(cold)} cold; hot at "
                               + ", ".join(f"{wl[i]:.1f}" for i in hot[:40]) + " nm")
        self.emit("hot_pixels", hot=h["hot"], cold=h["cold"], int_us=int_us, source=f"{label}-run darks of this run")

    # ---------------------------------------------------------------- recording
    def _begin_recording(self):
        c = self.ctx
        slot_ns = int(c["plan"].slot_s * 1e9)
        m0 = mono_ns(); w0 = wall_ns()
        c.update(slot_ns=slot_ns, m0=m0 + (slot_ns - (w0 % slot_ns)), k=0, overhead_ns=2e6)
        c["used_us"].add(self.dev.int_us)
        c["uncovered"] = True
        self.log("recording_start", f"segment {c['segment']}; slot {c['plan'].slot_s} s, "
                                    + ("every frame saved" if c["plan"].save_all_frames else f"{len(c['bursts'])} bursts scheduled"))
        self.set_state("RECORDING")

    def _with_background(self, row, field):
        # Counts at acquisition time. Never substitute a nearby exposure.
        dark = self.darks.get(int(row["int_us"]))
        raw = row[field]
        row[field + "_corrected"] = (np.full_like(raw, np.nan) if dark is None
                                     else (raw - dark).astype(np.float32))
        row["background_matched"] = np.uint8(dark is not None)
        return row

    def _record_slot(self):
        c = self.ctx; w = c["writer"]; p = c["plan"]
        if c["stop_req"] or now_local() >= c["t_stop"]:
            self.log("recording_stop", "stop requested" if c["stop_req"] else "scheduled stop time")
            self._end_recording(); return
        if c["bursts"] and now_local() >= c["bursts"][0]:
            c["bursts"].pop(0); self._burst(); return
        if w.backlog_bytes() > WRITE_BACKLOG_BYTES and not self._wait_for_disk():
            return
        raw = c.get("raw")
        save = raw is not None or p.save_all_frames; bid = raw["id"] if raw else 0
        s0 = c["m0"] + c["k"] * c["slot_ns"]; s1 = s0 + c["slot_ns"]
        us = self.dev.int_us
        # 0.3.13: at short exposures the frame loop never idles, because a frame that finishes while nobody is reading is lost
        # (hardware: about one per slot at 10 ms). A frame belongs to the slot its return time falls in; the one that returns
        # past the slot's end is kept as the first frame of the next.
        stream = us * 1000 * STREAM_MIN_FRAMES <= c["slot_ns"]
        carry = c.pop("carry", None)
        if carry is not None and (carry["us"] != us or not s0 - 2000 * us <= carry["m"] < s1):
            carry = None                 # an exposure change or a jump of the slot grid: not one of this slot's frames
        if carry is None:
            while mono_ns() < s0:
                time.sleep(max(0.0, min(0.002, (s0 - mono_ns()) / 1e9)))   # clamp: the clock is read twice (0.1.0 bug: negative sleep)
        win = self._win()
        acc = 0.0; acc2 = 0.0; n = 0; bmax = 0.0; nsat = 0
        tw0 = wall_ns() if carry is None else max(carry["t"] - us * 1000, c.get("last_end_ns", 0) + 1)
        tw1 = tw0; late_ns = 0
        while True:
            if stream:
                if carry is not None:
                    y, t_ret, m_ret = carry["y"], carry["t"], carry["m"]; carry = None
                else:
                    y = self._scan(); m_ret = mono_ns(); t_ret = wall_ns()
                if n > 0 and m_ret >= s1:
                    c["carry"] = dict(y=y, t=t_ret, m=m_ret, us=us)
                    late_ns = max(0, m_ret - s1 - us * 1000)
                    break
                tw1 = t_ret
            else:
                if n > 0 and mono_ns() + us * 1e3 + c["overhead_ns"] > s1:
                    break
                ts = mono_ns(); y = self._scan(); t_ret = wall_ns()
                c["overhead_ns"] = 0.8 * c["overhead_ns"] + 0.2 * max(0.0, (mono_ns() - ts) - us * 1e3)
                tw1 = t_ret
            acc = acc + y; acc2 = acc2 + y * y; n += 1
            if save:
                w.add("burst", self._with_background(dict(t_wall_ns=np.int64(t_ret), int_us=np.int32(us), burst_id=np.int32(bid), spectrum=y.astype(np.float32)), "spectrum"))
                if raw:
                    raw["n"] += 1; raw["t1"] = t_ret
                    raw.setdefault("t0", t_ret)
            m = float(despiked(y[win]).max()); bmax = max(bmax, m); nsat += int(m >= self.lv['sat'])
            self.emit_scan(y)
        if not stream:
            tw1 = wall_ns()
            late_ns = max(0, mono_ns() - s1)
        c["last_end_ns"] = tw1
        mean = acc / n
        sd = np.sqrt(np.maximum(acc2 / n - mean ** 2, 0) * n / (n - 1)) if n > 1 else np.full(len(mean), np.nan)
        p995 = float(np.percentile(despiked(mean[win]), 99.5))
        c["last_p995"] = p995; c["last_p995_us"] = us
        row = dict(t_wall_ns=np.int64((tw0 + tw1) // 2), t_start_wall_ns=np.int64(tw0), t_end_wall_ns=np.int64(tw1),
                   slot_index=np.int64(c["k"]), segment=np.int16(c["segment"]), int_us=np.int32(us), n_scans=np.int16(n), max_raw_window=np.float32(bmax),
                   p995_mean_window=np.float32(p995), n_saturated_scans=np.int16(nsat),
                   overrun_ms=np.float32(late_ns / 1e6), mean=mean.astype(np.float32))
        if p.store_sd:
            row["sd"] = round_mantissa(sd)
        temp = None
        if c.get("temp"):
            temp = self.dev.temperature_c()
            row["temperature_c"] = np.float32(np.nan if temp is None else temp)
        w.add("blocks", self._with_background(row, "mean"))
        c["n_slots"] += 1; c["n_sat"] += int(nsat > 0); c["last_slot_ns"] = int(row["t_wall_ns"])
        self.emit("slot", t_ns=int(row["t_wall_ns"]), int_us=us, n=n, bmax=bmax, p995=p995, nsat=nsat, temp_c=temp,
                  mean=mean.astype(np.float32), n_slots=c["n_slots"], n_sat_slots=c["n_sat"], size_mb=w.size_mb(),
                  next_burst=c["bursts"][0].isoformat() if c["bursts"] else "")
        if raw:                          # one integration time for the whole window; exposure control waits for its end
            pass
        elif self.auto:
            self._auto_exposure(bmax, p995)
        elif self.backoff:
            self._backoff(bmax)
        c["k"] = max(c["k"] + 1, int((mono_ns() - c["m0"]) // c["slot_ns"]))
        if raw and c["k"] >= raw["until_k"]:
            self._close_raw()
        if mono_ns() - c.get("clock_m", 0) > CLOCK_EVERY_NS:
            self._clock_check("hourly")
        self._drain_clock()
        if w.maybe_flush():
            while w.notes:
                self.log("storage", w.notes.pop(0))
            self._save_state()
        elif save and w.pending("burst") >= RAW_SUBMIT_FRAMES:
            w.submit()

    def _wait_for_disk(self) -> bool:
        """The file thread has fallen far behind (a drive gone or stalled). Acquisition pauses rather than dropping rows or
        filling the memory; the gap is logged. False if the run ended meanwhile."""
        c = self.ctx; w = c["writer"]; t0 = mono_ns()
        self.log("writer_backlog", f"{w.backlog_bytes() / 2 ** 20:.0f} MB not yet written; acquisition paused until the disk catches up")
        self.emit("error", text="the data disk has fallen behind: acquisition is paused. Check the drive that holds the run.")
        while (w.backlog_bytes() > WRITE_BACKLOG_BYTES / 2 and self.ctx is c and self.state in ("RECORDING", "BURST")
               and not c["stop_req"] and now_local() < c["t_stop"]):
            time.sleep(0.2)
            self._drain()
        if self.ctx is not c or self.state not in ("RECORDING", "BURST"):
            return False
        self.log("writer_backlog_end", f"paused {(mono_ns() - t0) / 1e9:.1f} s")
        c["k"] = max(c["k"], int((mono_ns() - c["m0"]) // c["slot_ns"]) + 1)
        return not c["stop_req"]

    def _close_raw(self):
        """End an inline raw window. Frames that do not fill a chunk stay held for the next window, so the file has no holes."""
        c = self.ctx; r = c.pop("raw", None)
        if not r:
            return
        n = r["n"]; span = (r.get("t1", 0) - r.get("t0", 0)) / 1e9
        rate = (n - 1) / span if span > 0 else 0.0
        self.log("burst_end", f"#{r['id']}, {n} scans ({rate:.1f} per s)")
        c["meta"].setdefault("bursts_done", []).append(dict(id=r["id"], local=iso_local(wall_ns()), int_ms=r["us"] / 1000, scans=n,
                                                             scans_per_s=round(rate, 2), mode="inline"))
        c["writer"].submit()
        self._save_meta()
        if self.state == "BURST":
            self.set_state("RECORDING")

    def _burst(self):
        c = self.ctx; p = c["plan"]; w = c["writer"]; c["burst_id"] += 1; bid = c["burst_id"]
        if c.get("raw"):                 # the next burst is due while one is open: one window, frames saved once
            c["raw"]["until_k"] = max(c["raw"]["until_k"], c["k"] + math.ceil(p.burst_s / p.slot_s))
            self.log("burst_merged", f"#{bid} joins #{c['raw']['id']}")
            return
        restore = self.dev.int_us
        us = min(restore, burst_us(p, self.dev.min_us, self.dev.max_us))     # 0.3.8: never snapped onto the slot ladder
        if c.get("last_p995") is not None:
            pred = c["last_p995"] * us / c["last_p995_us"]
            if pred < p.burst_min_counts:
                self.log("burst_skipped", f"#{bid}, predicted p99.5 {pred:.0f} counts at {us / 1000:g} ms "
                                          f"(< {p.burst_min_counts:.0f})")
                return
        if us == restore:                # 0.3.13: the same time as the slots, so nothing needs to stop
            c["raw"] = dict(id=bid, us=us, n=0, until_k=c["k"] + math.ceil(p.burst_s / p.slot_s))
            self.set_state("BURST", f"#{bid}: {us / 1000:g} ms, {p.burst_s:g} s")
            self.log("burst_start", f"#{bid}, {us / 1000:g} ms, {p.burst_s:g} s")
            return
        c.pop("carry", None)
        self._set_int(us, f"burst {bid}", log=False)
        self.set_state("BURST", f"#{bid}: {us / 1000:g} ms, {p.burst_s:g} s")
        self.log("burst_start", f"#{bid}, {us / 1000:g} ms, {p.burst_s:g} s")
        t_end = mono_ns() + int(p.burst_s * 1e9); n = 0; w.submit()
        t_stop_ns = wall_ns() + int((c["t_stop"] - now_local()).total_seconds() * 1e9)
        try:
            while mono_ns() < t_end and not c["stop_req"] and wall_ns() < t_stop_ns and "pending_dark_pause" not in c:
                y = self._scan(); n += 1
                w.add("burst", self._with_background(dict(t_wall_ns=np.int64(wall_ns()), int_us=np.int32(us), burst_id=np.int32(bid), spectrum=y.astype(np.float32)), "spectrum"))
                self.emit_scan(y)
                if n % RAW_SUBMIT_FRAMES == 0:
                    w.submit()
                self._drain()
                if self.ctx is not c:    # interrupted from inside the loop: that path closed the run
                    return
        except Exception:                # do not stay at the burst's time, or in BURST
            self._set_int(restore, "after a failed burst", log=False)
            self.set_state("RECORDING")
            raise
        w.submit()
        self.log("burst_end", f"#{bid}, {n} scans ({n / p.burst_s:.1f} per s)")
        c["meta"].setdefault("bursts_done", []).append(dict(id=bid, local=iso_local(wall_ns()), int_ms=us / 1000, scans=n,
                                                             scans_per_s=round(n / p.burst_s, 2)))
        self._save_state()
        self._set_int(restore, "after burst", log=False)
        c["k"] = int((mono_ns() - c["m0"]) // c["slot_ns"]) + 1
        if self.state == "BURST":
            self.set_state("RECORDING")
        if "pending_dark_pause" in c:
            self._c_pause_dark(c.pop("pending_dark_pause"))

    def _clock_check(self, when, sync=False):
        """SNTP offset at Start, hourly and at Stop. Hourly runs in a thread so a slow network never delays a slot."""
        if self.ctx is not None:
            self.ctx["clock_m"] = mono_ns()
        job = lambda: self._clock_q.put((when, clock.sntp_query()))  # noqa: E731
        if sync:
            job(); self._drain_clock()
        else:
            threading.Thread(target=job, daemon=True, name="LightKeeperClock").start()

    def _drain_clock(self):
        c = self.ctx
        while c is not None:
            try:
                when, r = self._clock_q.get_nowait()
            except queue.Empty:
                return
            r = dict(r, when=when, local=iso_local(wall_ns()))
            c["meta"].setdefault("clock_checks", []).append(r)
            w32 = sys.platform != "win32" or clock.w32time_running(str(c["meta"].get("time_sync_status", "")))
            if r["ok"]:
                c["meta"].update(clock_offset_s=r["offset_s"], clock_rtt_s=r["rtt_s"])
                self.log("clock_check", f"{when}: offset {r['offset_s']:+.3f} s, rtt {r['rtt_s']:.3f} s ({r['server']})")
            else:
                self.log("clock_check_failed", f"{when}: {r['error']}")
            warn = (not w32) or (r["ok"] and abs(r["offset_s"]) > clock.WARN_OFFSET_S)
            self.emit("clock", ok=r["ok"], offset_s=r.get("offset_s"), rtt_s=r.get("rtt_s"), w32time=w32, warn=warn)
            self._save_meta()

    def _end_recording(self):
        c = self.ctx
        self._close_raw()
        self._clock_check("stop", sync=True)
        c["writer"].maybe_flush(force=True)
        if "recording_end_local" not in c["meta"] or self.state in ("RECORDING", "BURST"):
            c["meta"]["recording_end_local"] = iso_local(wall_ns())
        c["meta"].update(n_slots=c["n_slots"], n_slots_with_saturation=c["n_sat"],
                         n_bursts=c["burst_id"], integration_times_used_ms=sorted(u / 1000 for u in c["used_us"]))
        (c["dir"] / "run_metadata.json").write_text(json.dumps(c["meta"], indent=1, default=str))
        if c["plan"].post_darks:
            c.setdefault("post_wait_ns", wall_ns())
            self.set_state("POST_RUN", "Recording finished. A covered detector dark can be taken now.")
            self.emit("need_post_dark")
        else:
            self._finalize("post-run darks not planned")

    def _c_night_decision(self, folder, deadline, cover):
        c = self.ctx
        if (not c or self.state != "NIGHT_PROMPT" or type(cover) is not bool
                or folder != str(c["dir"]) or deadline != c.get("night_prompt_deadline")):
            return
        if now_local().timestamp() < deadline:
            if cover:
                c["night_answer"] = "cover_requested"
                self._c_pause_dark()
                return
            c["night_answer"] = "declined"
            self._save_state()
        self._tick_post_run()

    def _tick_post_run(self):
        c = self.ctx
        now = now_local().timestamp()
        next_plan = c.get("next_plan")
        next_start = next_plan.start_dt().timestamp() if next_plan else float("inf")
        if now >= next_start - 60:
            self.log("background_deferred", "Arming next acquisition; a covered dark can be added later")
            self._finalize("next acquisition due"); return
        plan = c["plan"]
        if not plan.auto_background or not c["uncovered"]:
            return
        ended = dt.datetime.fromisoformat(c["meta"]["recording_end_local"])
        begin, end = night_background_window(min(ended, c["t_stop"]))
        model = str(c["meta"]["device"].get("model", "")).upper().replace(" ", "").replace("-", "")
        early = plan.early_sky_background and "USB650" in model
        earliest = min(begin.timestamp(), ended.timestamp() + 60) if early else begin.timestamp()
        if now < earliest and not c.get("night_prompt_deadline"):
            return
        # A completed manual run dark satisfies the fallback; pre-run darks still get a post-run check.
        if any(d.get("complete") and d["label"] in ("manual", "post", "night") for d in c["dark_sets"]):
            self._finalize("existing background retained"); return
        if now >= end.timestamp():
            if not c.get("night_window_reported"):
                self.log("background_window_missed", "Night capture window ended without a complete set")
                self.emit("background_missed", dir=str(c["dir"]))
                c["night_window_reported"] = True
                self._save_state()
            if next_plan:
                self._finalize("night background unavailable")
            elif self.state == "NIGHT_PROMPT":
                self.set_state("POST_RUN", "Night capture window ended. A covered dark can be added.")
            return
        duration = dark_session_seconds(c["dark_ladder"], plan.dark_s_per_int) + DISCARD * self.dev.int_us / 1e6
        latest = min(end.timestamp(), next_start - 60) - duration
        if now >= latest:
            return
        deadline = c.get("night_prompt_deadline")
        if deadline is None:
            if now + NIGHT_PROMPT_S >= latest:
                return
            if now < begin.timestamp():  # Optional early sky capture only.
                if now < c.get("next_probe_at", 0):
                    return
                c["next_probe_at"] = now + 300
                if not self._sky_is_dim():
                    return
            deadline = now_local().timestamp() + NIGHT_PROMPT_S
            c["night_prompt_deadline"] = deadline
        if now < deadline and c.get("night_answer") is None:
            if self.state != "NIGHT_PROMPT":
                self.set_state("NIGHT_PROMPT", "Awaiting the nighttime spectrum decision")
                self.emit("night_prompt", dir=str(c["dir"]), deadline=deadline)
            return
        if now < c.get("retry_night_at", 0):
            return
        if c.get("night_answer") == "cover_requested":
            # The attended path only returns here after an explicit uncover confirmation.
            c["night_answer"] = "cover_cancelled"
        c.setdefault("night_answer", "timeout")
        self.set_state("POST_RUN", "Saving raw night spectra with the port open")
        try:
            self._archive_night_spectra()
        except Exception as exc:
            c["retry_night_at"] = now + 60
            self.set_state("POST_RUN", "Raw night acquisition failed; retrying within the capture window")
            self.log("night_capture_failed", repr(exc))
            self.emit("error", text=f"Raw night capture failed: {exc}")
            return
        self._finalize("raw open-port night spectra archived")

    def _advance_day(self):
        """The predecessor stays recoverable until the successor's journal exists on disk."""
        c = self.ctx
        next_plan = RunPlan.from_dict(c["next_day_plan"])
        location = next_plan.out_dir_location or {}
        if "relative_path" in location:
            root = resolve_path(location)
            if root is None:
                raise OSError("The series data volume is unavailable")
            predecessor = root / c["dir"].name
            if predecessor != c["dir"]:
                journal = read_json(predecessor / "run_state.json") or {}
                if (journal.get("series_id") != next_plan.series_id or journal.get("phase") != "ROLLOVER"
                        or journal.get("next_day_dir") != c["next_day_dir"]
                        or journal.get("serial") != c["meta"]["device"]["serial"]):
                    raise OSError("The remounted data volume has no matching predecessor journal")
                c["dir"] = predecessor
        folder = c["dir"].parent / c["next_day_dir"]
        if folder.parent != c["dir"].parent or folder.name == c["dir"].name:
            raise ValueError("Invalid next acquisition folder in run journal")
        st = read_json(folder / "run_state.json") or {}
        known = (st.get("series_id") == next_plan.series_id and st.get("day_index") == next_plan.day_index
                 and st.get("previous_day") == c["dir"].name and st.get("serial") == c["meta"]["device"]["serial"])
        if folder.exists() and not known:
            # Crash before creating the child's journal, or another owner chose that name. Preserve the directory.
            folder = self._daily_dir(folder.parent, next_plan.start_dt(), next_plan.label)
            c["next_day_dir"] = folder.name
            self._save_state()
        if not known and next_plan.stop_dt().timestamp() <= now_local().timestamp():
            # A prolonged outage can expire several windows. Stay on the original calendar.
            self.log("day_missed", f"{next_plan.label}: scheduled stop passed while recorder was unavailable")
            future = following_day(next_plan, next_plan.start_dt(), next_plan.stop_dt())
            if future:
                c.update(next_day_plan=future.to_dict(), next_day_dir=self._daily_dir(folder.parent, future.start_dt(), future.label).name,
                         retry_rollover_at=0)
                self._save_state()
                return
            c.pop("next_day_dir", None); c.pop("next_day_plan", None)
            next_plan = None
        if not c["writer"].closed:
            c["writer"].close()
        if not (c["dir"] / "run_summary.json").exists():
            self._queue_report(c["dir"])
        if next_plan is None or (known and st.get("status") != "open"):
            self._wait_for_reports()
            self._save_state(status="closed")
            self.ctx = None
            self.emit("run_closed", dir=str(c["dir"]), rows=c["writer"].snapshot()[0])
            prevent_sleep(False)
            self.set_state("PREVIEW")
            return
        self.ctx = None
        self.state = "IDLE"
        try:
            if known:
                self._c_resume(folder, source="supervisor_restart")
            else:
                self._c_start(next_plan.to_dict(), previous_day=c["dir"].name, reserved_dir=folder)
            child = read_json(folder / "run_state.json") or {}
            if child.get("series_id") != next_plan.series_id or (not self.ctx and child.get("status") != "closed"):
                raise RuntimeError(f"Could not arm {folder.name}; retaining predecessor for retry")
        except Exception:
            if self.ctx and self.ctx is not c:
                self._close_writer()
            self.ctx, self.state = c, "ROLLOVER"
            raise
        old_state = read_json(c["dir"] / "run_state.json")
        old_state.update(status="closed", updated_local=iso_local(wall_ns()))
        write_json_atomic(c["dir"] / "run_state.json", old_state)
        self.emit("day_closed", dir=str(c["dir"]), next_dir=str(folder), rows=c["writer"].snapshot()[0],
                  post_dark_saved=any(d["label"] == "post" and d.get("complete") for d in c["dark_sets"]))

    def _finalize(self, why):
        c = self.ctx
        if c is None:
            return
        if not c["writer"].closed:
            c["writer"].maybe_flush(force=True)
        c["meta"].update(final_local=iso_local(wall_ns()), finalize_reason=why, files=c["writer"].files,
                         rows=c["writer"].rows, dark_sessions=c["dark_session"])
        (c["dir"] / "run_metadata.json").write_text(json.dumps(c["meta"], indent=1, default=str))
        next_plan = c.get("next_plan")
        if next_plan:
            folder = self._daily_dir(c["dir"].parent, next_plan.start_dt(), next_plan.label)
            c.update(next_day_dir=folder.name, next_day_plan=next_plan.to_dict())
            self.set_state("ROLLOVER", f"Arming {next_plan.label}")
        else:
            self._save_state(status="closed")
        self._close_writer()
        self.log("run_closed", why)
        if next_plan:
            self._advance_day()
            return
        self._queue_report(c["dir"])
        self._wait_for_reports()
        self.emit("run_closed", dir=str(c["dir"]), rows=c["writer"].snapshot()[0])
        self.ctx = None
        prevent_sleep(False)
        self.set_state("PREVIEW" if self.dev is not None else "DISCONNECTED")

    def _queue_report(self, folder):
        if folder not in self._report_jobs:
            self._report_jobs[folder] = self._report_pool.submit(self._write_report, folder)

    def _wait_for_reports(self):
        for folder, job in self._report_jobs.items():
            try:
                job.result()
            except Exception as exc:
                self.emit("error", text=f"Reporting for {folder}: {exc!r}")

    def _write_report(self, folder):
        # The recorder can already own another day's context. Read the finalized metadata
        # and write every artifact and event exclusively in the completed day's directory.
        meta = read_json(folder / "run_metadata.json")
        if not meta:
            raise OSError(f"Missing report metadata in {folder}")
        events = Events(folder / "events.csv")

        def note(kind, detail):
            self.emit("log", text=f"{folder.name} {events(kind, detail)}")

        # A covered reference added after closure belongs to later reanalysis.
        # Give the original figures and summary the same acquisition-time inputs,
        # even when a report runs concurrently with the next day.
        files = sorted(p for p in folder.glob("spectra_*.h5") if not p.name.startswith("spectra_late_"))
        figures = {}
        try:
            from .runplots import export_run_figures

            figures = export_run_figures(folder, meta, files=files)
        except Exception as e:
            note("run_figures_failed", repr(e))
        try:                                     # one file that answers "was this a good run?"; never fatal
            summ = runview.summarize(folder, meta, files=files)
            if figures:
                summ["spectrograms"] = figures
            write_json_atomic(folder / "run_summary.json", summ)
            note("run_summary", f"usable {summ.get('usable_light', {}).get('first_local', '-')} to "
                                    f"{summ.get('usable_light', {}).get('last_local', '-')}, {summ['slots']['recorded']} slots, "
                                    f"{len(summ['integration_changes'])} integration changes")
        except Exception as e:
            note("run_summary_failed", repr(e))

    def _shutdown(self):
        self._report_pool.shutdown(wait=True)
        prevent_sleep(False)
        if self.dev is not None:
            try:
                self.dev.close()
            except Exception:
                pass
            self.dev = None
