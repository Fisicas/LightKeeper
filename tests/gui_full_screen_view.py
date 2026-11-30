"""Exercise the full-screen viewing layout with an isolated settings profile and no hardware."""
from contextlib import chdir
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6 import QtCore, QtGui, QtTest, QtWidgets as Q  # noqa: E402
from lightkeeper import ui  # noqa: E402


def press(app, window, key):
    QtTest.QTest.keyClick(window, key)
    app.processEvents()


def main_axes_fraction(window):
    main, recent = window.c_spec.ax
    return main.get_position().height / (main.get_position().height + recent.get_position().height)


def select_tab(app, window, index):
    bar = window.tabs.tabBar()
    QtTest.QTest.mouseClick(bar, QtCore.Qt.MouseButton.LeftButton, pos=bar.tabRect(index).center())
    app.processEvents()
    name = window.tabs.tabText(index)
    assert window.tabs.currentIndex() == index and window.tabs.currentWidget().isVisible(), name
    assert window.isFullScreen(), name
    assert window.range_bar.isVisible() == (name in ("Waterfall", "Time series")), name


def check_layout(app, window):
    window.resize(1260, 750)
    window.show()
    window.activateWindow()
    app.processEvents()
    assert window.setup.isVisible()
    assert all(metric.isVisible() for metric in window.m.values())
    normal_fraction = window.tabs.width() / window.centralWidget().width()
    normal_axes_fraction = main_axes_fraction(window)
    window.run_lbl.setText("Forest day 02")
    window.m["int"].setText("30")
    window.m["sat"].setText("2")
    window.next_lbl.setText("Next burst at 12:15")
    window.c_spec.ax[0].set_xlim(420, 750)
    window.c_spec.ax[0].set_ylim(100, 1200)

    assert window.btn_fullscreen.text() == "Full screen"
    window.btn_fullscreen.click()
    app.processEvents()
    assert window.isFullScreen() and window.setup.isHidden()
    assert window.btn_setup.text() == "Show setup"
    assert window.btn_fullscreen.text() == "Exit full screen"
    assert window.settings.value("setup_visible", True, type=bool)
    assert window.tabs.width() / window.centralWidget().width() > normal_fraction
    assert main_axes_fraction(window) > normal_axes_fraction
    assert window.c_spec.ax[0].get_xlim() == (420, 750)
    assert window.c_spec.ax[0].get_ylim() == (100, 1200)
    for label in (window.run_lbl, window.state_lbl, window.clock, window.next_lbl):
        assert label.isVisible()
    assert window.m["int"].text() == "30" and window.m["sat"].text() == "2"
    assert {key for key, metric in window.m.items() if metric.isVisible()} == {"int", "sat"}
    assert window.link_lbl.isHidden()

    for index in range(window.tabs.count()):
        select_tab(app, window, index)
    last_tab = window.tabs.currentIndex()
    window.btn_fullscreen.click()
    app.processEvents()
    assert not window.isFullScreen() and not window.isMaximized()
    assert window.tabs.currentIndex() == last_tab
    assert window.setup.isVisible() and window.btn_setup.text() == "Hide setup"
    assert all(metric.isVisible() for metric in window.m.values())
    window.tabs.setCurrentIndex(0)
    app.processEvents()
    assert abs(main_axes_fraction(window) - normal_axes_fraction) < .005


def check_restore(app, window):
    window.btn_setup.click()
    assert not window.settings.value("setup_visible", True, type=bool)
    window.showMaximized()
    app.processEvents()
    press(app, window, QtCore.Qt.Key.Key_F11)
    assert window.isFullScreen() and window.setup.isHidden()
    window.btn_setup.click()
    app.processEvents()
    assert window.setup.isVisible() and window.btn_setup.text() == "Hide setup"
    assert not window.settings.value("setup_visible", True, type=bool)

    press(app, window, QtCore.Qt.Key.Key_Escape)
    assert not window.isFullScreen() and window.isMaximized()
    assert window.setup.isHidden() and window.btn_setup.text() == "Show setup"
    press(app, window, QtCore.Qt.Key.Key_F11)
    assert window.isFullScreen()
    press(app, window, QtCore.Qt.Key.Key_F11)
    assert not window.isFullScreen() and window.isMaximized()


def check_small_screen(app, window):
    narrow = next(screen for screen in app.screens() if screen.name() == "compact")
    window.showNormal()
    window.windowHandle().setScreen(narrow)
    window.move(narrow.geometry().topLeft() + QtCore.QPoint(16, 16))
    window.run_lbl.setText("2026-11-29 " + "Forest Maya2000Pro 600 µm day 02 " * 20)
    app.processEvents()
    window.btn_fullscreen.click()
    app.processEvents()
    for index in range(window.tabs.count()):
        select_tab(app, window, index)
        assert window.width() == narrow.geometry().width(), window.size()
        assert window.btn_fullscreen.mapTo(window, window.btn_fullscreen.rect().bottomRight()).x() < window.width()
    window.btn_fullscreen.click()
    app.processEvents()
    assert not window.isFullScreen()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as profile:
        options = dict(LIGHTKEEPER_HOME=profile, LIGHTKEEPER_AUTOCONNECT="0", LIGHTKEEPER_NO_INSTALL="1",
                       LIGHTKEEPER_SIMULATOR_ONLY="1", LIGHTKEEPER_DATA_ROOT=str(Path(profile) / "runs"))
        with (patch.dict(os.environ, options), patch.object(ui, "list_devices", return_value=([], None)),
              patch.object(ui, "open_runs", return_value=[]), patch.object(ui, "live_sessions", return_value=[])):
            # The default 800×800 virtual screen is narrower than the existing multi-tab layout.
            # Use a relative option path because Qt splits offscreen options at colons.
            screen = Path(profile) / "screen.json"
            screen.write_text(json.dumps({"screens": [
                {"name": "view", "width": 2560, "height": 1440},
                {"name": "compact", "x": 2560, "width": 1366, "height": 768},
            ]}), encoding="utf-8")
            with chdir(profile):
                app = Q.QApplication(["lightkeeper-test", "-platform", "offscreen:configfile=screen.json"])
            if sys.platform == "win32":
                for name in ("segoeui.ttf", "seguisb.ttf"):
                    QtGui.QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts" / name))
            ui.theme.apply(app)
            window = ui.Window()
            try:
                check_layout(app, window)
                check_restore(app, window)
                check_small_screen(app, window)
            finally:
                window.close()
                app.processEvents()
            print("PASS full-screen layout at 2560 and 1366px, plot limits, tabs, shortcuts, and restored settings")
