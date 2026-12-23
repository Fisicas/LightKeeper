"""Offscreen check of fresh individual exports across a real simulator recorder burst."""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
qa = Path(tempfile.mkdtemp(prefix="lk_recording_repeat_"))
os.environ.update(QT_QPA_PLATFORM="offscreen", LIGHTKEEPER_HOME=str(qa / "settings"),
                  LIGHTKEEPER_DATA_ROOT=str(qa / "runs"), LIGHTKEEPER_SIMULATOR_ONLY="1",
                  LIGHTKEEPER_NO_INSTALL="1", LIGHTKEEPER_AUTOCONNECT="0", LIGHTKEEPER_WATCHDOG="0")

import h5py
import numpy as np
from PySide6 import QtWidgets as Q
from lightkeeper import ui, procs
from lightkeeper.schedule import RunPlan
from lightkeeper.storage import now_local


def wait(condition, timeout=35):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return
        time.sleep(.01)
    raise AssertionError(f"Timeout in {window.state}, see {qa}")


app = Q.QApplication(sys.argv)
ui.theme.apply(app)
window = ui.Window(auto_confirm=True)
window.resize(1366, 768)
window.show()
app.processEvents()
now = now_local()
burst = now + dt.timedelta(seconds=22)
plan = RunPlan(label="QA", out_dir=str(qa / "runs"), start_now=True,
               stop_local=(now + dt.timedelta(seconds=65)).isoformat(), pre_darks=False,
               post_darks=False, int_ms=50, backoff_step_ms=0, slot_s=.5, flush_s=1,
               burst_max_int_ms=10, burst_min_counts=-100, burst_s=3, burst_every_min=60,
               burst_offset_min=burst.minute + burst.second / 60, auto_resume_logon=False)
procs.write_json_atomic(qa / "plan.json", plan.to_dict())
proc = subprocess.Popen([sys.executable, "-X", "utf8", str(root / "LightKeeper.py"),
                         "--recorder", "--plan", str(qa / "plan.json"), "--serial", "SIM0001"],
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
try:
    wait(lambda: window._try_attach("SIM0001"))
    wait(lambda: window.state == "RECORDING" and window._slot_count >= 10)
    start = window._slot_count
    window._start_repeat_save(qa / "exports", 100, .2)
    wait(lambda: window.state == "BURST")
    assert window._repeat_save["paused"] and "burst" in window.repeat_detail.text()
    wait(lambda: window.state == "RECORDING")
    at_resume = window._slot_count
    wait(lambda: window._slot_count >= at_resume + 10)
    window._stop_repeat_save("Test finished")
    wait(lambda: window._repeat_save is None)
    window._cmd("stop")
    wait(lambda: proc.poll() is not None)
    assert proc.returncode == 0
    folder, = (qa / "runs").glob("*QA*")
    assert procs.read_json(folder / "run_state.json")["status"] == "closed"
    slots, frames, burst_ns = [], [], []
    for path in sorted(folder.glob("spectra_*.h5")):
        with h5py.File(path) as h:
            if "blocks" in h:
                slots.extend(h["blocks/t_wall_ns"][:])
                frames.extend(h["blocks/n_scans"][:])
            if "burst" in h:
                burst_ns.extend(h["burst/t_wall_ns"][:])
    assert len(burst_ns) > 0
    records = [json.loads(f.read_text(encoding="utf8")) for f in (qa / "exports").glob("*.json")]
    stamps = [dt.datetime.fromisoformat(r["scan_time_local"]).timestamp() * 1e9 for r in records]
    assert len(set(stamps)) == len(records) > 1
    assert all(r["integration_ms"] == 50 and r["scans_averaged"] == 1 for r in records)
    assert min(stamps) < min(burst_ns) < max(burst_ns) < max(stamps)
    assert not any(min(burst_ns) <= t <= max(burst_ns) for t in stamps)
    for label, offset in (("before", start - 9), ("during", at_resume + 1)):
        t = slots[offset:offset + 8]
        counts = frames[offset:offset + 8]
        assert len(t) == 8
        spacing = np.diff(t) / 1e9
        print(label, "median interval (s)", np.median(spacing), "scans per slot", counts)
        assert np.all((spacing > .35) & (spacing < .65)) and min(counts) >= 7
    print("PASS", len(records), "exports,", len(burst_ns), "burst frames,", qa)
finally:
    if proc.poll() is None and window.link:
        window._cmd("stop")
    window.close()
    proc.wait(timeout=80)
