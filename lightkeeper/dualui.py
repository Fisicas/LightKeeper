"""Paired field station. Each instrument keeps its own preview, recorder and archive."""
from __future__ import annotations

import datetime as dt
import os
import sys
import time

import numpy as np
from PySide6 import QtCore, QtGui
from PySide6 import QtWidgets as Q

from . import APP_NAME, VERSION, theme, ui
from .devices import list_devices, paired_device_role, wavelength_digest
from .dual import INSTRUMENTS, DualRun, StreamPlan, active_dual_runs
from .icons import icon
from .procs import app_home, live_sessions, set_window_holds, watched_runs
from .schedule import estimates, following_day
from .storage import LOCAL_TZ, local_dt

SHARED_FIELDS = {
    "label_edit": ("textChanged", "text", "setText"),
    "out_edit": ("textChanged", "text", "setText"),
    "run_days": ("valueChanged", "value", "setValue"),
    "slot_spin": ("valueChanged", "value", "setValue"),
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
    roles = {paired_device_role(label) for identifier, label in choices if isinstance(identifier, str)}
    return all(key in roles for key in INSTRUMENTS), choices, error


def normalized_trace(wavelength, counts, valid):
    """Preserve native channel order, signs and gaps. Scale by the largest positive displayed count."""
    x = np.asarray(wavelength, dtype=float)
    y = np.asarray(counts, dtype=float)
    if x.shape != y.shape or x.ndim != 1:
        return (), ()
    good = np.asarray(valid, dtype=bool) & np.isfinite(y) & np.isfinite(x)
    if not good.any():
        return (), ()
    peak = np.max(y[good])
    if peak <= 0:
        return (), ()
    result = np.full_like(y, np.nan)
    result[good] = y[good] / peak
    return x, result


class DualWindow(Q.QMainWindow):
    def __init__(self, auto_confirm=False, progress=None, *, discovery=(), discovery_error=None):
        super().__init__()
        self.auto_confirm = auto_confirm
        self.settings = settings()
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
        self._overlay_extent = None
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
        self.pages = Q.QStackedWidget()
        outer.addWidget(self.pages, 1)
        self.windows = {}
        for key in INSTRUMENTS:
            location_saved = self.settings.contains(f"instruments/{key}/out_dir_location")
            page = ui.Window(auto_confirm=auto_confirm, progress=progress, workspace=self, stream_key=key)
            self.windows[key] = page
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
        self.tabs.addTab("Normalized overlay")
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
        layout.setContentsMargins(18, 14, 18, 12)
        controls = Q.QHBoxLayout()
        self.day = ui.Combo()
        self.day.setAccessibleName("Recorded paired day")
        self.day.currentIndexChanged.connect(self._load_day)
        self.day.hide()
        controls.addWidget(self.day)
        self.timeline = ui.JumpSlider(QtCore.Qt.Orientation.Horizontal)
        self.timeline.setAccessibleName("Recorded overlay time")
        self.timeline.valueChanged.connect(self._draw_overlay)
        self.timeline.hide()
        controls.addWidget(self.timeline, 1)
        controls.addStretch()
        self.colors = {}
        self.color_buttons = {}
        for key, instrument in INSTRUMENTS.items():
            stored = QtGui.QColor(self.settings.value(f"overlay/{key}_color", instrument.color))
            self.colors[key] = stored.name() if stored.isValid() else instrument.color
            button = Q.QPushButton(instrument.label + " color…")
            button.clicked.connect(lambda _checked=False, k=key: self._pick_color(k))
            controls.addWidget(button)
            self.color_buttons[key] = button
            self._show_color(key)
        reset = Q.QPushButton("Reset colors")
        reset.clicked.connect(self._reset_colors)
        controls.addWidget(reset)
        layout.addLayout(controls)
        self.canvas = ui.Canvas()
        self.axis = self.canvas.ax[0]
        self.axis.set_xlabel("Wavelength (nm)")
        self.axis.set_ylabel("Peak-normalized counts")
        self.axis.set_xlim(300, 1100)
        self.axis.set_ylim(-0.05, 1.05)
        self.lines = {}
        for key, instrument in INSTRUMENTS.items():
            self.lines[key], = self.axis.plot([], [], linewidth=1.35, color=self.colors[key], label=instrument.label)
        self.legend = self.axis.legend(loc="upper right", frameon=True)
        self.empty_overlay = self.axis.text(0.5, 0.53, "Waiting for spectra from the instruments",
                                             transform=self.axis.transAxes, ha="center", color=theme.TEXT2)
        layout.addWidget(ui.plot_toolbar(self.canvas, panel))
        layout.addWidget(self.canvas, 1)
        self.overlay_status = Q.QLabel()
        self.overlay_status.setWordWrap(True)
        self.overlay_status.setObjectName("secondary")
        layout.addWidget(self.overlay_status)
        self.pages.addWidget(panel)

    def _show_color(self, key):
        color = QtGui.QColor(self.colors[key])
        swatch = QtGui.QPixmap(14, 14)
        swatch.fill(color)
        self.color_buttons[key].setIcon(QtGui.QIcon(swatch))

    def _pick_color(self, key):
        chosen = Q.QColorDialog.getColor(QtGui.QColor(self.colors[key]), self, f"{INSTRUMENTS[key].label} curve color")
        if chosen.isValid():
            self._set_color(key, chosen.name())

    def _reset_colors(self):
        for key, instrument in INSTRUMENTS.items():
            self._set_color(key, instrument.color)

    def _set_color(self, key, color):
        self.colors[key] = color
        self.settings.setValue(f"overlay/{key}_color", color)
        self._show_color(key)
        self.lines[key].set_color(color)
        self.legend.get_lines()[list(INSTRUMENTS).index(key)].set_color(color)
        self.canvas.draw_idle()

    def _select_page(self, index):
        self.pages.setCurrentIndex(index)
        if index < len(self.windows):
            self._shared_source = list(self.windows)[index]
        else:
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
        self._timer.start()
        self._tick()

    def session_matches(self, key, session):
        if session.get("dual_stream") != key:
            return False
        return self.pair is None or (session.get("dual_run_id") == self.pair.run_id
                                     and session.get("serial") == self.pair.streams[key].serial)

    def _has_preview(self):
        return any(page.engine.state != "DISCONNECTED" or page._pending_connect for page in self.windows.values())

    def _has_recorder(self):
        return any(page.link or page._expect_attach for page in self.windows.values())

    def refresh_devices(self, supplied=None, error=None):
        if self._launching or self.archive is not None or self._has_recorder() or live_sessions() or watched_runs():
            self.statusBar().showMessage("Device refresh is available when both recorders are idle.", 8000)
            return
        roles = tuple(key for key, page in self.windows.items()
                      if page.engine.state == "DISCONNECTED" and not page._pending_connect)
        if not roles:
            return
        self._next_discovery = time.monotonic() + 8
        choices, diagnostic = list_devices(True, paired=True, roles=roles) if supplied is None else (supplied, error)
        for key in roles:
            page = self.windows[key]
            current = page.dev_combo.currentData()
            page.dev_combo.clear()
            for identifier, label in choices:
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
        return (not self._launching and self.archive is None and not self._has_recorder()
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
                            f"{'pre-run darks' if plan.pre_darks else 'no pre-run darks'}, "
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
        self.day.show()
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
        self._overlay_extent = None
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
        self.day.hide()
        self.timeline.hide()
        self.close_archive_action.setEnabled(False)
        for page in self.windows.values():
            page._close_recorded_run()
        self._overlay_signature = None
        self._overlay_extent = None

    def _archived_sample(self, key, page):
        if page.viewing is None or key not in self.archive_times:
            return None
        spectra = page.viewing["spectra"]
        if not spectra:
            return None
        times = self.archive_times[key]
        target = self._target_time + self.timeline.value() / 10
        index = int(np.argmin(np.abs(times - target)))
        cadence = self.archive.streams[key].plan.slot_s * page.viewing["stride"]
        if abs(times[index] - target) > max(1.0, cadence):
            return None
        when, _, raw = spectra[index]
        return when, page.viewing["wl"], raw, page._spectrum_mask(len(raw), page.viewing["valid"], recorded=True)

    def _live_sample(self, page):
        if page.state not in ("IDLE", "PREVIEW", "RECORDING", "BURST") or page.latest is None or page.latest_t is None:
            return None
        return local_dt(page.latest_t), page._x(), page.latest, page._spectrum_mask(len(page.latest), page.valid)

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
        samples = {key: (self._archived_sample(key, page) if self.archive is not None else self._live_sample(page))
                   for key, page in self.windows.items()}
        signature = (id(self.archive), self.timeline.value(), self.day.currentData(),
                     *(None if sample is None else (sample[0], id(sample[1]), hash(sample[3].tobytes()))
                       for sample in samples.values()))
        if signature == self._overlay_signature:
            return
        self._overlay_signature = signature
        trace_times = []
        labels = []
        extents = {}
        for key, sample in samples.items():
            if sample is None:
                x, y = (), ()
                detail = "no spectrum at this time" if self.archive is not None else "no current spectrum"
            else:
                stamp, x, raw, valid = sample
                x, y = normalized_trace(x, raw, valid)
                detail = stamp.strftime("%H:%M:%S.%f")[:-3] + " " + stamp.strftime("%Z")
                if len(y):
                    trace_times.append(stamp.timestamp())
                    extents[key] = (float(np.nanmin(x)), float(np.nanmax(x)))
                else:
                    detail += " · no positive peak"
            self.lines[key].set_data(x, y)
            labels.append(f"{INSTRUMENTS[key].label} · {detail}")
        if len(trace_times) == 2:
            labels.append(f"Time difference {abs(trace_times[0] - trace_times[1]):.3f} s")
        self.empty_overlay.set_visible(not extents)
        self.empty_overlay.set_text("No recorded spectra available at this time" if self.archive is not None else
                                    "Waiting for spectra from the instruments")
        if extents and extents != self._overlay_extent:
            self._overlay_extent = extents
            self.axis.relim()
            self.axis.autoscale(enable=True)
            lo, hi = self.axis.get_ylim()
            self.axis.set_ylim(min(lo, -0.02), max(hi, 1.03))
        source = "Nearest displayed slots" if self.archive is not None else "Latest scans"
        method = f"{source} · Each trace is divided by its own positive peak on its native wavelength grid."
        self.overlay_status.setText("    |    ".join(labels) + "\n" + method)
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
        if self._launching or any(page.engine.state in ("DARK", "LAMP") for page in self.windows.values()):
            event.ignore()
            return
        if self._has_recorder() and not self.auto_confirm:
            Q.QMessageBox.information(self, APP_NAME, "Both background recorders keep running after this window closes.")
        self._timer.stop()
        for page in self.windows.values():
            page.close()
        if self._watchdog_holds:
            set_window_holds(False)
        event.accept()
