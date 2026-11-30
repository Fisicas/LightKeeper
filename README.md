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

## What it does

- **Raw data on a fixed grid.** Each slot (default 1 s) stores the per-pixel mean and standard deviation of every scan
  in that slot, plus the exposure, saturation and timing. Files are HDF5 and rotate hourly. Nothing is dark-subtracted,
  smoothed or resampled.
- **Fixed exposure by default.** A run records at one integration time (500 ms) unless you choose automatic exposure,
  which moves along a ladder of integration times.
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
  <img src="docs/images/screenshot-spectrum.png" alt="Spectrum tab during a recording: the live daylight scan, the wavelength-colour strip and the recent slots" width="100%">
</p>
<p align="center">
  <img src="docs/images/screenshot-waterfall.png" alt="Waterfall tab: spectral shape over one recorded day, trimmed automatically to usable daylight" width="49%">
  <img src="docs/images/screenshot-schedule.png" alt="Schedule tab: solar elevation, dark sets, recording window and burst times for a run from nautical dawn to nautical dusk, shown for an example site" width="49%">
</p>

## Supported spectrometers

LightKeeper finds Ocean spectrometers on USB through two backends. It tries Ocean Insight's **OceanDirect SDK** first. Then
**seabreeze** adds the legacy models OceanDirect does not open, such as the **USB650**. It has been run on a **Maya2000 Pro**
(OceanDirect) and a **USB650** (seabreeze). Other models should work, but are untested; please open an issue with what you try.
If more than one is attached, it opens the one used last; pick another in the Spectrometer list to switch.

- **seabreeze on Windows:** if it is not installed, the window installs it once into `%LOCALAPPDATA%\LightKeeper\deps`, leaving the Python
  environment unchanged. This needs internet access the first time. Saturation and exposure thresholds scale to each
  detector's range: 60,000 counts on 16-bit, 3,749 on the 12-bit USB650.

- **OceanView:** this is Ocean Insight's own acquisition software, and LightKeeper does not need it. Close OceanView
  before starting LightKeeper, because only one program can hold a USB spectrometer.
- **Not supported:** network-attached devices and spectrometers from other makers.
- **Simulator:** a built-in synthetic spectrometer lets you try the whole workflow without hardware.

## Quick start

For Linux, follow the [Ubuntu setup and USB instructions](docs/linux.md). On Windows you need the following.

- Windows 10 or 11;
- Python 3.12 with PySide6, NumPy, SciPy, Matplotlib and h5py;
- the [OceanDirect SDK](https://www.oceaninsight.com/) installed at its default location, or wherever
  `OCEANDIRECT_HOME` points (for OceanDirect models such as the Maya2000 Pro; a USB650 needs only the Windows USB driver
  OceanView installs, plus seabreeze, which LightKeeper installs itself).

1. **Launch.** Double-click `Launch_LightKeeper.cmd`. It uses `LIGHTKEEPER_PYTHON`, or else the first `pythonw.exe` on PATH.
   For a Start menu or desktop shortcut, `LightKeeper.ico` in the same folder is the app's icon.
   Launching it again restores and brings forward the existing window, including any open question. Only one window opens per
   settings home (`LIGHTKEEPER_HOME`, or the default local app-data folder); background recording continues independently.
2. **Live view.** Connect, start the live view, aim the fiber and check the exposure.
3. **Plan.** Enter the label, site, daily start and stop, and **Number of days**. Check the **Schedule** tab. A series writes a dated folder and numbered spectra files for each day, beginning with `day_01` for a new label.
4. **Start run…** Cover the input for the pre-run dark set. Uncover it when asked, then press **Continue**. The run
   waits in STANDBY until the start time.
5. **Midnight spectra.** Select **After** and **Collect a midnight spectrum**. If the post-run dark is deferred, the recorder offers 600 seconds to choose a covered dark. Choose Yes, remove the fiber, cap the spectrometer opening and confirm when ready. If you decline or the timer expires, leave the fiber connected. The recorder saves the raw open-port measurements for later analysis. Only covered darks can be used for subtraction.
6. **Later covered darks.** Use the dark control during acquisition, or open **More → Add covered dark to a finished run…** and select the day's folder.

| Setting | Environment variable | Default |
|---|---|---|
| Run folder | `LIGHTKEEPER_DATA_ROOT` | `Documents\LightKeeper Runs` |
| Site (lat, lon) | `LIGHTKEEPER_SITE`, for example `51.48,-0.0` | 0, 0. Set this before scheduling on sun events. |
| Time zone for names and schedules | `LIGHTKEEPER_TZ`, an IANA name | `America/New_York` |
| Python | `LIGHTKEEPER_PYTHON` | first `pythonw.exe` on PATH |
| Open the spectrometer on start | `LIGHTKEEPER_AUTOCONNECT` (`0` = off) | on |

The window remembers the last run folder and site you used. Windows drive identity lets it find the folder after a drive letter changes.

If your Start menu shortcut uses an update wrapper, it can fast-forward the installed Git checkout before opening LightKeeper.
Close any idle window before reopening it so the new version starts. `Launch_LightKeeper.cmd` opens the files in its own folder.
For a direct Git checkout that follows `origin/main`, run `git pull --ff-only` while LightKeeper and its recorder are idle.

## Documentation

| Document | Contents |
|---|---|
| [Manual](docs/manual.md) | window, run sequence, file format, calibration, sun scheduling, background recorder and resume |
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
