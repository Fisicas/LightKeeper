"""Background-only storage checks and final accounting for optional spectrum exports."""
from __future__ import annotations

import datetime as dt
import json
import math
import shutil
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .locations import remember_path, resolve_path
from .procs import app_home
from .schedule import RunPlan, burst_times, burst_us, dark_ladder_us, dark_scan_count, following_day, ladder_us

# Leave room for buffered recorder writes, filesystem allocation and other applications.
HEADROOM = 256 * 1024**2


def saved_folder(encoded, legacy):
    """Resolve the previous destination without probing any drives on the GUI thread."""
    if encoded:
        try:
            record = json.loads(encoded)
        except ValueError:
            return None
        return resolve_path(record) if isinstance(record, dict) else None
    return Path(legacy) if legacy and Path(legacy).is_dir() else None


def export_bytes(pixels):
    # Three text spectra, JSON arrays, metadata and filesystem allocation.
    return 65536 + 256 * pixels


@dataclass(frozen=True)
class Recording:
    folder: Path
    plan_json: str
    start: dt.datetime
    stop: dt.datetime
    pixels: int
    minimum_us: int
    maximum_us: int


@lru_cache(maxsize=32)
def remaining_bytes(run, minute):
    """Conservative uncompressed estimate. Round remaining time up to a minute."""
    plan = RunPlan.from_dict(json.loads(run.plan_json))
    start, stop = run.start, run.stop
    limits = run.minimum_us, run.maximum_us
    shortest = min(ladder_us(plan, *limits))
    burst = min(shortest, burst_us(plan, *limits))
    darks = sum(dark_scan_count(u, plan.dark_s_per_int) for u in dark_ladder_us(plan, *limits))
    total = 0
    while plan is not None:
        seconds = max(0, stop.timestamp() - max(start.timestamp(), minute * 60))
        slots = math.ceil(seconds / plan.slot_s)
        if plan.save_all_frames:
            frames = math.ceil(seconds * 1e6 / shortest)
        else:
            # Keep the schedule anchored to the original start, including a burst in progress.
            duration = math.ceil(plan.burst_s / plan.slot_s) * plan.slot_s
            count = sum(t.timestamp() + duration >= minute * 60 for t in burst_times(plan, start, stop))
            frames = count * math.ceil(duration * 1e6 / burst)
        arrays = slots * (3 if plan.store_sd else 2) + 2 * frames
        arrays += darks * (int(plan.pre_darks) + int(plan.post_darks))
        total += arrays * run.pixels * 4 + (slots + frames) * 256
        plan = following_day(plan, start, stop)
        if plan is not None:
            start, stop = plan.start_dt(), plan.stop_dt()
    return total


def volume(path):
    # stat follows junctions and mount points. Missing child folders inherit the parent volume.
    path = Path(path).absolute()
    while True:
        try:
            return path.stat().st_dev
        except FileNotFoundError:
            if path.parent == path:
                raise
            path = path.parent


def check_space(folder, recordings, exports):
    folder.mkdir(parents=True, exist_ok=True)
    drive = volume(folder)
    minute = int(time.time() // 60)
    reserved = sum(remaining_bytes(run, minute) for run in recordings if volume(run.folder) == drive)
    # A peer's first write may not have reported its volume yet. Count it until known.
    pending = sum(size for device, size in exports if device is None or device == drive)
    needed = reserved + pending + HEADROOM
    free = shutil.disk_usage(folder).free
    if free < needed:
        raise OSError(f"Low disk space. {free / 1e9:.3f} GB free, {needed / 1e9:.3f} GB needed "
                      "for recording, exports and safety margin.")
    return drive


class SeriesWriter:
    """Accessed only by one instrument's single-worker executor, even on window close."""

    def __init__(self, folder, serial, series_id, count):
        self.folder = folder
        self.summary = dict(serial=serial, series=series_id, folder=str(folder), requested=count, saved=0)
        self.drive = None

    def save(self, write, path, snapshot, fields, recordings, exports):
        try:
            drive = check_space(self.folder, recordings, exports)
            if self.drive is not None and drive != self.drive:
                raise OSError("Export volume changed during repeat save.")
            self.drive = drive
            location = remember_path(self.folder) if not self.summary["saved"] else None
            write(path, snapshot, fields)
            self.summary["saved"] += 1
            return location, drive
        except Exception as exc:
            self.summary["error"] = str(exc)
            raise

    def finish(self, reason):
        # Queued behind the final write. Never call back into a potentially closed Qt window.
        try:
            with (app_home() / "logs" / "repeat_save.jsonl").open("a", encoding="utf-8") as log:
                row = dict(self.summary, ended=dt.datetime.now().astimezone().isoformat(), reason=reason)
                log.write(json.dumps(row) + "\n")
        except OSError:
            pass  # A missing log volume must not affect recording.
