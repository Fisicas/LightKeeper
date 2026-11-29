"""Acquire a covered reference for a completed day in a separate HDF5 file."""
from __future__ import annotations

import json
import tempfile
from contextlib import ExitStack
from pathlib import Path

import h5py
import numpy as np

from . import VERSION
from .schedule import dark_scan_count
from .storage import iso_local, wall_ns


def capture_plan(folder, current, wavelengths):
    folder = Path(folder)
    state = json.loads((folder / "run_state.json").read_text(encoding="utf-8"))
    if state.get("status") != "closed":
        raise ValueError("Select a finished run. Use the run's dark button for an open run.")
    meta = json.loads((folder / "run_metadata.json").read_text(encoding="utf-8"))
    recorded = meta["device"]
    if not recorded.get("serial") or recorded["serial"] != current["serial"]:
        raise ValueError(f"This run requires spectrometer {recorded.get('serial')}, connected: {current['serial']}.")
    for key in ("electric_dark_correction", "nonlinearity_correction"):
        if key not in recorded or recorded[key] != current.get(key):
            raise ValueError(f"Use the run's original {key} setting ({recorded.get(key)}) and reconnect.")
    example = next((p for p in sorted(folder.glob("spectra_*.h5")) if not p.name.startswith("spectra_late_")), None)
    if example is None:
        raise ValueError("No original spectra found to verify the wavelength axis.")
    with h5py.File(example, "r") as data:
        if not np.array_equal(data["wavelength_nm_device"][:], wavelengths):
            raise ValueError("The detector wavelength axis differs from the original run.")
    times = sorted(set(map(int, meta.get("dark_ladder_us") or meta["ladder_us"])))
    duration = float(meta["plan"]["dark_s_per_int"])
    if (not times or any(not current["min_int_us_used"] <= u <= current["max_int_us"] for u in times)
            or not (0 < duration < float("inf"))):
        raise ValueError("The original dark acquisition settings are unavailable on this spectrometer.")
    return meta, times, duration


def acquire(folder, device, scan, discard, report):
    """Keep every returned frame after settling. Publish the file only after closing it successfully."""
    folder = Path(folder)
    meta, times, duration = capture_plan(folder, device.info(), device.wavelengths)
    counts = [dark_scan_count(us, duration) for us in times]
    total, pixels = sum(counts), len(device.wavelengths)
    session = wall_ns()
    old_us = device.int_us
    old_mode = device.mode if device.simulated else None
    tmp = tempfile.NamedTemporaryFile(dir=folder, prefix=".late_dark_", suffix=".partial", delete=False)
    tmp.close()
    pending = Path(tmp.name)
    dest = folder / f"spectra_late_{session}_{pending.stem.rsplit('_', 1)[-1]}.h5"

    def set_exposure(us):
        if device.set_int(us) != us:
            raise ValueError(f"Spectrometer could not set the requested {us} µs integration.")
        for _ in range(discard):
            scan()

    with ExitStack() as cleanup:
        cleanup.callback(pending.unlink, missing_ok=True)
        with ExitStack() as restore, h5py.File(pending, "w") as out:
            restore.callback(set_exposure, old_us)
            if device.simulated:
                restore.callback(setattr, device, "mode", old_mode)
                device.mode = "dark"
            out.attrs.update(app=f"LightKeeper {VERSION}", serial=device.serial, model=device.model,
                             label=meta["plan"].get("label", ""),
                             source="manual covered input after run closure", input_covered=True,
                             start_local=iso_local(session), original_run=folder.name,
                             recording_end_local=meta.get("recording_end_local", meta.get("final_local", "")),
                             device_info=json.dumps(device.info(), default=str), discard_after_change=discard,
                             original_dark_ladder_us=times, dark_s_per_int=duration)
            out.create_dataset("wavelength_nm_device", data=device.wavelengths)
            g = out.create_group("dark_scans")
            g.create_dataset("session", data=np.full(total, session, dtype=np.int64))
            g.create_dataset("label", data=np.full(total, b"late_covered"))
            integration = g.create_dataset("int_us", (total,), dtype="i4")
            stamps = g.create_dataset("t_wall_ns", (total,), dtype="i8")
            spectra = g.create_dataset("spectrum", (total, pixels), dtype="f4", compression="gzip",
                                       chunks=(min(total, 64), min(256, pixels)), shuffle=True)
            pos = 0
            for us, count in zip(times, counts):
                set_exposure(us)
                integration[pos:pos + count] = us
                end = pos + count
                while pos < end:
                    n = min(64, end - pos)
                    frames = np.empty((n, pixels), dtype="f4")
                    ns = np.empty(n, dtype="i8")
                    for i in range(n):
                        frame = scan()
                        ns[i] = wall_ns()
                        frames[i] = frame
                        report(us, pos + i + 1, total)
                    spectra[pos:pos + n] = frames
                    stamps[pos:pos + n] = ns
                    pos += n
            out.attrs["end_local"] = iso_local(wall_ns())
            out.attrs["complete"] = True
        pending.rename(dest)
    return dest
