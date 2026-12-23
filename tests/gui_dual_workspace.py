"""Offscreen paired preview, real background recorders, and moved-archive replay."""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

qa = Path(tempfile.mkdtemp(prefix="lightkeeper_pair_gui_"))
os.environ.update(
    QT_QPA_PLATFORM="offscreen",
    LIGHTKEEPER_HOME=str(qa / "home"),
    LIGHTKEEPER_DATA_ROOT=str(qa / "portable_drive"),
    LIGHTKEEPER_SIMULATOR_ONLY="1",
    LIGHTKEEPER_AUTOCONNECT="0",
    LIGHTKEEPER_NO_INSTALL="1",
    LIGHTKEEPER_WATCHDOG="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import h5py
import numpy as np
from PySide6 import QtCore

from lightkeeper import splash
from lightkeeper.dual import DualRun
from lightkeeper.dualui import DualWindow, normalized_trace
from lightkeeper.procs import live_sessions, read_json


def wait(check, seconds=45):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        if check():
            return
        time.sleep(0.02)
    raise AssertionError(f"Timed out. See {qa / 'home' / 'logs'} for diagnostics.")


axis, counts = normalized_trace([720, 701, 690, 613], [4, 90, -2, np.nan], [True, False, True, True])
np.testing.assert_allclose(axis, [720, 701, 690, 613])
np.testing.assert_allclose(counts, [1, np.nan, -0.5, np.nan], equal_nan=True)
assert not len(normalized_trace([700], [-1], [True])[0])

app, window, _ = splash.start([sys.argv[0], "--dual", "--auto-confirm"], use_splash=False)
assert isinstance(window, DualWindow)
maya, usb = window.windows.values()
try:
    from lightkeeper.devices import device_label
    choices = [(f"maya:{s}", device_label("Maya2000 Pro", s, "seabreeze")) for s in ("M1", "M2", "M3")]
    window.refresh_devices(choices)
    assert len(window.extra_previews) == 2
    assert maya.dev_combo.count() == 1
    extras = list(window.extra_previews.values())
    for index, page in enumerate([maya, *extras]):
        page.info = dict(model="Maya2000 Pro", serial=f"M{index+1}")
        page.wl_dev = page.axis = np.linspace(400, 700, 32)
        page.latest = np.arange(32)
        page.latest_int = 20000
        page.latest_t = time.time_ns()
        page._set_state("PREVIEW")
        page._start_repeat_save(qa / "extra", 5, 30)
    wait(lambda: all(page.repeat_bar.value() == 1 for page in [maya, *extras]))
    assert all(page.repeat_bar.isVisible() and page.repeat_bar.value() == 1 for page in [maya, *extras])
    for page in [maya, *extras]:
        page._stop_repeat_save("Stopped")
        page._set_state("DISCONNECTED")
    window.refresh_devices()
    assert not window.extra_previews
    for page, name in ((maya, "fiber-south"), (usb, "fiber-sky")):
        page.fiber_edit.setText(name)
        page.cb_pre.setChecked(False)
        page.cb_post.setChecked(False)
        page.burst_every.setValue(0)
        page.btn_connect.click()
    wait(lambda: all(page.state == "IDLE" for page in window.windows.values()))
    maya.int_spin.setValue(19)
    usb.int_spin.setValue(61)
    maya.btn_preview.click()
    usb.btn_preview.click()
    window.tabs.setCurrentIndex(2)
    wait(lambda: all(len(line.get_xdata()) > 0 for line in window.lines.values()))
    assert window.colors == {"maya": "#52d273", "usb650": "#ffce45"}
    assert len(window.lines["maya"].get_xdata()) != len(window.lines["usb650"].get_xdata())
    assert all(np.nanmax(line.get_ydata()) == 1 for line in window.lines.values())
    assert maya.latest_int != usb.latest_int
    for page in (maya, usb):
        assert page._plan().int_ms == 50 and page._plan().backoff_step_ms == 10
        page.cb_spec_cur.setChecked(True)
        page.spec_cursor._place(550)
    window.overlay_cursor_toggle.setChecked(True)
    window.overlay_cursor._place(620)
    maya.spec_cursor.menu.actions()[1].trigger()
    assert maya.spec_cursor.x is None and maya.spec_cursor.on
    assert usb.spec_cursor.x is not None and window.overlay_cursor.x is not None
    window.overlay_cursor.menu.actions()[0].trigger()
    assert window.overlay_cursor.x is None and usb.spec_cursor.x is not None
    assert maya._plan().reuse_background and usb._plan().reuse_background
    usb.cb_reuse.setChecked(False)
    assert maya._plan().pre_darks and usb._plan().pre_darks
    maya.cb_reuse.setChecked(True)
    for page in (maya, usb):
        page._start_repeat_save(qa / "counts_test", 4, 30)
        wait(lambda: page.repeat_bar.isVisible() and page.repeat_bar.value() == 1)
        assert "25%" in page.repeat_bar.format() and "finish" in page.repeat_detail.text()
    maya._stop_repeat_save("Stopped")
    assert not maya.repeat_bar.isVisible() and usb.repeat_bar.isVisible()
    usb._stop_repeat_save("Stopped")
    window._set_color("usb650", "#eab123")
    assert window.lines["usb650"].get_color() == "#eab123"
    window._reset_colors()
    window.grab().save(str(qa / "normalized_overlay.png"))
    window.tabs.setCurrentIndex(1)
    usb.label_edit.setText("Paired simulator QA")
    usb.start_mode.setCurrentIndex(0)
    usb.stop_mode.setCurrentIndex(0)
    usb.stop_edit.setDateTime(QtCore.QDateTime.currentDateTime().addSecs(600))
    usb.slot_spin.setValue(0.5)
    for page in window.windows.values():
        page.run_int.setValue(40 if page is maya else 110)
        page.backoff_step.setValue(0)
    assert maya.label_edit.text() == usb.label_edit.text()
    assert maya.slot_spin.value() == usb.slot_spin.value()
    assert maya.fiber_edit.text() != usb.fiber_edit.text()
    window.start_button.click()
    wait(lambda: all(page.state == "RECORDING" and page._slot_count >= 3 for page in window.windows.values()))
    # These are separate recorder processes, both exporting while their run continues.
    start_slots = [page._slot_count for page in (maya, usb)]
    for page, count in ((maya, 10), (usb, 20)):
        assert page.btn_repeat_spec.isEnabled()
        page._start_repeat_save(qa / "during_run", count, 0.3)
    wait(lambda: all(page._repeat_save is None for page in (maya, usb)))
    records = [read_json(f) for f in (qa / "during_run").glob("*.json")]
    assert len(records) == 30
    for index, page in enumerate((maya, usb)):
        saved = [r for r in records if r["device"]["serial"] == page.info["serial"]]
        assert len(saved) == len({r["scan_time_local"] for r in saved}) == (10 if page is maya else 20)
        assert np.all(np.diff(sorted(r["scan_time_ns"] for r in saved)) >= 300_000_000)
        assert all(r["recording_dir"] == page.run_dir and r["scans_averaged"] == 1 for r in saved)
        assert page._slot_count > start_slots[index] and page.state == "RECORDING"
    pair = window.pair
    assert {stream.plan.fiber_id for stream in pair.streams.values()} == {"fiber-south", "fiber-sky"}
    assert len({stream.plan.resolved_start_local for stream in pair.streams.values()}) == 1
    pids = {session["pid"] for session in live_sessions()}
    assert len(pids) == 2
    assert window.close()
    _, window, _ = splash.start([sys.argv[0], "--auto-confirm"], use_splash=False)
    assert isinstance(window, DualWindow) and window.pair.run_id == pair.run_id
    wait(lambda: all(page.link and page.state == "RECORDING" for page in window.windows.values()))
    assert {session["pid"] for session in live_sessions()} == pids
    window.stop_button.click()
    wait(lambda: not live_sessions())
    wait(lambda: not window._has_recorder())
    widths = set()
    intervals = []
    for key in pair.streams:
        run, journal = pair.stream_status(key)
        assert journal["status"] == "closed"
        assert read_json(run / "run_metadata.json")["plan"]["fiber_id"] == pair.streams[key].plan.fiber_id
        with h5py.File(next(run.glob("spectra_*.h5")), "r") as spectra:
            widths.add(len(spectra["wavelength_nm_device"]))
            stamps = spectra["blocks/t_wall_ns"][:]
            intervals.append((min(stamps), max(stamps)))
    assert len(widths) == 2
    assert max(first for first, _ in intervals) < min(last for _, last in intervals)
    copied = qa / "other_mount" / pair.root.name
    shutil.copytree(pair.root, copied)
    window._open_archive(DualRun.load(copied))
    wait(lambda: all(page.viewing is not None for page in window.windows.values()))
    wait(lambda: all(len(line.get_xdata()) for line in window.lines.values()))
    assert window.timeline.isVisible() and window.day.currentData() == 1
    window.tabs.setCurrentIndex(0)
    assert window.pages.currentWidget().viewing["model"] == "Simulator"
    window.grab().save(str(qa / "maya_recorded.png"))
    window.tabs.setCurrentIndex(1)
    assert window.pages.currentWidget().viewing["model"] == "USB650 simulator"
    print(f"PASS paired preview, parallel recording, detach/reattach, stop, and read-only replay from {qa}", flush=True)
finally:
    for page in window.windows.values():
        if page.link is not None:
            page._cmd("stop")
    window.close()
