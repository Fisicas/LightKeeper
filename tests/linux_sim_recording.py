"""Run LightKeeper's GUI and real background recorder with a synthetic spectrometer.

Use the Ubuntu environment Python and pass a local directory for retained evidence.
Each invocation makes a fresh profile, recording directory, and verification report.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import h5py
import numpy as np


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def wait_for(app, condition, timeout, description):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return
        time.sleep(0.02)
    raise TimeoutError(description)


def verify_run(run_dir, expected_wavelengths):
    metadata = read_json(run_dir / "run_metadata.json")
    state = read_json(run_dir / "run_state.json")
    summary = read_json(run_dir / "run_summary.json")
    require(state["status"] == "closed", f"Unexpected final run state {state['status']}")
    require(metadata["format_version"] == 2, "Unexpected LightKeeper format version")
    require(metadata["device"]["serial"] == "SIM0001", "Recording did not use the simulator")
    require(metadata["device"]["model"] == "Simulator", "Unexpected device model")
    require(metadata["finalize_reason"] == "post-run darks recorded", "Run closed without the post-run dark set")

    files = sorted(run_dir.glob("spectra_*.h5"))
    require(bool(files), "Run contains no HDF5 files")
    times = {"blocks": [], "dark_scans": [], "burst": []}
    dark_times = {"pre": [], "post": []}
    dark_exposures = {"pre": set(), "post": set()}
    burst_ids = set()
    for path in files:
        with h5py.File(path, "r") as hdf:
            require(hdf.attrs["format_version"] == 2, f"Wrong format in {path.name}")
            np.testing.assert_array_equal(hdf["wavelength_nm_device"][:], expected_wavelengths)
            for table, field in (("blocks", "mean"), ("dark_scans", "spectrum"), ("burst", "spectrum")):
                if table not in hdf:
                    continue
                group = hdf[table]
                utc_ns = group["t_wall_ns"][:]
                integration_us = group["int_us"][:]
                require(utc_ns.dtype.kind == "i" and utc_ns.dtype.itemsize == 8,
                        f"{path.name}/{table} timestamps must be signed 64-bit UTC ns")
                for column in group.values():
                    require(column.shape[0] == len(utc_ns), f"{path.name}/{table} has unequal column lengths")
                spectra = group[field][:]
                require(spectra.shape == (len(utc_ns), len(expected_wavelengths)) and spectra.dtype == np.float32,
                        f"{path.name}/{table} has unexpected raw spectrum shape or dtype")
                require(np.isfinite(spectra).all(), f"{path.name}/{table} contains nonfinite spectra")
                times[table].extend(utc_ns.tolist())
                if table == "blocks":
                    require(np.all(integration_us == 50_000), "Unexpected slot integration time")
                    require(np.all(group["n_scans"][:] > 0), "A stored slot has no scans")
                    require(np.all(group["t_start_wall_ns"][:] <= utc_ns) and np.all(utc_ns <= group["t_end_wall_ns"][:]),
                            "A slot timestamp falls outside its recorded UTC interval")
                    require(np.isfinite(group["sd"][:]).all(), "Slot standard deviations are missing or nonfinite")
                elif table == "burst":
                    require(np.all(integration_us == 20_000), "Unexpected burst integration time")
                    burst_ids.update(group["burst_id"][:].tolist())
                else:
                    labels = group["label"].asstr()[:]
                    require(set(labels) <= {"pre", "post"}, "Unexpected dark scan labels")
                    for label in dark_times:
                        matches = labels == label
                        dark_times[label].extend(utc_ns[matches].tolist())
                        dark_exposures[label].update(integration_us[matches].tolist())

    require(len(times["blocks"]) >= 6, "Fewer than six simulated slots recorded")
    require(len(times["burst"]) > 10 and len(burst_ids) == 1, "Expected one burst with raw frames")
    require(all(dark_times.values()), "Recording lacks pre-run or post-run dark scans")
    for table, timestamps in times.items():
        require(np.all(np.diff(np.sort(np.asarray(timestamps, dtype=np.int64))) > 0), f"{table} has duplicate timestamps")
    require(max(dark_times["pre"]) < min(times["blocks"]) and max(times["blocks"]) < min(dark_times["post"]),
            "Dark scans do not bracket the recorded slots")
    require(max(dark_times["pre"]) < min(times["burst"]) and max(times["burst"]) < min(dark_times["post"]),
            "Dark scans do not bracket the raw burst scans")
    require(all({20_000, 50_000} <= exposures for exposures in dark_exposures.values()),
            "Both dark sets must cover the fixed and burst integration times")
    counts = {table: len(timestamps) for table, timestamps in times.items()}
    require(metadata["rows"] == counts and counts["blocks"] == summary["slots"]["recorded"],
            "Recorded row totals disagree with metadata or the summary")

    with (run_dir / "events.csv").open(encoding="utf-8", newline="") as stream:
        events = {row["event"] for row in csv.DictReader(stream)}
    require({"recording_start", "burst_end", "run_closed"} <= events, "Missing acquisition events")
    figures = [run_dir / name for name in (
        "spectrogram_raw_counts.png", "spectrogram_log10_counts_per_s.png", "run_qc_overview.png",
    )]
    require(all(path.is_file() and path.stat().st_size > 0 for path in figures), "A final figure was not generated")

    return {
        "run_dir": str(run_dir),
        "app": metadata["app"],
        "recorded_platform": metadata["platform"],
        "detector_channels": len(expected_wavelengths),
        "wavelength_range_nm": [float(expected_wavelengths[0]), float(expected_wavelengths[-1])],
        "row_counts": counts,
        "dark_counts": {label: len(values) for label, values in dark_times.items()},
        "dark_exposures_us": {label: sorted(values) for label, values in dark_exposures.items()},
        "first_slot_utc_ns": min(times["blocks"]),
        "last_slot_utc_ns": max(times["blocks"]),
        "hdf5_files": [path.name for path in files],
        "figures": [path.name for path in figures],
    }


def record(evidence_dir):
    os.environ.update(
        QT_QPA_PLATFORM="offscreen",
        LIGHTKEEPER_HOME=str(evidence_dir / "profile"),
        LIGHTKEEPER_DATA_ROOT=str(evidence_dir / "runs"),
        LIGHTKEEPER_SIMULATOR_ONLY="1",
        LIGHTKEEPER_AUTOCONNECT="0",
        LIGHTKEEPER_NO_INSTALL="1",
        LIGHTKEEPER_PYTHON=sys.executable,
        LIGHTKEEPER_WATCHDOG="0",
        LIGHTKEEPER_TZ="UTC",
    )
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    from PySide6.QtCore import QDate, QDateTime, QTime

    from lightkeeper import ui
    from lightkeeper.devices import SIM_ID
    from lightkeeper.procs import live_sessions, spawn_detached
    from lightkeeper.splash import start

    supervisors = []

    def capture_supervisor(*args, **kwargs):
        process = spawn_detached(*args, **kwargs)
        supervisors.append(process)
        return process

    app, window, _ = start([sys.argv[0], "--auto-confirm"], use_splash=False)
    window.resize(1440, 900)
    try:
        require(window.dev_combo.count() == 1 and window.dev_combo.currentData() == SIM_ID,
                "Simulator-only profile exposed a different or additional device")
        window.btn_connect.click()
        wait_for(app, lambda: window.state == "IDLE", 15, "Simulator did not connect")
        require(window.info.get("serial") == "SIM0001", "GUI connected to an unexpected device")
        expected_wavelengths = np.asarray(window.wl_dev).copy()
        require(expected_wavelengths.shape == (2068,), "Unexpected simulator wavelength axis size")

        window.label_edit.setText("ubuntu_simulator_acceptance")
        window.start_mode.setCurrentIndex(0)
        window.stop_mode.setCurrentIndex(0)
        window.run_exp.setCurrentIndex(0)
        window.run_int.setValue(50)
        window.slot_spin.setValue(1)
        window.backoff_step.setValue(0)
        window.dark_s.setValue(0.2)
        window.long_dark.setValue(100)
        window.cb_pre.setChecked(True)
        window.cb_post.setChecked(True)
        window.cb_sd.setChecked(True)
        window.cb_all.setChecked(False)
        window.cb_weather.setChecked(False)
        window.cb_logon.setChecked(False)
        window.burst_every.setValue(60)
        window.burst_s.setValue(2)
        window.burst_int.setValue(20)
        window.burst_min.setValue(-100000)
        # The real plan accepts fractional minutes. Extra widget precision makes the short
        # smoke run independent of where the clock currently is within the hour.
        window.burst_off.setDecimals(4)
        now = dt.datetime.now(dt.timezone.utc)
        burst = now + dt.timedelta(seconds=22)
        window.burst_off.setValue(burst.minute + burst.second / 60)
        stop = burst + dt.timedelta(seconds=9)
        window.stop_edit.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        window.stop_edit.setDateTime(QDateTime(QDate(stop.year, stop.month, stop.day), QTime(stop.hour, stop.minute, stop.second)))
        require(window.btn_start.isEnabled(), "GUI Start run action is disabled")
        with patch.object(ui, "spawn_detached", side_effect=capture_supervisor):
            window.btn_start.click()
        require(len(supervisors) == 1, "GUI did not start exactly one supervisor")
        wait_for(app, lambda: window.link is not None, 16, "GUI did not attach to the background recorder")
        pid = window.link.pid
        require(pid is not None and int(pid) != os.getpid(), "Recording did not use a separate recorder process")
        wait_for(app, lambda: window.state in {"RECORDING", "BURST"} and bool(window.slots), 22,
                 "No simulated recording slots reached the GUI")
        require(window.grab().save(str(evidence_dir / "simulator_recording.png")), "Could not save recording screenshot")
        wait_for(app, lambda: window._closed_run, 55, "Run did not close with its post-run darks")
        wait_for(app, lambda: window.link is None and not live_sessions(), 15,
                 "Background recorder did not detach after the run closed")
        require(supervisors[0].wait(timeout=10) == 0, "Supervisor did not exit successfully")

        run_dir = Path(window.run_dir)
        require(run_dir.resolve().parent == (evidence_dir / "runs").resolve(), "Run escaped its isolated destination")
        return verify_run(run_dir, expected_wavelengths)
    finally:
        if window.link is not None and not window._closed_run:
            window._cmd("interrupt")
            try:
                wait_for(app, lambda: not live_sessions(), 15, "Failed test recorder did not exit after interrupt")
            except TimeoutError as exc:
                print(f"{exc}. See recorder logs in {evidence_dir / 'profile' / 'logs'}.", file=sys.stderr)
        for process in supervisors:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # Only this test's detached POSIX session, including its recorder, is signalled.
                if os.name == "posix":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
                process.wait(timeout=5)
        window.close()
        app.quit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", required=True, type=Path, help="Parent of the new isolated evidence directory")
    args = parser.parse_args()
    args.evidence_dir.mkdir(parents=True, exist_ok=True)
    evidence_dir = Path(tempfile.mkdtemp(prefix="simulator_", dir=args.evidence_dir.resolve()))
    print(f"Simulator evidence directory {evidence_dir}", flush=True)
    report = {"platform": platform.platform(), "python": platform.python_version()}
    try:
        report.update(status="passed", **record(evidence_dir))
    except Exception as exc:
        report.update(status="failed", error=repr(exc))
        raise
    finally:
        (evidence_dir / "simulator_verification.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2), flush=True)


if __name__ == "__main__":
    main()
