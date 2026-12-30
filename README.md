<p align="center">
  <img src="docs/images/social-preview.png" alt="LightKeeper: the lighthouse icon and wordmark over a daylight spectrum recorded at a forest edge" width="760">
</p>

<p align="center">
  <b>Unattended time-resolved spectroscopy with Ocean Insight spectrometers on Windows and Linux.</b>
</p>

LightKeeper records a raw spectrum on a fixed time grid, every second, from before dawn to after dusk. Covered detector
dark sets can bracket a run at each planned integration time. The recorder can also archive the open-port spectrum near
midnight. Fast bursts store every scan at scheduled times. Closing the window leaves the recorder running.
It is the sibling of [GammaKeeper](https://github.com/Fisicas/GammaKeeper), with the
same rules and look, but for optical spectra (ultraviolet to near-infrared) instead of gamma-ray spectra. The trace behind the logo is real: daylight through a diffuser
at a forest edge, with the vegetation red edge near 700 nm and both branches of the O₂ A-band at 760 nm, at the detector's full resolution.

## Color by wavelength

The Maya2000 Pro and USB650 live scans now default to a continuous wavelength gradient. Choose
**Display → Trace color** to switch to a uniform color. In **Combined spectrum**, right-click either
legend entry to change its color, hide it, or show it alone. The combined view starts with two solid colors.

![Combined simulator plot with the Maya2000 Pro curve colored by wavelength and the USB650 curve in yellow](docs/images/simulator-wavelength-colors.png)

*Built-in simulator, raw counts, 345–855 nm view. Maya2000 Pro at 20 ms and USB650 at 100 ms.
The gradient spans 380–780 nm. Gray continues the curve outside that band. No peak normalization or dark subtraction.*

## What it does

- **Raw data on a fixed grid.** Each slot (default 1 s) stores the per-pixel mean and standard deviation of every scan
  in that slot, plus the exposure, saturation and timing. Files are HDF5 and rotate hourly. Nothing is dark-subtracted,
  smoothed or resampled.
- **Fixed exposure by default.** Fresh run setups start at 50 ms with saturation backoff in 10 ms steps down to 10 ms.
  Automatic exposure uses a ladder of integration times. Restored setups retain their settings.
- **Dark sets you can trust.** Before and after the run, LightKeeper records darks at every integration time the run
  can use: the fixed time (or the whole ladder), the burst time, and a second long time for the dark-drift model.
  Each dark set also lists the detector's hot and cold pixels, which the display hides; the raw data keep them.
- **Sun-event scheduling.** Start and stop can be tied to astronomical, nautical or civil dawn and dusk, or to sunrise
  and sunset, each with an offset. The NOAA/Meeus solar position is used. Times are fixed when you press Start, and
  daylight-saving changes during a run are handled.
- **Fast bursts.** At scheduled times, every scan is stored at a short integration time. At the slot's own time the 1 s record
  goes on through the burst with no gap, and **Save every frame** keeps every spectrum of a run. Bursts that would be too dim
  to be useful are skipped and logged.
- **Survives the real world.**
  - A supervisor restarts a crashed recorder and resumes the run as a new segment.
  - A watchdog resumes the run if the recorder and supervisor die together.
  - USB faults reopen the spectrometer by serial number.
  - Run-scoped recovery uses Task Scheduler on Windows and a systemd user timer on supported Linux desktops.
  - Closing the window never stops a run.
- **Honest timing.** All stored times are UTC nanoseconds. An SNTP clock check runs at Start, hourly and at Stop, and the
  offset is saved with the data.
- **Wavelength calibration.** Fit the axis from emission-line lamps (Hg-Ar, Ne, Ar, Kr, Xe, He, H, Cd, Zn and more)
  against bundled NIST ASD line lists. The device EEPROM is never changed.
- **Temperature, where the hardware has it.** Spectrometers with a readable detector thermistor log a temperature with
  every slot. The Maya2000 Pro has none, and the run says so.
- **A summary of every run.** `run_summary.json` lists integration changes, bursts, dark agreement, usable light and
  clock offsets, and the Start dialog runs a pre-flight checklist. The run folder also gets raw-count and log-count-rate
  spectrograms and a run overview with intensity, ratios, exposure, saturation, and gaps at close.
- **Setup metadata.** The fiber, diffuser, view azimuth and elevation, window state, site altitude and a setup photo are
  stored with each run.

<p align="center">
  <img src="docs/images/screenshot-paired-field-run.png" alt="LightKeeper's Combined spectrum tab showing peak-normalized, dark-subtracted spectra from the December 7 paired run. Green is the Maya2000 Pro forest view and yellow is the USB650 sky view." width="100%">
</p>
<p align="center">
  <img src="docs/images/screenshot-paired-maya.png" alt="Maya2000 Pro raw-count waterfall of six minutes of forest daylight" width="49%">
  <img src="docs/images/screenshot-paired-usb650.png" alt="USB650 raw-count waterfall of six minutes of sky daylight" width="49%">
</p>

The combined spectrum shows unsaturated forest and sky slots from the December 7, 2026 paired run. The slot midpoints
are 26.20 µs apart. Each trace has its own 50 ms covered dark subtracted and is scaled to its own positive peak.
The waterfalls show six minutes of recorded counts from December 4.
[Screenshot provenance](docs/images/paired-screenshot-provenance.md)

## Supported spectrometers

LightKeeper can record a **Maya2000 Pro** and a **USB650** concurrently. With both connected on startup, LightKeeper opens
the dual-spectrometer workspace automatically. Each instrument has its own setup, fiber metadata, live view, and recorder.
The single-spectrometer workspace supports OceanDirect and SeaBreeze for compatible Ocean spectrometers.

- **SeaBreeze on Windows:** the Windows installer includes SeaBreeze, libusb, and the USB drivers for the two paired models.
  Saturation and exposure thresholds scale to each detector's count range.

- **OceanView:** this is Ocean Insight's own acquisition software, and LightKeeper does not need it. Close OceanView
  before starting LightKeeper, because only one program can hold a USB spectrometer.
- **Not supported:** network-attached devices and spectrometers from other makers.
- **Simulator:** use the two built-in synthetic spectrometers to try the paired workflow without hardware.

## Recording with two spectrometers

1. Connect both devices, attach the recording drive, and open LightKeeper. The Maya2000 Pro and USB650 tabs each contain
   the device's setup and plots. To open these tabs without hardware, use **More → Dual-spectrometer workspace…**.
2. Choose **Save in** on the recording drive. Set the shared label, site, schedule, and slot length on either tab.
   Set the fiber ID and geometry, integration, corrections, and dark settings on each instrument tab.
3. Click **Start both…**. Follow each tab's cover and uncover prompts. The instruments collect concurrently on their
   own time grids derived from the shared slot cadence. The app records host timestamps and does not hardware-trigger the devices.
4. Select **Combined spectrum** to compare both spectra. **Peak normalize** divides each trace by its own largest positive
   displayed value. Turn it off to compare counts or choose **Display → Counts per second**. **Subtract matched darks**
   uses each instrument's own dark at the selected spectrum's integration time. The status reports whether a match was
   available for each trace. Each trace uses its own wavelength grid.
5. Click **Stop both** and complete any post-run darks. Wait for both recorders to finish and eject the drive in Windows.
   To review the same run from another computer, choose **Paired runs → Open recorded pair…** and select `dual_run.json`.
   The manifest uses relative folders for `maya` and `usb650`. Their raw HDF5 spectra and per-day files remain separate.
   The archived overlay selects nearby displayed slots by timestamp and reports the time difference when both are available.

Use **Fit y**, **Fit X/Y**, **Full scale**, or **Cursor** on the shared plot. The mouse wheel zooms y, Shift+wheel zooms x,
and Ctrl+wheel zooms both. **Display** also contains the logarithmic scale, detector channel controls, trace colors, and
calibrated wavelength axes when available in the live view. Maya is green and USB650 is yellow by default. The standard
view omits detector padding and joins the neighboring measured points across up to three flagged hot or cold pixels.

The paired workspace uses SeaBreeze for both instruments. The Maya wavelength grid and detector count scale can differ
from an OceanDirect run. Resume uses the stored backend and detector axis to protect each existing run.

## Backgrounds and repeat saves

LightKeeper searches standalone and paired runs under **Save in** for each serial, detector configuration, native wavelength axis and exact integration time. It uses the most recently completed compatible covered or open-port night set for each exposure. Outdoor light can contribute to night spectra. Check the age and conditions in `inherited_dark.json` before interpreting differences. New measurements can use a fresh covered set instead.

HDF5 keeps raw detector counts in `blocks/mean` and `burst/spectrum`. The corresponding `mean_corrected` and `spectrum_corrected` arrays contain raw minus the matched mean background at acquisition time, in counts. Missing matches have `background_matched=0` and NaN corrected values. No interpolation, masking or time normalization is applied to these arrays. Saving both increases storage, particularly with **Save every frame**.

In live view or during ordinary recording, choose **Repeat save…** on each instrument tab. Each active series shows the number of distinct scans saved, percent complete and estimated time remaining. During a run, the series uses individual scans already sent to the display and pauses during bursts and darks. Keep the window open for the series. Repeat Save checks free space before every export and enforces the minimum interval using scan timestamps. An export failure stays visible on the instrument progress row until dismissed or restarted. Additional detected Maya2000 Pro and USB650 units have live preview tabs. Disconnect additional previews before launching or resuming a scheduled pair. The combined plot and paired recorder use the two primary instruments.

Single and repeated saves retain the selected display processing in the main DPT. The JSON links to full-channel raw and, when available, background-subtracted DPT files in `counts/`. Both use the selected wavelength axis in nm and counts without pixel bridging or rate conversion. A matched live dark takes priority over archive reuse.

## Quick start

On a 64-bit Intel or AMD PC running Windows 10 or 11, download `LightKeeper-0.7.1-Windows-x64-Setup.exe` and double-click it.
Setup includes the private Python runtime and USB drivers for the Maya2000 Pro and USB650.
[Latest GitHub release](https://github.com/Fisicas/LightKeeper/releases/latest)
See [Windows setup](docs/windows.md) or the [Ubuntu setup and USB instructions](docs/linux.md).

1. **Launch.** Open **LightKeeper** from the Start menu on Windows.
   Launching it again restores and brings forward the existing window, including any open question. Only one window opens per
   settings home (`LIGHTKEEPER_HOME`, or the default local app-data folder); background recording continues independently.
2. **Live view.** Connect, start the live view, aim the fiber and check the exposure.
3. **Plan.** Enter the label, site, daily start and stop, and **Number of days**. Check the **Schedule** tab. A series writes a dated folder and numbered spectra files for each day, beginning with `day_01` for a new label.
4. **Start run…** New setups default to **Now** and **Reuse previous backgrounds**. Check the stop time, especially after dusk. Select a clock time or a sun event to schedule a later start. Clear reuse for fresh pre-run darks, then follow the cover and uncover prompts. Explicitly loading a setup restores its schedule.
5. **Midnight spectra.** Select **After** and **Collect a midnight spectrum**. If the post-run dark is deferred, the recorder offers 600 seconds to choose a covered dark. Choose Yes, remove the fiber, cap the spectrometer opening and confirm when ready. If you decline or the timer expires, leave the fiber connected. The next day uses the open-port night background, including any outdoor light. If capture fails, LightKeeper retains the last compatible background in this series. Subtraction defaults on in the individual and combined views. Raw scans stay unchanged.
6. **Later covered darks.** Use the dark control during acquisition, or open **More → Add covered dark to a finished run…** and select the day's folder.

| Setting | Environment variable | Default |
|---|---|---|
| Run folder | `LIGHTKEEPER_DATA_ROOT` | `Documents\LightKeeper Runs` |
| Site (lat, lon) | `LIGHTKEEPER_SITE`, for example `51.48,-0.0` | 0, 0. Set this before scheduling on sun events. |
| Time zone for names and schedules | `LIGHTKEEPER_TZ`, an IANA name | `America/New_York` |
| Python for a source checkout | `LIGHTKEEPER_PYTHON` | first `pythonw.exe` on PATH |
| Open the spectrometer on start | `LIGHTKEEPER_AUTOCONNECT` (`0` = off) | on |

The window remembers the last run folder and site you used. Windows drive identity lets it find the folder after a drive letter changes.

Install a new Windows build after finishing any open runs and closing the window. For a source checkout, use
`Launch_LightKeeper.cmd` with Python 3.12 and the required dependencies.

## Documentation

| Document | Contents |
|---|---|
| [Manual](docs/manual.md) | window, run sequence, file format, calibration, sun scheduling, background recorder and resume |
| [Windows setup](docs/windows.md) | installation, USB drivers, and Windows build instructions |
| [Linux setup](docs/linux.md) | Ubuntu dependencies, USB backends, launcher and recovery |
| [Changelog](CHANGELOG.md) | release notes |
| [Third-party notices](THIRD_PARTY.md) | OceanDirect SDK, NIST ASD data |

## Tests

```bash
python -X utf8 -m unittest discover -s tests -v
```

The tests run against the simulator:
- a full run;
- resume after a kill and after an interruption;
- burst skipping;
- the reconnect race that once stopped an armed run;
- calibration recovery;
- the clock check, with a mocked socket;
- the 2026 daylight-saving change.

The GUI checks (`tests/gui_recorder_smoke.py`, `tests/gui_schedule_running.py`, `tests/gui_save_spectrum.py`, `tests/gui_time_range.py`, `tests/gui_preflight.py`, `tests/gui_watchdog.py`) are scripts that run off-screen with
`QT_QPA_PLATFORM=offscreen`. `python -X utf8 tools/make_social.py` rebuilds the social preview, the icon and `LightKeeper.ico`.

## Status

LightKeeper is pre-1.0. It has recorded field runs on a Maya2000 Pro. Some parts are tested only with the
simulator:
- hand-off of the device between the window and the recorder;
- reopening after a USB fault;
- resume after a Windows restart.

## License

Licensed under the [MIT License](LICENSE). LightKeeper is independent community software, not affiliated with or
endorsed by Ocean Insight. The OceanDirect SDK is not included and is installed separately under Ocean Insight's terms.
