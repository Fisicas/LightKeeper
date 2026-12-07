"""LightKeeper background recorder: one process per run, independent of the window.

* owns the spectrometer (opened by serial) and runs the acquisition Engine thread;
* shows the LightKeeper icon in the Windows notification area while the run exists (badge colour = state) with a menu
  for the steps that need a person (Continue after uncovering, post-run darks, Stop, Interrupt) and balloon messages;
* serves any number of LightKeeper windows on 127.0.0.1 (authkey in the session file under %LOCALAPPDATA%\\LightKeeper),
  so closing or crashing a window never touches the recording;
* exits when the run is closed (code 0) or interrupted for a later resume (code 10). Any other exit is treated by the
  supervisor as a crash and the run is resumed from run_state.json.

Start:   LightKeeper.py --recorder --plan <plan.json> --serial <serial> [--device-id N]
Resume:  LightKeeper.py --recorder --resume <run folder>
(Normally started through the supervisor: LightKeeper.py --supervisor ..., see supervisor.py.)
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import faulthandler
import os
import queue
import secrets
import sys
import threading
import time
import traceback
from multiprocessing.connection import Listener
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets as Q

from . import APP_NAME, VERSION, night_prompt
from .devices import shutdown_sdk
from .engine import Engine
from .icons import state_icon
from .link import RUN_COMMANDS
from .procs import (EXIT_DONE, EXIT_INTERRUPTED, EXIT_NO_DEVICE, EXIT_REFUSED, app_home, entry_args, pid_alive, read_json,
                    recovery_deadline, register_open_run, remove_legacy_logon_entries, session_path, set_watchdog_task, spawn_detached,
                    sync_watchdog, unregister_open_run, windows_boot_id, windows_boot_time, write_json_atomic)
from .schedule import RunPlan
from .storage import LOCAL_TZ

HISTORY_RECENT = 900          # slot events kept in full for a window that attaches (last ~15 min at 1 s slots)
POST_DARK_REMIND_S = 900     # repeat the post-run dark reminder every 15 min until the darks are taken or skipped
HISTORY_SPARSE = 2400         # older slots kept every N-th (N doubles as needed) so a late window still sees the day
LABELS = {"RECORDING": "recording", "BURST": "fast burst", "STANDBY": "armed, waiting for the start time",
          "DARK": "acquiring background", "AWAIT_COVER": "paused for a covered dark",
          "AWAIT_UNCOVER": "waiting: uncover the input, then Continue",
          "POST_RUN": "recording finished: post-run darks needed", "NIGHT_PROMPT": "night spectrum decision",
          "WAITING_DEVICE": "waiting for the spectrometer",
          "PREVIEW": "closing", "IDLE": "connected", "DISCONNECTED": "starting"}


def _has_console(stream) -> bool:
    """isatty() alone is not enough on Windows: it is also true of NUL, which is what the supervisor gives the recorder."""
    try:
        if stream is None or not stream.isatty():
            return False
        if sys.platform.startswith("win"):
            import ctypes
            import msvcrt
            mode = ctypes.c_ulong()
            return bool(ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno())), ctypes.byref(mode)))
        return True
    except (OSError, ValueError):
        return False


class _QuietLog:
    """print() to the log file; a full disk must not raise inside the recorder for the sake of a message."""

    def __init__(self, f):
        self.f = f

    def write(self, s):
        try:
            return self.f.write(s)
        except (OSError, ValueError):
            return 0

    def flush(self):
        try:
            self.f.flush()
        except (OSError, ValueError):
            pass


class Hub:
    """Local server. Each window gets its own sender thread and bounded queue: a frozen window is dropped, never waited for."""

    def __init__(self, on_command, snapshot):
        self.authkey = secrets.token_bytes(32)
        self.listener = Listener(("127.0.0.1", 0), authkey=self.authkey)
        self.port = self.listener.address[1]
        self.on_command, self.snapshot = on_command, snapshot
        self.lock = threading.Lock()
        self.clients: list[tuple] = []          # (conn, queue)
        self._closing = False
        threading.Thread(target=self._accept, name="hub-accept", daemon=True).start()

    def _accept(self):
        while not self._closing:
            try:
                conn = self.listener.accept()
            except Exception:
                if self._closing:
                    return
                time.sleep(0.2); continue
            threading.Thread(target=self._serve, args=(conn,), name="hub-client", daemon=True).start()

    def _serve(self, conn):
        q: queue.Queue = queue.Queue(maxsize=2000)
        try:
            if not conn.poll(10):
                return
            hello = conn.recv()
            if not (isinstance(hello, tuple) and hello and hello[0] == "hello"):
                return
            with self.lock:                     # snapshot + registration atomic w.r.t. broadcast
                conn.send(self.snapshot())
                self.clients.append((conn, q))
            threading.Thread(target=self._sender, args=(conn, q), name="hub-send", daemon=True).start()
            while True:
                msg = conn.recv()
                if isinstance(msg, tuple) and len(msg) == 3 and msg[0] == "cmd" and msg[1] in RUN_COMMANDS:
                    self.on_command(msg[1], tuple(msg[2]))
        except (EOFError, OSError, ConnectionError):
            pass
        except Exception:
            traceback.print_exc()
        finally:
            self._drop(conn)

    def _sender(self, conn, q):
        try:
            while True:
                e = q.get()
                if e is None:
                    return
                conn.send(e)
        except Exception:
            self._drop(conn)

    def _drop(self, conn):
        with self.lock:
            for c in list(self.clients):
                if c[0] is conn:
                    self.clients.remove(c)
                    try:
                        c[1].put_nowait(None)
                    except queue.Full:
                        pass
        try:
            conn.close()
        except Exception:
            pass

    def broadcast(self, e):                     # caller holds self.lock
        for conn, q in list(self.clients):
            try:
                q.put_nowait(e)
            except queue.Full:                  # that window stopped reading: disconnect it
                threading.Thread(target=self._drop, args=(conn,), daemon=True).start()

    @property
    def n_clients(self):
        return len(self.clients)

    def close(self):
        self._closing = True
        try:
            self.listener.close()
        except Exception:
            pass
        with self.lock:
            for conn, q in self.clients:
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass


class Recorder(QtCore.QObject):
    _paired_stop = QtCore.Signal(str)

    def __init__(self, args):
        super().__init__()
        self.args = args
        self.exit_code = None
        self.plan = None; self.run_dir = Path(args.resume) if args.resume else None
        self._registration = None
        self._previous_registrations = {}
        self.background_notification = None
        self.night_prompt = None
        self._prompt_box = self._prompt_key = None
        self._night_manual = False
        self._background_notified_at = 0.0
        self._recovery_stop = None
        if args.resume:
            meta = read_json(self.run_dir / "run_metadata.json") or {}
            st = read_json(self.run_dir / "run_state.json") or {}
            self.plan = RunPlan.from_dict(meta.get("plan", {}))
            self.serial = args.serial or st.get("serial") or meta.get("device", {}).get("serial", "")
            self.run_status = st.get("status")
            if args.resume_source in ("windows_restart", "linux_restart"):
                self._recovery_stop = recovery_deadline(st)
        else:
            self.plan = RunPlan.from_dict(read_json(Path(args.plan)) or {})
            self.serial = args.serial
            self.run_status = None
        self.state, self.detail = "DISCONNECTED", "starting"
        self.device = None; self.run = None; self.darks = None; self.hot = None; self.scan = None; self.int_us = None
        self.dark_source = None
        self.counters = dict(bursts=0, dark_sets=0)
        self.recent = collections.deque(maxlen=HISTORY_RECENT); self.sparse = []; self.sparse_stride = 1; self.n_hist = 0
        self.logs = collections.deque(maxlen=500)
        self.last_slot = None; self._last_scan_tx = 0.0; self._last_err_note = 0.0; self._start_sent = False
        self._run_requested = False   # 0.3.2: start/resume sent; never reconnect after this
        self._show_recovered_run = args.resume_source in ("windows_restart", "linux_restart")
        self._connect_deadline = time.time() + 60; self._next_connect = 0.0; self._connecting = False
        self.engine = Engine()
        self._paired_stop.connect(self._stop_paired_stream)
        self.hub = Hub(self._command, self._snapshot)
        self._write_session()
        self._tray()
        self.engine.start()
        self.timer = QtCore.QTimer(self); self.timer.timeout.connect(self._pump); self.timer.start(40)
        self.slow = QtCore.QTimer(self); self.slow.timeout.connect(self._tick); self.slow.start(1000)
        self._set_state("WAITING_DEVICE", f"opening {self.serial}")
        self._try_connect()

    # ---------------------------------------------------------------- session file / bookkeeping
    def _write_session(self):
        session = dict(
            pid=os.getpid(), port=self.hub.port, authkey=self.hub.authkey.hex(), serial=self.serial, version=VERSION,
            run_dir=str(self.run_dir) if self.run_dir else None, started=dt.datetime.now(LOCAL_TZ).isoformat(),
            supervisor_pid=os.environ.get("LIGHTKEEPER_SUPERVISOR_PID"))
        if self.plan.dual_run_id:
            stream_dir = self.run_dir.parent if self.run_dir else Path(self.plan.out_dir)
            session.update(dual_run_id=self.plan.dual_run_id, dual_stream=self.plan.dual_stream,
                           dual_root=str(stream_dir.parent))
        write_json_atomic(session_path(self.serial), session)

    def _remove_session(self):
        s = read_json(session_path(self.serial))
        if s and int(s.get("pid", -1)) == os.getpid():
            try:
                session_path(self.serial).unlink()
            except FileNotFoundError:
                pass

    # ---------------------------------------------------------------- tray
    def _tray(self):
        self.tray = Q.QSystemTrayIcon(state_icon("WAITING_DEVICE"))
        m = Q.QMenu()
        self.a_title = m.addAction(APP_NAME); self.a_title.setEnabled(False)
        self.a_detail = m.addAction(""); self.a_detail.setEnabled(False)
        m.addSeparator()
        m.addAction("Open LightKeeper window", self._open_window)
        self.a_folder = m.addAction("Open run folder", lambda: self.run_dir and
                                    QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(self.run_dir))))
        m.addSeparator()
        self.a_continue = m.addAction("Continue (input uncovered)", lambda: self._confirm_cmd(
            "continue", "Restore the input", night_prompt.RESTORE, "Continue"))
        self.a_pause_dark = m.addAction("Pause for a covered dark…", lambda: self._command("pause_dark", ()))
        self.a_post = m.addAction("Record post-run darks…", lambda: self._command("pause_dark", ()))
        self.a_record_dark = m.addAction(night_prompt.COVERED, lambda: self._command("collect_dark", ()))
        self.a_cancel_dark = m.addAction("Input is uncovered — cancel dark", lambda: self._command("cancel_dark", ()))
        self.a_skip = m.addAction("Skip post-run darks…", lambda: self._confirm_cmd(
            "finish", "Skip post-run darks", "Close the run WITHOUT a post-run dark set?", "Close without darks"))
        m.addSeparator()
        self.a_stop = m.addAction("Stop run…", lambda: self._confirm_cmd(
            "stop", "Stop run", "Stop the run now? Recording ends after the current slot; the post-run dark set follows.", "Stop run"))
        self.a_int = m.addAction("Interrupt, resume later…", lambda: self._confirm_cmd(
            "interrupt", "Interrupt run", "Stop acquiring and release the spectrometer, but keep the run OPEN.\n\nResume it later from "
            "the LightKeeper window (it continues as a new segment until the scheduled stop, then asks for post-run darks).",
            "Interrupt"))
        self.tray.setContextMenu(m); self._menu = m
        self.tray.activated.connect(lambda r: self._open_window() if r == Q.QSystemTrayIcon.ActivationReason.DoubleClick else None)
        if Q.QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        self._refresh_tray()

    def _open_window(self):
        try:
            spawn_detached(entry_args())
        except Exception as e:
            self._note("Could not open the window", repr(e), "warning")

    def _confirm_cmd(self, cmd, title, text, ok):
        original = (self.state, self.run_dir)
        box = Q.QMessageBox(Q.QMessageBox.Icon.Question, f"{APP_NAME} · {title}", text)
        b = box.addButton(ok, Q.QMessageBox.ButtonRole.AcceptRole); box.addButton("Cancel", Q.QMessageBox.ButtonRole.RejectRole)
        box.setWindowFlag(QtCore.Qt.WindowType.WindowStaysOnTopHint, True)
        box.exec()
        if box.clickedButton() is b and original == (self.state, self.run_dir):
            self._command(cmd, ())

    def _note(self, title, text, level="info", force=False):
        if not self.tray.isVisible():
            return
        if level != "info" and not force and time.time() - self._last_err_note < 300:
            return
        if level != "info":
            self._last_err_note = time.time()
        icon = {"info": Q.QSystemTrayIcon.MessageIcon.Information, "warning": Q.QSystemTrayIcon.MessageIcon.Warning,
                "error": Q.QSystemTrayIcon.MessageIcon.Critical}[level]
        self.tray.showMessage(f"{APP_NAME} · {title}", text, icon, 12000)

    def _refresh_tray(self):
        s = self.state
        run = self.run_dir.name if self.run_dir else "(run not created yet)"
        stop = ""
        if self.run:
            t1 = dt.datetime.fromisoformat(self.run["t_stop"])
            t0 = dt.datetime.fromisoformat(self.run["t_start"])
            stop = f"start {t0:%H:%M} · stop {t1:%a %H:%M}" if s == "STANDBY" else f"stop {t1:%a %H:%M}"
        slots = f"{self.last_slot['n_slots']:,} slots" if self.last_slot else ""
        self.a_title.setText(f"{APP_NAME} · {LABELS.get(s, s)}")
        self.a_detail.setText("  ·  ".join(x for x in (run, stop, slots) if x))
        tip = f"{APP_NAME} · {LABELS.get(s, s)}\n{run}" + (f"\n{stop}" if stop else "") + (f"\n{slots}" if slots else "")
        self.tray.setToolTip(tip[:127])
        self.tray.setIcon(state_icon(s))
        have_run = self.run is not None
        self.a_folder.setEnabled(self.run_dir is not None)
        self.a_continue.setVisible(s == "AWAIT_UNCOVER")
        self.a_pause_dark.setVisible(s in ("RECORDING", "BURST", "STANDBY"))
        self.a_record_dark.setVisible(s == "AWAIT_COVER")
        self.a_cancel_dark.setVisible(s == "AWAIT_COVER")
        self.a_post.setVisible(s == "POST_RUN"); self.a_skip.setVisible(s == "POST_RUN")
        self.a_stop.setEnabled(s in ("STANDBY", "RECORDING", "BURST", "AWAIT_UNCOVER"))
        self.a_int.setEnabled(have_run and s in ("STANDBY", "RECORDING", "BURST", "AWAIT_COVER", "AWAIT_UNCOVER", "POST_RUN", "NIGHT_PROMPT"))

    # ---------------------------------------------------------------- commands from windows / tray
    def _command(self, name, args):
        if self.plan.dual_run_id and name in ("stop", "interrupt"):
            self._paired_stop.emit(name)
        elif name == "interrupt":
            self.engine.send("interrupt")
        else:
            self.engine.send(name, *args)

    @QtCore.Slot(str)
    def _stop_paired_stream(self, name):
        if self._run_requested:
            self.engine.send(name)
        else:
            self._exit(EXIT_INTERRUPTED)

    # ---------------------------------------------------------------- device connection
    def _try_connect(self):
        self._connecting = True
        self.engine.send("connect_serial", self.serial, self.plan.edc, self.plan.nlc, self.args.device_id,
                         self.plan.device_backend)

    def _tick(self):
        self._sync_prompt()
        if self._connecting is False and self.state == "WAITING_DEVICE" and self.device is None and not self._run_requested \
                and time.time() >= self._next_connect:
            stop = self._recovery_stop
            if stop and dt.datetime.now(stop.tzinfo) >= stop:
                print("Scheduled stop passed while waiting for the spectrometer", flush=True)
                self._exit(EXIT_REFUSED)
                return
            self._try_connect()
        if self.state in ("RECORDING", "BURST", "STANDBY"):
            self._refresh_tray()
        since = getattr(self, "_post_since", None)
        if (self.state == "POST_RUN" and since and not self.plan.auto_background
                and time.time() - self._post_last >= POST_DARK_REMIND_S):
            self._post_last = time.time()
            self._note("Post-run darks still needed", f"The run ended {(time.time() - since) / 60:.0f} min ago. Choose "
                       "'Record post-run darks…' before covering the input.", "warning", force=True)
            Q.QApplication.beep()
        elif self.state != "POST_RUN":
            self._post_since = None

    # ---------------------------------------------------------------- snapshot for a window that attaches
    def _snapshot(self):
        return dict(type="snapshot", pid=os.getpid(), serial=self.serial, version=VERSION, state=self.state, detail=self.detail,
                    device=self.device, run=self.run, darks=self.darks, dark_source=self.dark_source, hot=self.hot,
                    scan=self.scan, int_us=self.int_us,
                    counters=dict(self.counters), history=list(self.sparse) + list(self.recent), sparse_stride=self.sparse_stride,
                    logs=list(self.logs), last_slot=self.last_slot, background_notification=self.background_notification,
                    night_prompt=self.night_prompt, night_manual=self._night_manual)

    def _keep_history(self, e):
        self.n_hist += 1
        if len(self.recent) == self.recent.maxlen:
            old = self.recent[0]
            if old.get("_k", 0) % self.sparse_stride == 0:
                self.sparse.append(old)
                if len(self.sparse) > HISTORY_SPARSE:
                    self.sparse = self.sparse[::2]; self.sparse_stride *= 2
        e["_k"] = self.n_hist
        self.recent.append(e)

    def _set_state(self, s, detail=""):
        if self.state == "NIGHT_PROMPT" and s == "AWAIT_COVER":
            self._night_manual = True
        if s not in ("AWAIT_COVER", "POST_RUN", "DARK", "AWAIT_UNCOVER"):
            self._night_manual = False
        if s != "NIGHT_PROMPT":
            self.night_prompt = None
        self.state, self.detail = s, detail
        self._refresh_tray()
        QtCore.QTimer.singleShot(0, self._sync_prompt)

    def _sync_prompt(self):
        """One nonmodal desktop prompt per decision even when the main window is closed."""
        state = self.state
        offer = self.night_prompt if state == "NIGHT_PROMPT" else None
        key = None
        if offer:
            seconds = night_prompt.seconds_remaining(offer["deadline"])
            if seconds:
                key = (state, offer["dir"], offer["deadline"])
                text, yes, no = night_prompt.question(seconds), night_prompt.YES, night_prompt.NO
        elif state in ("AWAIT_COVER", "AWAIT_UNCOVER") and (self._night_manual or not self.hub.n_clients):
            key = (state, str(self.run_dir))
            if state == "AWAIT_COVER":
                if self._night_manual:
                    text, yes, no = night_prompt.COVER, night_prompt.COVERED, "Fiber restored — cancel"
                else:
                    text = "Recorder paused. Fully cover the spectrometer input before recording the dark."
                    yes, no = "Input covered — record", "Port open — cancel"
            else:
                text, yes, no = night_prompt.RESTORE, night_prompt.RESTORED, None
        if key == self._prompt_key:
            if offer and key and self._prompt_box is not None:
                self._prompt_box.setText(text)
            return
        self._prompt_key = key
        if self._prompt_box is not None:
            self._prompt_box.hide()
            self._prompt_box.deleteLater()
            self._prompt_box = None
        if key is None:
            return

        box = Q.QMessageBox(Q.QMessageBox.Icon.Question, f"{APP_NAME} · Night spectrum" if offer else
                            f"{APP_NAME} · Covered dark", text)
        self._prompt_box = box
        box.setInformativeText(Path(key[1]).name)
        box.setWindowFlag(QtCore.Qt.WindowType.WindowStaysOnTopHint, True)
        box.setWindowModality(QtCore.Qt.WindowModality.NonModal)
        accept = box.addButton(yes, Q.QMessageBox.ButtonRole.AcceptRole)
        if no:
            box.addButton(no, Q.QMessageBox.ButtonRole.ActionRole)
        dismiss = box.addButton("Dismiss", Q.QMessageBox.ButtonRole.RejectRole)
        box.setEscapeButton(dismiss)
        box.setDefaultButton(dismiss)

        def decide(button):
            if self._prompt_key != key or self.state != state or button is dismiss:
                return
            if offer and night_prompt.seconds_remaining(offer["deadline"]):
                self._command("night_decision", (offer["dir"], offer["deadline"], button is accept))
            elif not offer and state == "AWAIT_COVER":
                self._command("collect_dark" if button is accept else "cancel_dark", ())
            elif not offer and state == "AWAIT_UNCOVER" and button is accept:
                self._command("continue", ())

        box.buttonClicked.connect(decide)
        box.show()

    # ---------------------------------------------------------------- engine events
    def _pump(self):
        for _ in range(400):
            try:
                e = self.engine.evt.get_nowait()
            except queue.Empty:
                break
            t = e["type"]
            with self.hub.lock:
                fwd = self._apply(e, t)
                if fwd:
                    self.hub.broadcast(e)

    def _apply(self, e, t) -> bool:
        if t == "scan":
            self.scan = dict(y=e["y"], int_us=e["int_us"], t_ns=e["t_ns"])
            now = time.time()
            if now - self._last_scan_tx < 0.2:
                return False
            self._last_scan_tx = now
            return True
        if t == "slot":
            self.last_slot = {k: v for k, v in e.items() if k != "mean"}
            self._keep_history(dict(e))
            return True
        if t == "log":
            self.logs.append(e["text"]); print(e["text"], flush=True)
            if "burst_start" in e["text"]:
                self.counters["bursts"] += 1
            return True
        if t == "int":
            self.int_us = e["int_us"]; return True
        if t == "darks":
            self.darks = e["darks"]
            inherited = e.get("inherited", False)
            self.dark_source = e.get("source") if inherited else None
            if inherited or (self.hot and self.hot.get("inherited")):
                self.hot = None
            if not inherited:
                self.counters["dark_sets"] += 1
            return True
        if t == "hot_pixels":
            self.hot = {k: v for k, v in e.items() if k != "type"}; return True
        if t == "device":
            self.device = dict(info=e["info"], wavelengths=e["wavelengths"]); self._connecting = False
            print(f"device: {e['info']}", flush=True)
            self._run_requested = True
            if self.args.resume:
                self.engine.send("resume", str(self.run_dir), self.args.resume_source)
            elif self.run is None:
                self.engine.send("start", self.plan.to_dict()); self._start_sent = True
            return True
        if t == "connect_failed":
            self._connecting = False
            msg = f"cannot open spectrometer {self.serial}: {e['text']}"
            print(msg, flush=True); self.logs.append(msg)
            if not self.args.resume and time.time() > self._connect_deadline:
                self._note("Run not started", msg, "error", force=True)
                self.hub.broadcast(dict(type="error", text=msg + " - the run was NOT started"))
                QtCore.QTimer.singleShot(1500, lambda: self._exit(EXIT_NO_DEVICE)); return False
            self._next_connect = time.time() + (10 if self.args.resume else 3)
            self.detail = msg
            self.hub.broadcast(dict(type="state", state="WAITING_DEVICE", detail=msg))
            return False
        if t == "state":
            s = e["state"]
            if s in ("DISCONNECTED", "IDLE") and self.run is None and not self._run_requested:
                s = "WAITING_DEVICE"; e = dict(e, state=s)
            prev = self.state
            self._set_state(s, e.get("detail", ""))
            if self._show_recovered_run and s in ("RECORDING", "BURST", "STANDBY") and self.run:
                self._show_recovered_run = False
                try:
                    spawn_detached(entry_args(), app_home() / "logs" / "launch_recovered_run.log")
                except OSError as exc:
                    print(f"Could not open LightKeeper after resuming the run: {exc}", flush=True)
            if s == "RECORDING" and prev not in ("RECORDING", "BURST"):
                self._note("Recording", f"{self.run_dir.name if self.run_dir else ''}\nRecording until "
                                        f"{dt.datetime.fromisoformat(self.run['t_stop']):%a %H:%M}." if self.run else "Recording started.")
            if s == "AWAIT_COVER" and self.hub.n_clients == 0:
                self._note("Ready for a covered dark", "Cover the input and confirm in the LightKeeper prompt.", "warning", force=True)
            if s == "AWAIT_UNCOVER" and self.hub.n_clients == 0:
                self._note("Uncover the input", "Uncover the input, restore the fiber and choose Continue.",
                           "warning", force=True)
            if (s == "STANDBY" and prev != "STANDBY" and self.run
                    and time.monotonic() - self._background_notified_at > 15):
                self._note("Armed", f"Recording starts {dt.datetime.fromisoformat(self.run['t_start']):%a %H:%M:%S}. "
                                    "You can close the LightKeeper window; this icon keeps the run.")
            return True
        if t == "need_post_dark":
            self._post_since = self._post_last = time.time()
            self._note("Run finished — post-run darks", "Choose 'Record post-run darks…' in this icon's menu "
                       "or in the LightKeeper window. Cover the input when prompted.", "warning", force=True)
            return True
        if t == "night_prompt":
            self.night_prompt = dict(e)
            QtCore.QTimer.singleShot(0, self._sync_prompt)
            return True
        if t == "background_notification":
            e["serial"] = self.serial
            self.background_notification = dict(e)
            self._background_notified_at = time.monotonic()
            try:
                path = app_home() / "logs" / f"background_{session_path(self.serial).stem}.json"
                prior = read_json(path) or {}
                if (prior.get("acquired_local") == e["acquired_local"] and prior.get("session") == e.get("session")
                        and prior.get("dir") == e.get("dir")):
                    return True  # The window deduplicates replay by serial and acquisition time too.
                write_json_atomic(path, e)
            except OSError as exc:
                self.logs.append(f"Could not save desktop notification: {exc}")
            self._note("Night spectrum saved", e["text"], "info", force=True)
            return True
        if t == "background_missed":
            self._note("Night spectrum missed", f"No night spectrum was saved for {Path(e['dir']).name}. "
                       "You can still add a covered dark.", "warning", force=True)
            return True
        if t == "day_closed":
            day = Path(e["dir"])
            unregister_open_run(day, registration=self._previous_registrations.pop(day, None))
            return True
        if t == "run":
            previous_dir, previous_registration = self.run_dir, self._registration
            self.run = dict(dir=e["dir"], plan=e["plan"], ladder_us=e["ladder_us"], t_start=e["t_start"], t_stop=e["t_stop"],
                            resumed=e.get("resumed", False), segment=e.get("segment", 0))
            self.run_dir = Path(e["dir"])
            self.plan = plan = RunPlan.from_dict(e["plan"])
            self._registration = register_open_run(self.run_dir, self.serial, recovery=dict(
                auto_resume_logon=plan.auto_resume_logon, boot_id=windows_boot_id(), boot_time=windows_boot_time(),
                planned_stop_local=e["t_stop"], recovery_until_local=e.get("recovery_until_local")))
            self._write_session()
            if previous_dir and previous_dir != self.run_dir:
                self._previous_registrations[previous_dir] = previous_registration
                self.recent.clear()
                self.sparse.clear()
                self.sparse_stride, self.n_hist = 1, 0
                self.last_slot = self.scan = self.darks = self.hot = None
                self.dark_source = None
                self.counters = dict(bursts=0, dark_sets=0)
            remove_legacy_logon_entries(self.run_dir)
            note = set_watchdog_task(True)
            print(note, flush=True); self.logs.append(note)
            if e.get("resumed"):
                self._note("Run resumed", f"{self.run_dir.name}: continuing as segment {e.get('segment')}.", "info")
            self._refresh_tray()
            return True
        if t in ("run_closed", "run_interrupted"):
            closed = t == "run_closed"
            if self.run_dir and closed:
                unregister_open_run(self.run_dir, registration=self._registration)
            print(sync_watchdog(), flush=True)
            if not closed or time.monotonic() - self._background_notified_at > 15:
                self._note("Run closed" if closed else "Run interrupted",
                           f"{self.run_dir.name if self.run_dir else ''}\n" + ("All data saved; spectrometer released." if closed else
                                                                               "Data saved. Resume it from the LightKeeper window."))
            QtCore.QTimer.singleShot(2500, lambda: self._exit(EXIT_DONE if closed else EXIT_INTERRUPTED))
            return True
        if t == "resume_refused":
            print("resume refused:", e.get("text"), flush=True)
            self._note("Cannot resume", e.get("text", ""), "error", force=True)
            QtCore.QTimer.singleShot(2500, lambda: self._exit(EXIT_REFUSED))
            return True
        if t == "error":
            print("ERROR", e.get("text"), flush=True); self.logs.append("ERROR " + e.get("text", ""))
            if self._start_sent and self.run is None:          # the engine refused the plan: release the device and leave
                self._note("Run not started", e.get("text", ""), "error", force=True)
                QtCore.QTimer.singleShot(2500, lambda: self._exit(EXIT_REFUSED))
                return True
            if self.state in ("RECORDING", "BURST"):
                self._note("Problem", e.get("text", "")[:200], "warning")
            return True
        return True                                   # progress, lamp_result, ... pass through

    # ---------------------------------------------------------------- exit
    def _exit(self, code):
        if self.exit_code is not None:
            return
        self.exit_code = code
        self.timer.stop(); self.slow.stop()
        self.engine.send("quit"); self.engine.join(20)
        shutdown_sdk()
        self._remove_session()
        self.hub.close()
        self.tray.hide()
        Q.QApplication.instance().exit(code)


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(prog="LightKeeper --recorder")
    ap.add_argument("--plan"); ap.add_argument("--resume"); ap.add_argument("--serial", default="")
    ap.add_argument("--device-id", type=int, default=None)
    ap.add_argument("--resume-source", default="manual",
                    choices=("manual", "watchdog", "windows_restart", "linux_restart", "supervisor_restart"))
    args = ap.parse_args(argv)
    if bool(args.plan) == bool(args.resume):
        print("give exactly one of --plan or --resume"); return EXIT_REFUSED
    home = app_home()
    log = open(home / "logs" / f"recorder_{dt.datetime.now():%Y%m%d_%H%M%S}_{os.getpid()}.log", "a", buffering=1, encoding="utf-8")
    if not _has_console(sys.stdout):               # 0.3.11: under the supervisor every message used to go to NUL
        sys.stdout = sys.stderr = _QuietLog(log)
    faulthandler.enable(log)                       # native crashes (e.g. in the vendor SDK) leave a traceback here
    print(f"LightKeeper recorder {VERSION} pid {os.getpid()} args {argv}", flush=True)
    if args.resume:
        st = read_json(Path(args.resume) / "run_state.json")
        if not st or st.get("status") == "closed":
            print("nothing to resume:", st and st.get("status")); return EXIT_REFUSED
    serial = args.serial or (read_json(Path(args.resume) / "run_state.json") or {}).get("serial", "") if args.resume else args.serial
    other = read_json(session_path(serial))
    if other and pid_alive(other.get("pid"), started=other.get("started")) and int(other["pid"]) != os.getpid():
        print(f"another recorder (pid {other['pid']}) holds {serial}; refusing"); return EXIT_REFUSED
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LightKeeper.Recorder")
    except Exception:
        pass
    app = Q.QApplication.instance() or Q.QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)
    from . import theme
    theme.apply(app)
    rec = Recorder(args)
    code = app.exec()
    code = rec.exit_code if rec.exit_code is not None else code
    print(f"recorder exit {code}", flush=True)
    return int(code)


if __name__ == "__main__":
    raise SystemExit(main())
