"""Read-only companion to the existing paired recorder. No acquisition engine or device discovery."""
from types import SimpleNamespace
import queue
import sys
import time
import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets as Q
from . import theme, ui
from .dualui import DualWindow, INSTRUMENTS, icon
from .link import RecorderLink
from .procs import app_home, live_sessions


class Monitor(DualWindow):
    def __init__(self, sessions):
        # Only construct the plot. Do not initialize the control window or its watchdog.
        Q.QMainWindow.__init__(self)
        self.setWindowTitle("LightKeeper · Full overlay · Read only")
        self.setWindowIcon(icon())
        self.settings = QtCore.QSettings(str(app_home() / "overlay_view.ini"), QtCore.QSettings.Format.IniFormat)
        self._plot_settings = self.settings
        self.archive = self._overlay_signature = self._overlay_scale = self._overlay_hover = None
        self._overlay_xlimits = self._overlay_cursor_axis = None
        self._overlay_full_hold = False
        self._overlay_ceilings = []
        self._full_from_maximized = False
        self.windows, self.links = {}, {}
        self.tabs = Q.QTabBar()
        self.tabs.setExpanding(False)
        for key, item in INSTRUMENTS.items():
            self.tabs.addTab(item.label)
            self.windows[key] = SimpleNamespace(state="Waiting", latest=None, latest_int=None, latest_t=None,
                cb_cal=QtGui.QAction(self), cb_mask=QtGui.QAction(self), wl_dev=None, axis=None, hot=None,
                valid=None, darks={}, dark_source="", info={}, _log=lambda _: None)
            self.windows[key].cb_cal.setEnabled(False)
        self.tabs.addTab("Combined spectrum")
        self.tabs.setCurrentIndex(2)
        shell = Q.QWidget()
        self.setCentralWidget(shell)
        layout = Q.QVBoxLayout(shell)
        layout.setContentsMargins(4,0,4,0)
        layout.setSpacing(0)
        bar = Q.QHBoxLayout()
        bar.addWidget(self.tabs)
        self.health = Q.QLabel()
        self.health.setObjectName("secondary")
        bar.addWidget(self.health,1)
        bar.addWidget(Q.QLabel("Read only   ·   F11"))
        layout.addLayout(bar)
        self.pages = Q.QStackedWidget()
        layout.addWidget(self.pages,1)
        self._build_overlay()
        if not self.settings.contains("overlay/maya_color"):
            self._instrument_colors()
        self.tabs.currentChanged.connect(self._select_page)
        QtGui.QShortcut(QtGui.QKeySequence("F11"), self, activated=self.toggle_full)
        self._exit_full = QtGui.QShortcut(QtGui.QKeySequence("Escape"), self, activated=self.toggle_full)
        self._exit_full.setEnabled(False)
        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self.refresh)
        try:
            for key in INSTRUMENTS:
                self.links[key] = RecorderLink(sessions[key])
            self.refresh()
            self._timer.start(400)
        except Exception:
            for link in self.links.values():
                link.close()
            raise

    def _select_page(self, index):
        keys = list(INSTRUMENTS)
        self._show_traces(set(keys) if index == len(keys) else {keys[index]})
        if not self.overlay_auto.isChecked():
            self._overlay_fit_y()

    def _show_traces(self, visible):
        with QtCore.QSignalBlocker(self.tabs):
            self.tabs.setCurrentIndex(2 if len(visible)==2 else list(INSTRUMENTS).index(next(iter(visible))))
        super()._show_traces(visible)

    def _receive(self, page, event):
        kind = event["type"]
        if kind == "snapshot":
            page.state = event["state"]
            for name in ("device", "scan"):
                if event.get(name):
                    self._receive(page, dict(event[name], type=name))
            page.darks = {int(k):np.asarray(v) for k,v in (event.get("darks") or {}).items()}
            page.dark_source = event.get("dark_source") or ""
            page.hot = event.get("hot")
        elif kind == "device":
            page.info = event["info"]
            page.axis = page.wl_dev = np.asarray(event["wavelengths"])
            page.latest = page.hot = None
            page.darks = {}
        elif kind == "darks":
            page.darks = {int(k):np.asarray(v) for k,v in event["darks"].items()}
            page.dark_source = event.get("source") or ""
        elif kind == "hot_pixels":
            page.hot = event
        elif kind == "scan":
            page.latest, page.latest_int, page.latest_t = event["y"], event["int_us"], event["t_ns"]
            return
        elif kind in ("state","detached"):
            page.state = event.get("state","Disconnected")
            if kind == "detached":
                page.latest = None
            return
        else:
            return
        ui.Window._update_mask(page)

    def refresh(self):
        states = []
        for key, link in self.links.items():
            page = self.windows[key]
            while True:
                try:
                    self._receive(page, link.evt.get_nowait())
                except queue.Empty:
                    break
            age = (time.time_ns()-page.latest_t)/1e9 if page.latest_t else None
            text = page.state.title()
            if age is not None and age > 15 and page.state == "RECORDING":
                text += f" · last scan {age:.0f} s ago"
            states.append(INSTRUMENTS[key].label + " · " + text)
        self.health.setText("    |    ".join(states))
        self._draw_overlay()

    def closeEvent(self, event):
        self._timer.stop()
        for link in self.links.values():
            link.close()
        event.accept()


def main():
    app = Q.QApplication(sys.argv)
    theme.apply(app)
    sessions = {s["dual_stream"]:s for s in live_sessions() if s.get("dual_stream") in INSTRUMENTS}
    if set(sessions)!=set(INSTRUMENTS) or len({s.get("dual_run_id") for s in sessions.values()})!=1:
        Q.QMessageBox.information(None,"LightKeeper","Open the paired viewer while both recorders are running.")
        return 0
    monitor = Monitor(sessions)
    monitor.showMaximized()
    if "--oxygen" in sys.argv:
        monitor.band_zoom.range(750, 775)
        monitor.band_peak.setChecked(True)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
