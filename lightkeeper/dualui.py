"""Paired field station. Each instrument keeps its own preview, recorder and archive."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
import os
import sys
import time

import numpy as np
from matplotlib.collections import LineCollection
from PySide6 import QtCore, QtGui
from PySide6 import QtWidgets as Q

from . import APP_NAME, VERSION, display, theme, ui
from .devices import list_devices, paired_device_role, wavelength_digest
from .dual import INSTRUMENTS, DualRun, StreamPlan, active_dual_runs
from .icons import icon
from .plotzoom import SpectrumZoom
from .procs import app_home, live_sessions, set_window_holds, watched_runs
from .schedule import estimates, following_day
from .storage import LOCAL_TZ, local_dt
from .tracecolor import TraceColor, trace_legend

SHARED_FIELDS = {
    "label_edit": ("textChanged", "text", "setText"),
    "out_edit": ("textChanged", "text", "setText"),
    "run_days": ("valueChanged", "value", "setValue"),
    "slot_spin": ("valueChanged", "value", "setValue"),
    "cb_reuse": ("toggled", "isChecked", "setChecked"),
    "start_mode": ("currentIndexChanged", "currentIndex", "setCurrentIndex"),
    "stop_mode": ("currentIndexChanged", "currentIndex", "setCurrentIndex"),
    "start_event": ("currentIndexChanged", "currentIndex", "setCurrentIndex"),
    "stop_event": ("currentIndexChanged", "currentIndex", "setCurrentIndex"),
    "start_edit": ("dateTimeChanged", "dateTime", "setDateTime"),
    "stop_edit": ("dateTimeChanged", "dateTime", "setDateTime"),
    "start_off": ("valueChanged", "value", "setValue"),
    "stop_off": ("valueChanged", "value", "setValue"),
    "lat": ("valueChanged", "value", "setValue"),
    "lon": ("valueChanged", "value", "setValue"),
}


def settings():
    if os.environ.get("LIGHTKEEPER_HOME"):
        return QtCore.QSettings(str(app_home() / "settings.ini"), QtCore.QSettings.Format.IniFormat)
    return QtCore.QSettings("LightKeeper", "LightKeeper")


def startup_workspace(argv):
    if "--single" in argv:
        return False, [], None
    sessions = live_sessions()
    active = active_dual_runs()
    if active or any(session.get("dual_stream") in INSTRUMENTS for session in sessions):
        return True, [], None
    if sessions or watched_runs():
        return False, [], None
    if "--dual" in argv or settings().value("paired_workspace", False, type=bool):
        return True, [], None
    if os.environ.get("LIGHTKEEPER_AUTOCONNECT", "1") == "0":
        return False, [], None
    choices, error = list_devices(True, paired=True)
    devices = {identifier for identifier, label in choices if isinstance(identifier, str) and paired_device_role(label)}
    return len(devices) >= 2, choices, error


def normalized_trace(wavelength, counts, valid):
    """Preserve native channel order, signs and gaps. Scale by the largest positive displayed count."""
    return display.spectrum_trace(wavelength, counts, valid, normalize=True)


@dataclass(frozen=True)
class OverlaySample:
    time_ns: int
    wavelength: np.ndarray
    counts: np.ndarray
    valid: np.ndarray | None
    model: str
    int_us: int | None
    dark: np.ndarray | None
    dark_source: str
    native_max_counts: float | None
    axis_label: str = "device axis"


class DualWindow(Q.QMainWindow):
    def __init__(self, auto_confirm=False, progress=None, *, discovery=(), discovery_error=None):
        super().__init__()
        self.auto_confirm = auto_confirm
        self.settings = settings()
        self._plot_settings = (QtCore.QSettings(str(app_home() / "overlay_view.ini"), QtCore.QSettings.Format.IniFormat)
                               if "--overlay" in sys.argv else self.settings)
        existing = active_dual_runs()
        self.pair = existing[-1] if existing else None
        self.archive = None
        self.archive_folders = {}
        self.archive_times = {}
        self._launching = False
        self._stop_pending = set()
        self._started = False
        self._next_discovery = 0.0
        self._watchdog_holds = False
        self._full_from_maximized = False
        self._overlay_signature = None
        self._overlay_xlimits = None
        self._overlay_full_hold = False
        self._overlay_scale = None
        self._overlay_ceilings = []
        self._overlay_cursor_axis = None
        self._overlay_hover = None
        self._shared_source = "maya"
        self._startup_discovery = (discovery, discovery_error)
        self.setWindowIcon(icon())
        self.setWindowTitle(f"{APP_NAME} {VERSION} · Dual spectrometers")
        self.resize(1536, 950)

        center = Q.QWidget()
        self.setCentralWidget(center)
        outer = Q.QVBoxLayout(center)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._toolbar(outer)
        self.extra_previews = {}
        self.progress_rows = Q.QVBoxLayout()
        outer.addLayout(self.progress_rows)
        self.pages = Q.QStackedWidget()
        outer.addWidget(self.pages, 1)
        self.windows = {}
        for key in INSTRUMENTS:
            location_saved = self.settings.contains(f"instruments/{key}/out_dir_location")
            page = ui.Window(auto_confirm=auto_confirm, progress=progress, workspace=self, stream_key=key)
            self.windows[key] = page
            self.progress_rows.addWidget(page.repeat_panel)
            self.pages.addWidget(page)
            page.btn_start.setText("Start both…")
            page.btn_stop.setText("Stop both")
            page.btn_resume.setText("Resume paired run…")
            page.out_edit.setToolTip("Both instruments record to this folder.")
            if not location_saved:
                self._inherit_location(page)
        self._sync_fields()
        self._build_overlay()
        self.tabs.currentChanged.connect(self._select_page)
        QtGui.QShortcut(QtGui.QKeySequence("F11"), self, activated=self.toggle_full)
        self._exit_full = QtGui.QShortcut(QtGui.QKeySequence("Escape"), self, activated=self.toggle_full)
        self._exit_full.setEnabled(False)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(350)
        self._timer.timeout.connect(self._tick)

    def _toolbar(self, outer):
        bar = Q.QFrame()
        bar.setObjectName("strip")
        layout = Q.QHBoxLayout(bar)
        layout.setContentsMargins(14, 4, 14, 4)
        self.tabs = Q.QTabBar()
        self.tabs.setExpanding(False)
        self.tabs.setAccessibleName("Instrument setup and data")
        for info in INSTRUMENTS.values():
            i = self.tabs.addTab(info.label)
            self.tabs.setTabToolTip(i, f"{info.label} setup and data")
        self.tabs.addTab("Combined spectrum")
        self.tabs.setTabToolTip(len(INSTRUMENTS), "Compare both spectra on their native wavelength grids")
        layout.addWidget(self.tabs)
        self.pair_status = Q.QLabel()
        self.pair_status.setObjectName("secondary")
        self.pair_status.setWordWrap(True)
        layout.addWidget(self.pair_status, 1)
        self.start_button = Q.QPushButton("Start both…")
        self.start_button.setObjectName("primary")
        self.start_button.clicked.connect(self.start_pair)
        self.start_button.setEnabled(False)
        self.stop_button = Q.QPushButton("Stop both")
        self.stop_button.setObjectName("danger")
        self.stop_button.clicked.connect(self.stop_pair)
        self.stop_button.hide()
        layout.addWidget(self.start_button)
        layout.addWidget(self.stop_button)
        more = Q.QToolButton()
        more.setText("Paired runs")
        more.setPopupMode(Q.QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = Q.QMenu(more)
        menu.addAction("Open recorded pair…", lambda: self.choose_pair("Open"))
        menu.addAction("Resume unfinished pair…", lambda: self.choose_pair("Resume"))
        menu.addAction("Load both setups from a pair…", lambda: self.choose_pair("Load setup"))
        menu.addAction("Open paired run folder", self._show_folder)
        self.close_archive_action = menu.addAction("Close recorded pair", self._close_archive)
        self.close_archive_action.setEnabled(False)
        menu.addSeparator()
        if sys.platform == "win32":
            menu.addAction("Set up Windows USB drivers…", self._driver_setup)
        self.single_workspace_action = menu.addAction("Single-spectrometer workspace…")
        more.setMenu(menu)
        layout.addWidget(more)
        outer.addWidget(bar)

    def _inherit_location(self, page):
        if not self.settings.contains("out_dir_location"):
            return
        for field in ("out_dir_location", "out_dir", "site_lat", "site_lon"):
            if self.settings.contains(field):
                page.settings.setValue(field, self.settings.value(field))
        page._out_location = page._location_record("out_dir")
        page._out_text = str(ui.resolve_path(page._out_location) or "")
        page.out_edit.setText(page._out_text)
        page.lat.setValue(float(page.settings.value("site_lat", page.lat.value())))
        page.lon.setValue(float(page.settings.value("site_lon", page.lon.value())))

    def _sync_fields(self):
        for key, page in self.windows.items():
            for field, (signal, _, _) in SHARED_FIELDS.items():
                getattr(getattr(page, field), signal).connect(
                    lambda *_args, k=key, f=field: self._sync_field(k, f)
                )
        for field in SHARED_FIELDS:
            self._sync_field("maya", field)

    def _sync_field(self, key, field):
        source = getattr(self.windows[key], field)
        _, getter, setter = SHARED_FIELDS[field]
        value = getattr(source, getter)()
        for other_key, page in self.windows.items():
            target = getattr(page, field)
            if other_key != key and getattr(target, getter)() != value:
                getattr(target, setter)(value)

    def _build_overlay(self):
        panel = Q.QWidget()
        layout = Q.QVBoxLayout(panel)
        layout.setContentsMargins(8, 3, 8, 4)
        layout.setSpacing(2)
        self.archive_controls = Q.QWidget()
        archive_row = Q.QHBoxLayout(self.archive_controls)
        archive_row.setContentsMargins(0, 0, 0, 0)
        self.day = ui.Combo()
        self.day.setAccessibleName("Recorded paired day")
        self.day.currentIndexChanged.connect(self._load_day)
        archive_row.addWidget(self.day)
        self.timeline = ui.JumpSlider(QtCore.Qt.Orientation.Horizontal)
        self.timeline.setAccessibleName("Recorded overlay time")
        self.timeline.setToolTip("Compare the nearest stored spectrum from each instrument at this time.")
        self.timeline.valueChanged.connect(self._draw_overlay)
        archive_row.addWidget(self.timeline, 1)
        self.archive_controls.hide()
        layout.addWidget(self.archive_controls)

        controls = ui.WrappingRow()
        self.canvas = ui.Canvas()
        self.axis = self.canvas.ax[0]
        self.axis.set_xlabel("Wavelength (nm)")
        self.axis.set_ylabel("Peak-normalized counts")
        self.axis.set_xlim(300, 1100)
        self.axis.set_ylim(-0.05, 1.05)
        self.overlay_tb = ui.plot_toolbar(self.canvas, panel)
        controls.addWidget(self.overlay_tb)
        self.overlay_auto = Q.QCheckBox("Auto-scale")
        self.overlay_auto.setChecked(True)
        self.overlay_auto.setToolTip("Fit both axes on every update. The wheel and toolbar hold your manual view.")
        self.overlay_auto.toggled.connect(self._overlay_auto_changed)
        controls.addWidget(self.overlay_auto)
        for name, tip, callback in (
            ("Fit y", "Fit the spectra within the visible wavelength range.", self._overlay_fit_y),
            ("Fit X/Y", "Restore the full displayed wavelength range and fit the spectra.", self._overlay_fit_xy),
            ("Full scale", "Show 0 to 1 in normalized view or the detector limits in counts or counts/s.",
             self._overlay_full_scale),
        ):
            button = Q.QPushButton(name)
            button.setToolTip(tip)
            button.clicked.connect(callback)
            controls.addWidget(button)
        oxygen = Q.QPushButton("O₂ 760")
        oxygen.setToolTip("Zoom to 750–775 nm and fit both visible spectra in y")
        oxygen.clicked.connect(lambda: self.band_zoom.range(750, 775))
        controls.addWidget(oxygen)
        self.overlay_normalize = Q.QCheckBox("Normalize")
        self.overlay_normalize.setChecked(True)
        self.overlay_normalize.setToolTip("Divide each displayed trace by its own positive peak.")
        self.overlay_normalize.toggled.connect(self._overlay_options_changed)
        controls.addWidget(self.overlay_normalize)
        self.band_peak = Q.QCheckBox("Band peak")
        self.band_peak.setToolTip("Scale each trace to 1 at its highest visible point. Reset with Fit X/Y.")
        self.band_peak.toggled.connect(self._overlay_options_changed)
        controls.addWidget(self.band_peak)
        self._range_timer = QtCore.QTimer(self)
        self._range_timer.setSingleShot(True)
        self._range_timer.timeout.connect(self._update_band)
        self.axis.callbacks.connect("xlim_changed", lambda _: self._schedule_band())
        self.overlay_dark = Q.QCheckBox("Subtract darks")
        self.overlay_dark.setChecked(True)
        self.overlay_dark.setToolTip("Subtract each instrument's matched covered dark or open-port night background.")
        self.overlay_dark.toggled.connect(self._overlay_options_changed)
        controls.addWidget(self.overlay_dark)
        self.overlay_cursor_toggle = Q.QCheckBox("Cursor")
        self.overlay_cursor_toggle.setToolTip("Click or drag on the plot. Arrow keys move to the next wavelength, Shift moves ten.")
        controls.addWidget(self.overlay_cursor_toggle)
        display_button = Q.QToolButton()
        display_button.setText("Display")
        display_button.setPopupMode(Q.QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = Q.QMenu(display_button)
        self.overlay_rate = menu.addAction("Counts per second")
        self.overlay_log = menu.addAction("Logarithmic y-axis")
        self.overlay_mask = menu.addAction("Hide hot and cold pixels")
        self.overlay_edges = menu.addAction("Show all detector channels")
        for action in (self.overlay_rate, self.overlay_log, self.overlay_mask, self.overlay_edges):
            action.setCheckable(True)
        self.overlay_rate.setEnabled(False)
        self.overlay_mask.setChecked(True)
        for action in (self.overlay_rate, self.overlay_log, self.overlay_mask, self.overlay_edges):
            action.toggled.connect(self._overlay_options_changed)
        calibrated = menu.addMenu("Calibrated wavelength axis")
        self.overlay_cal = {}
        for key, instrument in INSTRUMENTS.items():
            action = calibrated.addAction(instrument.label)
            action.setCheckable(True)
            action.setChecked(True)
            action.setEnabled(False)
            action.toggled.connect(self._overlay_options_changed)
            self.overlay_cal[key] = action
        menu.addAction("O₂ B band · 682–695 nm", lambda: self.band_zoom.range(682,695))
        menu.addAction("Instrument colors", self._instrument_colors)
        menu.addAction("Wavelength colors", lambda: [st.set_style(True) for st in self.trace_styles.values()])
        self.trace_menu = menu.addMenu("Trace colors")
        help_action = menu.addAction("Wheel zooms y, Shift+wheel zooms x, Ctrl+wheel zooms both")
        help_action.setEnabled(False)
        display_button.setMenu(menu)
        controls.addWidget(display_button)
        controls.addStretch(1)
        layout.addLayout(controls)
        self.overlay_cursor_info = Q.QLabel()
        self.overlay_cursor_info.setObjectName("secondary")
        self.overlay_cursor_info.setSizePolicy(Q.QSizePolicy.Policy.Ignored, Q.QSizePolicy.Policy.Fixed)
        self.overlay_cursor_info.setWordWrap(False)
        self.overlay_cursor_info.setMinimumHeight(self.overlay_cursor_info.fontMetrics().height() + 4)
        layout.addWidget(self.overlay_cursor_info)
        self.lines = {}
        self.gap_segments = {}
        self.trace_styles = {}
        self.show_trace = {}
        for key, instrument in INSTRUMENTS.items():
            self.lines[key], = self.axis.plot([], [], linewidth=1.35, color=instrument.color, label=instrument.label)
            segments = LineCollection([], linewidths=self.lines[key].get_linewidth(), zorder=2)
            self.axis.add_collection(segments, autolim=False)
            self.gap_segments[key] = segments
            options = self.trace_menu.addMenu(instrument.label)
            options.addAction(instrument.label).setEnabled(False)
            options.addSeparator()
            self.trace_styles[key] = TraceColor(self.lines[key], options, self._plot_settings, f"overlay/{key}",
                                                instrument.color, False, self._overlay_legend, segments)
            options.addSeparator()
            show = options.addAction("Show trace")
            show.setCheckable(True)
            show.setChecked(True)
            show.triggered.connect(lambda checked, k=key: self._show_traces(
                set(INSTRUMENTS) if checked else set(INSTRUMENTS) - {k}))
            self.show_trace[key] = show
            options.addAction("Show only this trace", lambda checked=False, k=key: self._show_traces({k}))
            options.addAction("Show both traces", lambda: self._show_traces(set(INSTRUMENTS)))
        self.trace_menu.addAction("Reset colors", self._reset_colors)
        self._overlay_legend()
        self.canvas.installEventFilter(self)
        self.empty_overlay = self.axis.text(0.5, 0.53, "Waiting for spectra from the instruments",
                                             transform=self.axis.transAxes, ha="center", color=theme.TEXT2)
        self.overlay_cursor = ui.WavelengthCursor(self.canvas, self.overlay_tb, lambda: [self.axis],
                                                  lambda: self._overlay_cursor_axis, self._overlay_cursor_text)
        self.overlay_cursor.bind_menu(self.overlay_cursor_info, menu)
        self.overlay_cursor_toggle.toggled.connect(self.overlay_cursor.enable)
        self.canvas.mpl_connect("motion_notify_event", self._overlay_pointer)
        self.canvas.mpl_connect("figure_leave_event", lambda _ev: self._overlay_pointer(None))
        self.canvas.mpl_connect("scroll_event", self._overlay_scroll)
        self.canvas.mpl_connect("button_press_event", self._overlay_click)
        self.canvas.mpl_connect("button_release_event", self._overlay_release)
        layout.addWidget(self.canvas, 1)
        self.band_zoom = SpectrumZoom(self.canvas, self.overlay_tb, [self.axis], self._overlay_manual,
                                      self._overlay_fit_y, self._overlay_fit_xy, self.overlay_cursor)
        footer = Q.QHBoxLayout()
        self.summary = Q.QLabel()
        self.summary.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.summary.setObjectName("secondary")
        self.summary.setWordWrap(True)
        footer.addWidget(self.summary, 1)
        details = Q.QPushButton("Details…")
        details.clicked.connect(self._overlay_details)
        footer.addWidget(details)
        layout.addLayout(footer)
        self.overlay_status = Q.QLabel(panel)
        self.overlay_status.hide()
        self.overlay_status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.pages.addWidget(panel)

    def _overlay_details(self):
        dialog = Q.QDialog(self)
        dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle("Spectrum details · current snapshot")
        dialog.resize(820, 500)
        box = Q.QVBoxLayout(dialog)
        text = Q.QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(self.overlay_status.text().replace("    |    ", "\n\n").replace(
            "Reused backgrounds: ", "Reused backgrounds:\n").replace(" | ", "\n"))
        box.addWidget(text)
        close = Q.QPushButton("Close")
        close.clicked.connect(dialog.close)
        box.addWidget(close)
        dialog.show()

    def _instrument_colors(self):
        self._set_color("maya", "#60d8ee")
        self._set_color("usb650", "#ffb356")

    def _overlay_legend(self):
        # With the same wavelength palette, use weight to keep both traces identifiable.
        both = all(s.rainbow and s.line.get_visible() for s in self.trace_styles.values())
        for key, style in self.trace_styles.items():
            width = 2.4 if key == "maya" else 1.0
            style.band.set_linewidth(width if both else 1.5)
            style.line.set_linewidth(width if both else 1.35)
            self.gap_segments[key].set_linewidth(style.line.get_linewidth())
        self.lines["usb650"].set_linestyle("--" if not any(
            style.rainbow for style in self.trace_styles.values()) else "-")
        self.legend = trace_legend(self.axis, self.trace_styles.values(), frameon=True)
        for key, text in zip(INSTRUMENTS, self.legend.get_texts()):
            if both:
                text.set_text(text.get_text() + (" (thick)" if key == "maya" else " (thin)"))
            elif not self.lines[key].get_visible():
                text.set_text(text.get_text() + " (hidden)")
                text.set_alpha(0.65)

    def eventFilter(self, obj, event):
        # Handle the legend before Matplotlib can start a right-button pan or zoom.
        if (event.type() == QtCore.QEvent.Type.MouseButtonPress and obj is self.canvas
                and event.button() == QtCore.Qt.MouseButton.RightButton):
            x, y = self.canvas.mouseEventCoords(event.position())
            if self.legend.get_window_extent().contains(x, y):
                # Use the whole row, including the swatch and whitespace beside a short name.
                centers = [text.get_window_extent().get_points()[:, 1].mean() for text in self.legend.get_texts()]
                key = list(INSTRUMENTS)[np.argmin(np.abs(np.asarray(centers) - y))]
                self.trace_styles[key].menu.popup(event.globalPosition().toPoint())
                return True
        return super().eventFilter(obj, event)

    def _show_traces(self, visible):
        for key, line in self.lines.items():
            line.set_visible(key in visible)
            self.gap_segments[key].set_visible(key in visible)
            self.show_trace[key].setChecked(key in visible)
            self.show_trace[key].setEnabled(key not in visible or len(visible) > 1)
        self._overlay_legend()
        self._overlay_options_changed()

    @property
    def colors(self):
        return {key: style.color for key, style in self.trace_styles.items()}

    def _reset_colors(self):
        for style in self.trace_styles.values():
            style.reset()

    def _set_color(self, key, color):
        self.trace_styles[key].set_style(False, color)

    def _select_page(self, index):
        self.pages.setCurrentIndex(index)
        if index < len(self.windows):
            self._shared_source = list(self.windows)[index]
        elif index == len(self.windows):
            self._draw_overlay()

    def startup_finished(self):
        self._started = True
        for page in self.windows.values():
            page.startup_finished()
            page._try_attach()
        if self.pair is None:
            supplied, error = self._startup_discovery
            self.refresh_devices(supplied or None, error)
        else:
            self.pair_status.setText(self.pair.root.name)
        if "--overlay" in sys.argv:
            if not self._plot_settings.contains("overlay/maya_color"):
                self._instrument_colors()
            self.tabs.setCurrentIndex(len(self.windows))
            self.showMaximized()
        self._timer.start()
        self._tick()

    def session_matches(self, key, session):
        if session.get("dual_stream") != key:
            return False
        return self.pair is None or (session.get("dual_run_id") == self.pair.run_id
                                     and session.get("serial") == self.pair.streams[key].serial)

    def _extra_busy(self, role=None):
        return any((page.engine.state != "DISCONNECTED" or page._pending_connect)
                   for (key, _), page in self.extra_previews.items() if role is None or key == role)

    def _preview_choices(self, role, choices):
        """Reserve one serial for the paired recorder and give every other unit a live tab."""
        real = dict((i, label) for i, label in choices if isinstance(i, str) and paired_device_role(label) == role)
        primary = self.windows[role].dev_combo.currentData()
        if primary not in real:
            last = self.windows[role].settings.value("last_serial", "")
            primary = next((i for i in real if i.partition(":")[2] == last), next(iter(real), None))
        real.pop(primary, None)
        for key, page in list(self.extra_previews.items()):
            if key[0] == role and key[1] not in real:
                self.tabs.removeTab(self.pages.indexOf(page))
                self.pages.removeWidget(page)
                page.close()
                page.repeat_panel.deleteLater()
                page.deleteLater()
                del self.extra_previews[key]
        for identifier, label in real.items():
            if (role, identifier) in self.extra_previews:
                continue
            serial = identifier.partition(":")[2]
            page = ui.Window(auto_confirm=self.auto_confirm, workspace=self, stream_key=f"preview_{role}_{serial}")
            self.extra_previews[role, identifier] = page
            self.progress_rows.addWidget(page.repeat_panel)
            self.pages.addWidget(page)
            index = self.tabs.addTab(f"{INSTRUMENTS[role].label} · {serial}")
            self.tabs.setTabToolTip(index, "Live preview and repeat saves only")
            for button in (page.btn_start, page.btn_resume, page.btn_stop):
                button.hide()
            page.dev_combo.addItem(label, identifier)
            page._auto_connect()
        return [(i, label) for i, label in choices if i not in real]

    def _has_preview(self):
        return self._extra_busy() or any(page.engine.state != "DISCONNECTED" or page._pending_connect for page in self.windows.values())

    def _has_recorder(self):
        return any(page.link or page._expect_attach for page in self.windows.values())

    def refresh_devices(self, supplied=None, error=None):
        if self._launching or self.archive is not None or self._has_recorder() or live_sessions() or watched_runs():
            self.statusBar().showMessage("Device refresh is available when both recorders are idle.", 8000)
            return
        roles = tuple(key for key, page in self.windows.items()
                      if page.engine.state == "DISCONNECTED" and not page._pending_connect and not self._extra_busy(key))
        if not roles:
            return
        self._next_discovery = time.monotonic() + 8
        choices, diagnostic = list_devices(True, paired=True, roles=roles) if supplied is None else (supplied, error)
        for key in roles:
            page = self.windows[key]
            available = self._preview_choices(key, choices)
            current = page.dev_combo.currentData()
            page.dev_combo.clear()
            for identifier, label in available:
                if paired_device_role(label) == key:
                    page.dev_combo.addItem(label, identifier)
            if not page.dev_combo.count():
                page.dev_combo.addItem(f"No {INSTRUMENTS[key].label} found", None)
            index = page.dev_combo.findData(current)
            if index >= 0:
                page.dev_combo.setCurrentIndex(index)
            page.dev_info.setText(diagnostic or "Plug in the instrument and refresh to search again.")
            if diagnostic:
                page._log(f"device search: {diagnostic}")
            page._auto_connect()

    def _tick(self):
        holds = self._has_preview()
        if holds != self._watchdog_holds:
            self._watchdog_holds = holds
            set_window_holds(holds)
        recording = self._has_recorder()
        self.start_button.setEnabled(self._ready())
        for page in self.extra_previews.values():
            page.btn_connect.setEnabled(not recording and not self._launching and page.state in ("DISCONNECTED", "IDLE", "PREVIEW"))
        self.stop_button.setVisible(recording)
        self.stop_button.setEnabled(not self._launching and recording)
        statuses = []
        for index, (key, page) in enumerate(self.windows.items()):
            if key in self._stop_pending and (page.link or not page._expect_attach):
                if page.link:
                    page._cmd("stop")
                self._stop_pending.discard(key)
            state = "Starting" if page._expect_attach else ui.STATE.get(page.state, ("", page.state.title()))[1]
            prompt = page.state in ("AWAIT_COVER", "AWAIT_UNCOVER", "POST_RUN", "NIGHT_PROMPT")
            self.tabs.setTabText(index, INSTRUMENTS[key].label + (" •" if prompt else ""))
            statuses.append(f"{INSTRUMENTS[key].label} · {state}")
        if self.archive is not None:
            text = f"Read-only · {self.archive.root.name}"
        else:
            text = "    |    ".join(statuses)
        if self.pair_status.text() != text:
            self.pair_status.setText(text)
        if (self._started and not self._launching and not recording and self.archive is None
                and time.monotonic() > self._next_discovery):
            self._next_discovery = time.monotonic() + 8
            if any(page._auto for page in self.windows.values()) and not live_sessions() and not watched_runs():
                self.refresh_devices()
        if self.tabs.currentIndex() == len(self.windows):
            self._draw_overlay()

    def _ready(self):
        return (not self._launching and self.archive is None and not self._has_recorder() and not self._extra_busy()
                and all(page.state in ("IDLE", "PREVIEW") and page.info.get("serial") and page.wl_dev is not None
                        for page in self.windows.values()))

    def _confirm(self, title, text, accept, cancel="Cancel"):
        return self.windows[self._shared_source]._ask(title, text, accept, cancel)

    def _warn(self, text):
        Q.QMessageBox.warning(self, APP_NAME, str(text))

    def _plans(self):
        for window in self.windows.values():
            window._commit_output_location()
        plans = {key: instrument._plan() for key, instrument in self.windows.items()}
        common = plans[self._shared_source]
        if not common.out_dir:
            raise ValueError("Reconnect the saved drive or choose a folder in Save in.")
        start, stop = common.start_dt(), common.stop_dt()
        now = dt.datetime.now(LOCAL_TZ)
        if stop.timestamp() <= max(start.timestamp(), now.timestamp()):
            raise ValueError("The stop time must be after the start and in the future.")
        warning = ui.site_problem(common.site_lat, common.site_lon)
        if warning and (common.start_event or common.stop_event) and (common.site_lat, common.site_lon) == (0, 0):
            raise ValueError(warning + " Set the site under Show advanced settings.")
        streams = []
        messages = []
        total = 0.0
        for key, plan in plans.items():
            instrument = self.windows[key]
            plan.device_backend = instrument.info["kind"]
            plan.device_axis_sha256 = wavelength_digest(instrument.wl_dev)
            after, t0, t1 = plan, start, stop
            while (after := following_day(after, t0, t1)) is not None:
                t0, t1 = after.start_dt(), after.stop_dt()
            e = estimates(plan, len(instrument.wl_dev), int(instrument.info["min_int_us_used"]),
                          int(instrument.info["max_int_us"]), t0=start, t1=stop)
            total += e["data_gb_expected"] * plan.run_days
            messages.append(f"{INSTRUMENTS[key].label} [{instrument.info['serial']}], "
                            f"fiber {plan.fiber_id or 'unspecified'} · {plan.int_ms:g} ms "
                            f"({'automatic' if plan.auto_exposure else 'fixed'}) · "
                            f"{'reuse matched backgrounds (otherwise raw)' if plan.reuse_background else 'pre-run darks' if plan.pre_darks else 'no pre-run darks'}, "
                            f"{'post-run darks' if plan.post_darks else 'no post-run darks'}")
            plan.resolved_start_local = start.isoformat()
            plan.resolved_stop_local = stop.isoformat()
            identifier = instrument.dev_combo.currentData()
            streams.append(StreamPlan(key, str(instrument.info["serial"]), plan,
                                      identifier if isinstance(identifier, int) else None))
        if e["disk_free_gb"] == e["disk_free_gb"] and total > e["disk_free_gb"]:
            raise ValueError(f"Both instruments may need {total:.2f} GB. The selected drive has {e['disk_free_gb']:.2f} GB free.")
        label_start = "as soon as the instruments are ready" if common.start_now else start.isoformat(timespec="seconds")
        summary = (f"{common.label}\n{common.out_dir}\n\nStart {label_start}\n"
                   f"Stop {stop.isoformat(timespec='seconds')}\n"
                   f"{common.run_days} day(s) · {common.slot_s:g} s slots · approximately {total:.2f} GB total\n\n"
                   + "\n".join(messages))
        if warning:
            summary += "\n\n" + warning
        return common, streams, summary

    def start_pair(self):
        if self._extra_busy():
            self.statusBar().showMessage("Disconnect additional live previews before starting the paired recorders.", 8000)
            return
        if not self._ready():
            self.statusBar().showMessage("Connect both instruments before starting a paired run.", 8000)
            return
        self._launching = True
        try:
            common, streams, summary = self._plans()
            if not self._confirm("Start both spectrometers", summary, "Continue"):
                return
            darks = [INSTRUMENTS[stream.key].label for stream in streams if stream.plan.pre_darks]
            if darks and not self._confirm("Cover inputs for pre-run darks", "Fully cover the input for " +
                                           " and ".join(darks) + ". Each instrument will ask you when to uncover its input.",
                                           "Record darks"):
                return
            if common.start_now:
                start = dt.datetime.now(LOCAL_TZ).isoformat()
                for stream in streams:
                    stream.plan.resolved_start_local = start
            pair = DualRun.create(common.out_dir, common.label, streams)
            self.pair = pair
            self._launch(pair.start_commands())
        except (OSError, ValueError) as exc:
            self._warn(exc)
        finally:
            self._launching = False

    def _launch(self, commands):
        if not commands:
            self.statusBar().showMessage("No eligible recorder to start.", 8000)
            return
        if not all(self.windows[key]._release_local_device() for key in commands):
            raise OSError("An instrument did not release its preview. The paired plan is saved. Check each instrument and resume the pair.")
        failed = []
        for key, args in commands.items():
            page = self.windows[key]
            page._reset_day_display()
            if not page._launch_background(args, self.pair.streams[key].serial):
                failed.append(INSTRUMENTS[key].label)
        if failed:
            self._warn("Could not launch " + " and ".join(failed) + ". The paired plan is saved. Use Resume unfinished pair to retry.")
        else:
            self.statusBar().showMessage(f"Paired run folder · {self.pair.root}", 12000)

    def stop_pair(self):
        if not self._has_recorder() or self._launching:
            return
        if not self._confirm("Stop both recorders", "End both acquisitions and cancel their remaining scheduled days? "
                             "Configured post-run darks can still follow.", "Stop both", "Keep running"):
            return
        for key, page in self.windows.items():
            if page.link is not None:
                page._cmd("stop")
            elif page._expect_attach:
                self._stop_pending.add(key)

    def _show_folder(self):
        run = self.archive or self.pair
        if run is not None:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(run.root)))

    def _driver_setup(self):
        if self._has_preview() or self._has_recorder() or live_sessions() or watched_runs():
            self._warn("Disconnect previews and wait for recordings to finish before setting up USB drivers.")
            return
        from .windows_setup import open_driver_setup
        open_driver_setup()

    def choose_pair(self, action):
        if self._launching or any(page._load for page in self.windows.values()):
            return
        if action != "Resume" and self._has_recorder():
            self._warn("Wait for the recorders to finish before opening or loading a different pair.")
            return
        base = (self.archive or self.pair).root if self.archive or self.pair else self.windows[self._shared_source]._output_dir()
        path, _ = Q.QFileDialog.getOpenFileName(self, f"{action} paired run", str(base), "Paired run (dual_run.json)")
        if not path:
            return
        try:
            pair = DualRun.load(path)
            if action == "Open":
                self._open_archive(pair)
            elif action == "Resume":
                self._resume_pair(pair)
            elif self._confirm("Load both setups", f"Use the acquisition and fiber settings from {pair.root.name}?",
                               "Load setup"):
                for key, page in self.windows.items():
                    page._apply_setup({"plan": pair.streams[key].plan.to_dict(), "app": f"{APP_NAME} {VERSION}"},
                                      str(path), f"Setup copied from {pair.root.name}")
        except (OSError, ValueError) as exc:
            self._warn(exc)

    def _resume_pair(self, pair):
        if self._extra_busy():
            raise ValueError("Disconnect additional live previews before resuming the paired recorders.")
        if self._has_recorder() and (self.pair is None or self.pair.root != pair.root):
            raise ValueError("This window is already attached to a different pair.")
        commands = pair.resume_commands()
        missing = [key for key, stream in pair.streams.items()
                   if pair.stream_status(key)[1] is None and dt.datetime.now(LOCAL_TZ) < stream.plan.stop_dt()]
        commands.update(pair.start_commands(missing))
        if not commands:
            self.statusBar().showMessage("Both streams are already running or have finished.", 10000)
            return
        if not self._confirm("Resume unfinished pair", f"Resume {pair.root.name}\n" +
                             "\n".join(INSTRUMENTS[key].label for key in commands), "Resume"):
            return
        self.pair = pair
        self._launching = True
        try:
            self._close_archive()
            self._launch(commands)
        finally:
            self._launching = False

    def _open_archive(self, pair):
        folders = {key: pair.spectra_folders(key) for key in self.windows}
        days = sorted({day for stream in folders.values() for day in stream})
        if not days:
            raise ValueError("This pair has no archived spectra yet.")
        for page in self.windows.values():
            if not page._release_local_device():
                raise OSError("Disconnect the previews before opening a recorded pair.")
            page.latest = page.latest_int = page.latest_t = None
            page.l_live.set_data([], [])
            page.l_dark.set_data([], [])
        self.archive = pair
        self.archive_folders = folders
        with QtCore.QSignalBlocker(self.day):
            self.day.clear()
            for day in days:
                self.day.addItem(f"Day {day:02d}", day)
        self.archive_controls.show()
        self.close_archive_action.setEnabled(True)
        self.tabs.setCurrentIndex(len(self.windows))
        self._load_day()

    def _load_day(self, _index=None):
        if self.archive is None:
            return
        if any(page._load for page in self.windows.values()):
            return
        day = self.day.currentData()
        self.archive_times.clear()
        self._overlay_signature = None
        self._overlay_xlimits = None
        self.timeline.hide()
        self.day.setEnabled(False)
        for key, page in self.windows.items():
            page._close_recorded_run()
            if folder := self.archive_folders[key].get(day):
                page._start_load(str(folder))

    def _close_archive(self):
        if any(page._load for page in self.windows.values()):
            return
        self.archive = None
        self.archive_times.clear()
        self.archive_controls.hide()
        self.close_archive_action.setEnabled(False)
        for page in self.windows.values():
            page._close_recorded_run()
        self._overlay_signature = None
        self._overlay_xlimits = None

    def _archived_sample(self, key, page):
        if page.viewing is None or key not in self.archive_times:
            return None
        run = page.viewing
        times = self.archive_times[key]
        target = self._target_time + self.timeline.value() / 10
        index = int(np.argmin(np.abs(times - target)))
        cadence = self.archive.streams[key].plan.slot_s * run["stride"]
        if abs(times[index] - target) > max(1.0, cadence):
            return None
        _, _, counts = run["spectra"][index]
        time_ns, int_us = run["spectrum_metadata"][index]
        return OverlaySample(time_ns, run["wl"], counts, run["valid"], run["model"] or INSTRUMENTS[key].label, int_us,
                             run["darks"].get(int_us), run["dark_source"], run["native_max_counts"])

    def _live_sample(self, key, page):
        if page.state not in ("IDLE", "PREVIEW", "RECORDING", "BURST") or page.latest is None or page.latest_t is None:
            return None
        calibrated = self.overlay_cal[key].isEnabled() and self.overlay_cal[key].isChecked()
        wavelength = page.axis if calibrated else page.wl_dev
        if wavelength is None:
            return None
        int_us = page.latest_int
        return OverlaySample(page.latest_t, wavelength, page.latest, page.valid,
                             page.info.get("model") or INSTRUMENTS[key].label,
                             int_us, page.darks.get(int_us), page.dark_source or "",
                             page.info.get("native_max_counts"),
                             axis_label=page.axis_label if calibrated else "device axis")

    def _schedule_band(self):
        if self.band_peak.isChecked() and self.band_peak.isEnabled() and not self.overlay_auto.isChecked():
            self._range_timer.start(40)

    def _update_band(self):
        if self.band_peak.isChecked() and self.band_peak.isEnabled() and not self.overlay_auto.isChecked():
            self._overlay_signature = None
            self._draw_overlay()
            ui.fit_spectrum_y(self.axis, self.axis.get_xlim())
            self.canvas.draw_idle()

    def _overlay_options_changed(self):
        self.band_peak.setEnabled(self.overlay_normalize.isChecked())
        if self.band_peak.isChecked() and self.band_peak.isEnabled() and self.overlay_auto.isChecked():
            self._overlay_manual()
        self.overlay_rate.setEnabled(not self.overlay_normalize.isChecked())
        self._overlay_signature = None
        self._draw_overlay()

    def _overlay_auto_changed(self, enabled):
        if enabled:
            self._overlay_full_hold = False
            self._overlay_fit_xy()

    def _overlay_manual(self):
        self._overlay_full_hold = False
        if self.overlay_auto.isChecked() and self.band_peak.isChecked():
            self._overlay_signature = None
        with QtCore.QSignalBlocker(self.overlay_auto):
            self.overlay_auto.setChecked(False)

    def _overlay_fit_y(self):
        self._overlay_manual()
        if self.band_peak.isChecked() and self.overlay_normalize.isChecked():
            self._range_timer.stop()
            self._overlay_signature = None
            self._draw_overlay()
        ui.fit_spectrum_y(self.axis, self.axis.get_xlim())
        self.canvas.draw_idle()

    def _fit_overlay_x(self):
        if self._overlay_xlimits is not None:
            self.axis.set_xlim(self._overlay_xlimits)

    def _overlay_fit_xy(self):
        self._overlay_full_hold = False
        if self.band_peak.isChecked():
            self.band_peak.setChecked(False)
        self._fit_overlay_x()
        ui.fit_spectrum_y(self.axis)
        self.canvas.draw_idle()

    def _overlay_full_scale(self):
        self._overlay_manual()
        self.band_peak.setChecked(False)
        self._overlay_full_hold = True
        self._fit_overlay_x()
        self._apply_overlay_full_scale()
        self.canvas.draw_idle()

    def _apply_overlay_full_scale(self):
        top = 1 if self.overlay_normalize.isChecked() else max(self._overlay_ceilings, default=None)
        if top is None:
            ui.fit_spectrum_y(self.axis)
            return
        if self.overlay_log.isChecked():
            ui.fit_spectrum_y(self.axis)
            lower = self.axis.get_ylim()[0]
            self.axis.set_ylim(min(lower, top / 10), top * 1.15)
        else:
            minima = [np.nanmin(line.get_ydata()) for line in self.lines.values() if len(line.get_ydata())]
            bottom = min(0, *minima) if minima else 0
            if bottom < 0:
                bottom -= 0.02 * (top - bottom)
            self.axis.set_ylim(bottom, top * 1.03)

    def _overlay_scroll(self, ev):
        if ev.inaxes is self.axis and ev.xdata is not None and ev.ydata is not None:
            self._overlay_manual()
            ui.zoom_spectrum_axes(self.axis, ev)
            self.canvas.draw_idle()

    def _overlay_click(self, ev):
        if ev.inaxes is self.axis and self.overlay_tb.mode and not ev.dblclick:
            self._overlay_manual()
        if ev.inaxes is self.axis and ev.dblclick:
            if getattr(ev, "key", None) == "shift":
                self.toggle_full()
                return
            if self.overlay_auto.isChecked():
                self._overlay_fit_xy()
            else:
                self.overlay_auto.setChecked(True)

    def _overlay_release(self, ev):
        if ev.inaxes is self.axis and self.overlay_tb.mode:
            self._overlay_manual()

    def _overlay_pointer(self, ev):
        hovered = ev.xdata if ev is not None and ev.inaxes is self.axis else None
        if hovered != self._overlay_hover:
            self._overlay_hover = hovered
            self._overlay_cursor_text()

    def _overlay_cursor_text(self):
        cursor = self.overlay_cursor
        if cursor.on and cursor.x is None:
            self.overlay_cursor_info.setText(cursor.hint or "Click the plot to place the cursor")
        elif cursor.on and cursor.hint:
            self.overlay_cursor_info.setText(cursor.hint)
        elif (wavelength := cursor.x if cursor.on else self._overlay_hover) is not None:
            readings = [f"{'Cursor' if cursor.on else 'Pointer'} {wavelength:.2f} nm"]
            for key, line in self.lines.items():
                x, y = np.asarray(line.get_xdata()), np.asarray(line.get_ydata())
                shown = np.isfinite(x) & np.isfinite(y)
                if not shown.any() or not x[shown].min() <= wavelength <= x[shown].max():
                    continue
                pixel = int(np.nanargmin(np.abs(x - wavelength)))
                value = f"{y[pixel]:,.4g}" if shown[pixel] else "hidden"
                readings.append(f"{INSTRUMENTS[key].label} {value} ({x[pixel]:.2f} nm, pixel {pixel})")
            self.overlay_cursor_info.setText("    |    ".join(readings))
        else:
            self.overlay_cursor_info.setText("Right-drag to select wavelengths or y range    ·    Wheel scales y    ·    Double-click resets")

    def _overlay_trace(self, sample, *, normalize, per_second, logarithmic):
        show = np.ones(len(sample.counts), dtype=bool)
        if not self.overlay_edges.isChecked():
            show[:] = False
            show[display.display_channels(sample.model, len(sample.counts), sample.counts)] = True
        if self.overlay_mask.isChecked() and sample.valid is not None and sample.valid.shape == show.shape:
            show &= sample.valid
        dark = sample.dark if self.overlay_dark.isChecked() else None
        x, y = display.spectrum_trace(sample.wavelength, sample.counts, show, int_us=sample.int_us,
                                      dark=dark, per_second=per_second, normalize=normalize, logarithmic=logarithmic)

        if normalize and self.band_peak.isChecked() and len(y) and not self.overlay_auto.isChecked():
            lo, hi = sorted(self.axis.get_xlim())
            band = y[(x >= lo) & (x <= hi) & np.isfinite(y)]
            if not band.size or band.max() <= 0:
                return (), ()
            y = y / band.max()
        return x, y

    def _draw_overlay(self, _value=None):
        if self.archive is not None and not self.archive_times and not any(page._load for page in self.windows.values()):
            self.archive_times = {key: np.array([entry[0].timestamp() for entry in page.viewing["spectra"]])
                                  for key, page in self.windows.items() if page.viewing and page.viewing["spectra"]}
            if self.archive_times:
                self._target_time = min(float(times.min()) for times in self.archive_times.values())
                last = max(float(times.max()) for times in self.archive_times.values())
                with QtCore.QSignalBlocker(self.timeline):
                    self.timeline.setRange(0, round(10 * (last - self._target_time)))
                    self.timeline.setValue(0)
                self.timeline.show()
            self.day.setEnabled(True)
        for key, page in self.windows.items():
            self.overlay_cal[key].setEnabled(self.archive is None and page.cb_cal.isEnabled() and page.axis is not None
                                             and not np.array_equal(page.axis, page.wl_dev))
        samples = {key: (self._archived_sample(key, page) if self.archive is not None else self._live_sample(key, page))
                   for key, page in self.windows.items()}
        signature = (id(self.archive), self.timeline.value(), self.day.currentData(),
                     *(None if sample is None else (sample.time_ns, id(sample.wavelength), id(sample.counts),
                                                    id(sample.valid), id(sample.dark), sample.dark_source)
                       for sample in samples.values()))
        if signature == self._overlay_signature:
            return
        self._overlay_signature = signature
        normalize = self.overlay_normalize.isChecked()
        per_second = not normalize and self.overlay_rate.isChecked()
        logarithmic = self.overlay_log.isChecked()
        local_peak = normalize and self.band_peak.isChecked() and not self.overlay_auto.isChecked()
        scale = ("log" if logarithmic else "linear", normalize, per_second, local_peak)
        scale_changed = scale != self._overlay_scale
        if scale_changed:
            self._overlay_scale = scale
            self.axis.set_yscale(scale[0])
            self.axis.set_ylabel("Visible band peak = 1" if local_peak else "Peak-normalized counts" if normalize else "Counts/s" if per_second else "Counts")
        brief = []
        trace_times = []
        labels = []
        grids = []
        gaps_joined = False
        self._overlay_ceilings = []
        for key, sample in samples.items():
            segments = []
            if not self.lines[key].get_visible():
                self.lines[key].set_data([], [])
                self.gap_segments[key].set_segments([])
                self.trace_styles[key].refresh()
                brief.append(f"{INSTRUMENTS[key].label} · hidden")
                labels.append(brief[-1])
                continue
            if sample is None:
                x, y = (), ()
                detail = "no spectrum at this time" if self.archive is not None else "no current spectrum"
            else:
                stamp = local_dt(sample.time_ns)
                x, y = self._overlay_trace(sample, normalize=normalize, per_second=per_second, logarithmic=logarithmic)
                detail = stamp.strftime("%H:%M:%S.%f")[:-3] + " " + stamp.strftime("%Z")
                if sample.int_us:
                    detail += f" · {sample.int_us / 1000:g} ms"
                if sample.dark is None:
                    detail += " · RAW (no matched dark)"
                elif self.overlay_dark.isChecked():
                    detail += f" · subtracted {sample.dark_source or 'matched dark'}"
                else:
                    detail += " · matched dark available"
                if sample.axis_label != "device axis":
                    detail += f" · {sample.axis_label}"
                trace_times.append(sample.time_ns)
                if len(y):
                    grids.append(np.asarray(x)[np.isfinite(y)])
                    if self.overlay_mask.isChecked() and sample.valid is not None and sample.valid.shape == y.shape:
                        segments = display.masked_pixel_segments(x, y, sample.valid)
                else:
                    detail += " · no displayable signal"
                if sample.native_max_counts and (not per_second or sample.int_us):
                    self._overlay_ceilings.append(sample.native_max_counts * (1e6 / sample.int_us if per_second else 1))
            self.lines[key].set_data(x, y)
            self.gap_segments[key].set_segments(segments)
            self.trace_styles[key].refresh()
            gaps_joined = gaps_joined or bool(segments)
            short = detail
            if sample is not None and len(y):
                exp = f"{sample.int_us / 1000:g} ms" if sample.int_us else "Exposure unknown"
                if sample.dark is None:
                    correction = "RAW · no match"
                elif not self.overlay_dark.isChecked():
                    correction = "RAW · subtraction off"
                elif "night" in sample.dark_source.lower():
                    correction = "Night background subtracted"
                elif sample.dark_source.startswith("Reused backgrounds"):
                    correction = "Reused background subtracted"
                elif sample.dark_source:
                    correction = "Background subtracted"
                else:
                    correction = "Dark subtracted"
                short = f"{exp} · {correction}"
            elif sample is not None:
                short = "No displayable signal"
            brief.append(f"{INSTRUMENTS[key].label}  {short}")
            labels.append(f"{INSTRUMENTS[key].label} · {detail}")
        if len(trace_times) == 2:
            elapsed_ns = abs(trace_times[0] - trace_times[1])
            delta = f"{elapsed_ns / 1000:g} µs" if 0 < elapsed_ns < 1_000_000 else f"{elapsed_ns / 1e9:.3f} s"
            labels.append(f"Time difference {delta}")
            brief.append(f"Δt {delta}")
        self.summary.setText("     |     ".join(brief))
        self.empty_overlay.set_visible(not grids)
        if any(samples.values()):
            self.empty_overlay.set_text("No displayable signal with these settings")
        elif self.archive is not None:
            self.empty_overlay.set_text("No recorded spectra available at this time")
        else:
            self.empty_overlay.set_text("Waiting for spectra from the instruments")
        self._overlay_cursor_axis = np.unique(np.concatenate(grids)) if grids else None
        if grids:
            lo, hi = min(x.min() for x in grids), max(x.max() for x in grids)
            pad = max(0.005 * (hi - lo), 0.5)
            self._overlay_xlimits = (lo - pad, hi + pad)
        else:
            self._overlay_xlimits = None
        if self.overlay_auto.isChecked():
            self._fit_overlay_x()
            ui.fit_spectrum_y(self.axis)
        elif self._overlay_full_hold:
            self._apply_overlay_full_scale()
        elif scale_changed:
            ui.fit_spectrum_y(self.axis, self.axis.get_xlim())
        source = "Nearest displayed slots" if self.archive is not None else "Latest scans"
        method = " · Each trace is divided by its own positive peak" if normalize else ""
        if local_peak:
            method += " within the selected wavelength band"
        gaps = " · Short masked gaps joined" if gaps_joined else ""
        self.overlay_status.setText("    |    ".join(labels) + f"\n{source} · Native wavelength grids{method}{gaps}")
        self.overlay_cursor.sync()
        self._overlay_cursor_text()
        self.canvas.draw_idle()

    def toggle_full(self):
        if self.isFullScreen():
            self.showMaximized() if self._full_from_maximized else self.showNormal()
            self._exit_full.setEnabled(False)
        else:
            self._full_from_maximized = self.isMaximized()
            self.showFullScreen()
            self._exit_full.setEnabled(True)

    def closeEvent(self, event):
        pages = [*self.windows.values(), *self.extra_previews.values()]
        if self._launching or any(page.engine.state in ("DARK", "LAMP") for page in pages):
            event.ignore()
            return
        if self._has_recorder() and not self.auto_confirm:
            Q.QMessageBox.information(self, APP_NAME, "Both background recorders keep running after this window closes.")
        self._timer.stop()
        for page in pages:
            page.close()
        if self._watchdog_holds:
            set_window_holds(False)
        event.accept()
