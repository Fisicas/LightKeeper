"""Exercise the actual Qt legend and capture plots from both synthetic devices."""
import os
import sys
import tempfile
import time
from pathlib import Path

qa = Path(tempfile.mkdtemp(prefix="lk_colors_"))
os.environ.update(
    QT_QPA_PLATFORM="offscreen", LIGHTKEEPER_HOME=str(qa / "home"),
    LIGHTKEEPER_DATA_ROOT=str(qa / "data"), LIGHTKEEPER_SIMULATOR_ONLY="1",
    LIGHTKEEPER_AUTOCONNECT="0", LIGHTKEEPER_NO_INSTALL="1", LIGHTKEEPER_WATCHDOG="0",
)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
from PySide6 import QtCore, QtTest
from lightkeeper import splash


def wait(check):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        app.processEvents()
        if check():
            return
        time.sleep(0.02)
    raise AssertionError(f"Simulator timeout in {qa}")


def choose(key, label, swatch=False):
    canvas = window.canvas
    canvas.draw()
    index = list(window.windows).index(key)
    row = window.legend.get_texts()[index].get_window_extent()
    x = window.legend.get_window_extent().x0 + 10 if swatch else (row.x0 + row.x1) / 2
    ratio = canvas.device_pixel_ratio
    pos = QtCore.QPoint(round(x / ratio), round(canvas.height() - (row.y0 + row.y1) / (2 * ratio)))
    QtTest.QTest.mouseClick(canvas, QtCore.Qt.MouseButton.RightButton, pos=pos)
    menu = window.trace_styles[key].menu
    assert menu.isVisible(), key
    assert menu.actions()[0].text() == window.lines[key].get_label()
    assert menu.grab().save(str(qa / f"legend_{key}_{label.replace(' ', '_')}.png"))
    action = next(a for a in menu.actions() if a.text() == label)
    QtTest.QTest.mouseClick(menu, QtCore.Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())
    assert not menu.isVisible()


app, window, _ = splash.start([sys.argv[0], "--dual", "--auto-confirm"], use_splash=False)
maya, usb = window.windows.values()
try:
    window.showNormal()
    window.resize(1250, 740)
    for page in (maya, usb):
        page.btn_connect.click()
    wait(lambda: all(page.state == "IDLE" for page in (maya, usb)))
    for page, ms in ((maya, 20), (usb, 100)):
        page.int_spin.setValue(ms)
        page.btn_preview.click()
    for index, page in enumerate((maya, usb)):
        window.tabs.setCurrentIndex(index)
        wait(lambda: page.latest is not None and len(page.live_color.band.get_paths()) > 500)
        assert page.live_color.by_nm.isChecked()
        page.c_spec.draw()
        assert page.c_spec.grab().save(str(qa / f"live_{index}.png"))
    maya.live_color.uniform.trigger()
    assert not maya.live_color.band.get_visible() and usb.live_color.band.get_visible()
    maya.live_color.by_nm.trigger()
    window.tabs.setCurrentIndex(2)
    wait(lambda: all(len(line.get_xdata()) for line in window.lines.values()))
    first = window.trace_styles["maya"]
    second = window.trace_styles["usb650"]
    assert not first.rainbow and not second.rainbow
    window.overlay_normalize.setChecked(False)
    window._overlay_manual()
    window.axis.set_xlim(345, 855)
    window._overlay_fit_y()
    window.axis.set_ylim(0, window.axis.get_ylim()[1] * 1.12)
    assert maya.latest_int == 20_000 and usb.latest_int == 100_000
    limits = window.axis.get_xlim(), window.axis.get_ylim()
    original = window.lines["maya"].get_ydata().copy()
    choose("maya", "Color by wavelength")
    np.testing.assert_array_equal(window.lines["maya"].get_ydata(), original)
    assert first.band.get_visible() and not second.band.get_visible()
    assert limits == (window.axis.get_xlim(), window.axis.get_ylim())
    window.canvas.draw()
    assert window.canvas.grab().save(str(qa / "combined.png"))
    choose("maya", "Show only this trace", swatch=True)
    assert not window.lines["usb650"].get_visible() and "hidden" in window.overlay_status.text()
    choose("usb650", "Show trace", swatch=True)
    choose("usb650", "Color by wavelength")
    assert all(s.band.get_visible() for s in window.trace_styles.values())
    assert first.band.get_linewidths()[0] > second.band.get_linewidths()[0]
    window.canvas.draw()
    assert all(len(s.band.get_paths()) > 500 for s in window.trace_styles.values())
    window._reset_colors()
    assert all(not s.band.get_visible() for s in window.trace_styles.values())
    print(f"PASS paired simulator, live colors, right-click, isolate and restore, snapshots in {qa}", flush=True)
finally:
    window.close()
