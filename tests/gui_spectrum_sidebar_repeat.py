"""Offscreen checks for sidebar scrolling, detector display and fresh-scan saves."""
import json
import os
from pathlib import Path
from unittest.mock import Mock, patch
import threading
import sys
import tempfile
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["LIGHTKEEPER_AUTOCONNECT"] = "0"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
from PySide6 import QtCore, QtGui, QtWidgets as Q  # noqa: E402
from lightkeeper import ui  # noqa: E402


def settle(window):
    end = time.monotonic() + 5
    while window._repeat_save and window._repeat_save["pending"]:
        assert time.monotonic() < end
        time.sleep(0.01)
        window._save_next_spectrum()


def check_window(folder):
    os.environ["LIGHTKEEPER_HOME"] = str(folder / "settings")
    window = ui.Window(auto_confirm=True)
    try:
        window.resize(1500, 720)
        window.show()
        app.processEvents()
        scroll = window.setup_scroll
        bar = scroll.verticalScrollBar()
        assert bar.maximum() > 100
        assert scroll.horizontalScrollBar().maximum() == 0
        original_width = scroll.viewport().width()
        original_range = bar.maximum()
        point = QtCore.QPointF(10, 10)
        positions = []
        for _ in range(4):
            wheel = QtGui.QWheelEvent(point, point, QtCore.QPoint(), QtCore.QPoint(0, -120),
                                      QtCore.Qt.MouseButton.NoButton, QtCore.Qt.KeyboardModifier.NoModifier,
                                      QtCore.Qt.ScrollPhase.NoScrollPhase, False)
            app.sendEvent(scroll.viewport(), wheel)
            app.processEvents()
            positions.append(bar.value())
        assert all(a < b for a, b in zip([0] + positions, positions)), positions
        assert max(np.diff([0] + positions)) < 100, positions
        bar.setSliderDown(True)
        for position in range(17, 180, 17):
            bar.setSliderPosition(position)
            app.processEvents()
            assert bar.value() == position
            assert scroll.widget().y() == -position
            assert scroll.viewport().width() == original_width and bar.maximum() == original_range
            assert window._scrolling_setup()
        bar.setSliderDown(False)

        window.info = {"model": "MayaPro2000", "serial": "SIM", "pixels": 2068}
        window.axis = window.wl_dev = np.linspace(200, 1123, 2068)
        window.valid = np.ones(2068, bool)
        window.latest = np.full(2068, 300.0)
        window.latest[0] = 30_000
        window.latest[-1] = -20_000
        window.latest_int = 50_000
        window.latest_t = time.time_ns()
        window._set_state("PREVIEW")
        window._draw_live(force=True)
        original_x = window.axis[[10, 2057]]
        live = window.c_spec.ax[0]
        np.testing.assert_allclose(live.get_xlim(), original_x)
        assert live.get_ylim()[1] < 400
        live.set_xlim(400, 650)
        window.btn_fitxy.click()
        np.testing.assert_allclose(live.get_xlim(), original_x)
        window.cb_edges.setChecked(True)
        np.testing.assert_allclose(live.get_xlim(), window.axis[[0, -1]])
        assert live.get_ylim()[1] > 30_000
        window.cb_edges.setChecked(False)

        window.darks = {50000: np.full(2068, 12.5)}
        window.cb_dark.setChecked(False)
        window._start_repeat_save(folder, 3, 1)
        settle(window)
        assert window.repeat_bar.value() == 1 and "33%" in window.repeat_bar.format()
        window._save_next_spectrum()  # Same scan, must wait.
        assert len(list(folder.glob("*.dpt"))) == 1
        window.latest_t += 900_000_000
        window._save_next_spectrum()
        assert window._repeat_save["pending"] is None
        for step in (100_000_000, 1_000_000_000):
            window.latest_t += step
            window._save_next_spectrum()
            settle(window)
        assert window._repeat_save is None
        records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))]
        assert window.repeat_panel.isHidden()
        for record in records:
            raw, corrected = [np.loadtxt(folder / record["count_files"][k], delimiter=",")[:, 1]
                              for k in ("raw", "corrected")]
            np.testing.assert_equal(raw, window.latest)
            np.testing.assert_equal(corrected, raw - 12.5)
        assert len(records) == 3 and len({m["scan_time_local"] for m in records}) == 3
        assert [m["series"]["index"] for m in records] == [1, 2, 3]
        assert all(len(m["raw_counts"]) == 2068 and m["raw_counts"][0] == 30_000 for m in records)
        check_recording(window, folder)
    finally:
        window.close()


def check_recording(window, folder):
    """Drive recorder events through the UI without connecting to a physical instrument."""
    window.timer.stop()
    window._queue_dark_prompt = lambda: None
    window.link = Mock()
    window.run_dir = str(folder / "active")
    window.run_plan = dict(window._plan().to_dict(), label="Active", notes="Original")
    window.label_edit.setText("Next setup")
    window._set_state("RECORDING")
    assert window.btn_repeat_spec.isEnabled()
    dest = folder / "exports"

    def scan(counts, us=50000):
        window._handle(dict(type="scan", y=np.full(2068, counts, dtype=float), int_us=us,
                            t_ns=window.latest_t + 300_000_000))

    # A slow saved-volume lookup must not block the dialog or overwrite typed input.
    entered, release = threading.Event(), threading.Event()
    main_id = threading.get_ident()
    observed = []

    def lookup(*_):
        assert threading.get_ident() != main_id
        entered.set()
        release.wait(5)
        return folder / "previous"

    deadline = time.monotonic() + 5

    def choose():
        dialog = app.activeModalWidget()
        if dialog is None:
            return
        if time.monotonic() >= deadline:
            dialog.reject()
            return
        if not entered.is_set():
            QtCore.QTimer.singleShot(25, choose)
            return
        observed.append(not release.is_set())
        dialog.findChild(Q.QLineEdit).setText(str(folder / "typed"))
        release.set()
        QtCore.QTimer.singleShot(150, dialog.accept)

    scan(100)
    with patch.object(ui.repeat, "saved_folder", side_effect=lookup):
        QtCore.QTimer.singleShot(25, choose)
        window._toggle_repeat_save()
    assert observed == [True] and window._repeat_save["folder"] == folder / "typed"
    window._stop_repeat_save("Stopped")
    settle(window)

    window._start_repeat_save(dest, 3, 0.2)
    settle(window)
    for n, phases in enumerate((("BURST",), ("AWAIT_COVER", "DARK", "AWAIT_UNCOVER")), 1):
        for phase in phases:
            window._set_state(phase)
            scan(999)
            window._save_next_spectrum()
            assert window.repeat_detail.text().startswith("Paused")
            assert window.btn_repeat_spec.isEnabled()
            assert window._repeat_save["saved"] == n and not window._repeat_save["pending"]
        window._set_state("RECORDING")
        window._save_next_spectrum()
        assert window._repeat_save["pending"] is None  # stale burst/dark scan
        scan(100 + n, 50000 if n == 1 else 40000)
        window._save_next_spectrum()
        settle(window)
    assert window._repeat_save is None
    rows = [json.loads(p.read_text(encoding="utf8")) for p in sorted(dest.glob("*.json"))]
    assert [row["raw_counts"][0] for row in rows] == [100, 101, 102]
    assert [row["background_matched"] for row in rows] == [True, True, False]
    assert all(row["label"] == "Active" and row["notes"] == "Original" for row in rows)
    assert rows[-1]["integration_ms"] == 40
    # A bad destination stops the export but leaves the recorder running.
    bad = folder / "file"
    bad.touch()
    window._start_repeat_save(bad, 4, 1)
    settle(window)
    assert window._repeat_save is None and "failed" in window.statusBar().currentMessage()
    assert window.state == "RECORDING"

    assert not window.repeat_panel.isHidden() and not window.repeat_dismiss.isHidden()
    window.repeat_dismiss.click()
    assert window.repeat_panel.isHidden()

    # A blocked write cannot enqueue more files or count a second scan when stopped.
    gate = threading.Event()
    with patch.object(window, "_write_files", side_effect=lambda *_: gate.wait(5)) as writer:
        window._start_repeat_save(dest, 10, 0.2)
        scan(110)
        window._save_next_spectrum()
        window._set_state("POST_RUN")
        gate.set()
        settle(window)
        assert writer.call_count == 1 and window._repeat_save is None
    window.link.send.assert_not_called()
    window.link = None


if __name__ == "__main__":
    app = Q.QApplication(sys.argv)
    ui.theme.apply(app)
    with tempfile.TemporaryDirectory(prefix="lk_view_") as temp:
        check_window(Path(temp))
    print("PASS: continuous sidebar positions, Fit X/Y, terminal-channel toggle, and fresh full-spectrum repeat saves")
