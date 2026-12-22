"""Read a recorded run back for viewing, and find the usable part of the day.

load_run() opens the run's HDF5 files READ-ONLY (it never writes to a run folder) and returns per-slot band metrics and a
subsample of dark-corrected spectra in the same shape the window builds from live slots.

usable_window() finds where the light becomes meaningful: the 420-700 nm dark-corrected rate must stay above
USABLE_FRACTION of the run's bright level (its 99th percentile) for USABLE_HOLD_S. Before dawn and after dusk the
spectra are dark noise and drift, which swamps the waterfall and the ratios. On the 1 Nov 2026 forest-edge run this
gives 07:38-17:29 local time.
"""
from __future__ import annotations

import datetime as dt
import math
import json
from pathlib import Path

import h5py
import numpy as np

from .devices import wavelength_digest
from .procs import read_json, write_json_atomic
from .storage import local_dt

USABLE_FRACTION = 0.01
USABLE_HOLD_S = 300.0
MAX_SPECTRA = 1500
CHUNK = 2000
INHERITED_DARK_FILE = "inherited_dark.json"
DARK_DEVICE_FIELDS = ("serial", "kind", "model", "native_max_counts", "electric_dark_correction",
                      "nonlinearity_correction", "nonlinearity_coeffs", "scans_to_average_device", "boxcar")


def band_masks(wl, valid=None):
    v = np.ones(len(wl), bool) if valid is None else np.asarray(valid, bool)
    b = lambda a, c: (wl >= a) & (wl <= c) & v
    return dict(par=b(420, 700), red=b(655, 665), fr=b(725, 735), nir=b(780, 820), red2=b(665, 680),
                o2=b(759.8, 761.0), sh1=b(753.5, 756.0), sh2=b(769.5, 772.0))


def band_metrics(rate, masks):
    """rate: (n, pixels) dark-corrected counts/s -> dict of (n,) arrays, as the window computes per live slot."""
    m = {k: np.nanmean(rate[:, v], 1) if v.any() else np.full(len(rate), np.nan) for k, v in masks.items()}
    with np.errstate(divide="ignore", invalid="ignore"):
        sh = 0.5 * (m["sh1"] + m["sh2"])
        return dict(par=m["par"], rfr=m["red"] / m["fr"], nirred=m["nir"] / m["red2"], o2a=np.where(sh != 0, 1 - m["o2"] / sh, np.nan))


def broad_band_weights(wl, valid=None):
    """Overlap-weighted detector count integrals over blue, green, far-red and 400–750 nm."""
    wl = np.asarray(wl, float)
    weights = np.zeros((len(wl), 4))
    if len(wl) < 2 or not np.all(np.isfinite(wl)):
        return weights
    spacing = np.diff(wl)
    if not (np.all(spacing > 0) or np.all(spacing < 0)):
        return weights
    edges = np.r_[wl[0] - spacing[0] / 2, (wl[:-1] + wl[1:]) / 2, wl[-1] + spacing[-1] / 2]
    left = np.minimum(edges[:-1], edges[1:]); right = np.maximum(edges[:-1], edges[1:])
    for i, (lo, hi) in enumerate(((420, 490), (500, 570), (700, 750), (400, 750))):
        overlap = np.maximum(0, np.minimum(right, hi) - np.maximum(left, lo))
        if valid is not None:
            overlap[~valid] = 0
        width = overlap.sum()
        if width >= 0.9 * (hi - lo):
            weights[:, i] = overlap * ((hi - lo) / width)
    return weights


def broad_metrics(rate, weights, eligible):
    """Instrument-relative count ratios with matched darks and unsaturated, positive bands."""
    b, g, f, all_light = (rate @ weights).T
    bg = np.full(len(rate), np.nan)
    frshare = np.full(len(rate), np.nan)
    np.divide(b, g, out=bg, where=eligible & (b > 0) & (g > 0))
    np.divide(f, all_light, out=frshare, where=eligible & (f > 0) & (all_light >= f))
    return bg, frshare



def _completed_sessions(folder):
    state = read_json(folder / "run_state.json")
    if not state or "dark_sets" not in state:
        state = read_json(folder / "run_metadata.json")
    if not state or "dark_sets" not in state:
        return None
    return {(s["session"], s["label"]) for s in state["dark_sets"]
            if s.get("complete") and s.get("covered", True) and s.get("use_for_background", True)}


def _usable_session(key, completed):
    # A late covered sidecar is published atomically outside the closed run's journal.
    if key[1] == "late_covered":
        return True
    if key[1] not in ("pre", "post", "manual"):
        return False
    if completed is None:
        return key[1] in ("pre", "post")  # support older HDF5 archives without a journal
    return key in completed


def _run_dark_sets(files, *, only=None, wavelength=None, night=False):
    sets: dict[tuple, dict] = {}
    files = list(files)
    table = "night_spectra" if night else "dark_scans"
    completed = _completed_sessions(Path(files[0]).parent) if files else None
    for f in files:
        with h5py.File(f, "r") as h:
            if table in h:
                g = h[table]
                labels = g["label"].asstr()[:]
                sessions, exposures = g["session"][:], g["int_us"][:]
                for session, label in set(zip(sessions, labels)):
                    key = int(session), label
                    if (only is not None and key != only) or (not night and not _usable_session(key, completed)):
                        continue
                    if wavelength is not None and not np.array_equal(h["wavelength_nm_device"][:], wavelength):
                        raise ValueError(f"Detector wavelength axis differs in {Path(f).name}")
                    rows = np.flatnonzero((sessions == session) & (labels == label))
                    selection = slice(rows[0], rows[-1] + 1) if rows[-1] - rows[0] + 1 == len(rows) else rows
                    for us, y in zip(exposures[selection], g["spectrum"][selection]):
                        sets.setdefault(key, {}).setdefault(int(us), []).append(y)
    return sets


def latest_background(folder, plan, device, wavelength, integrations):
    """Search standalone and paired archives under Save in, newest acquisition first."""
    root = folder.parents[2] if plan.dual_run_id else folder.parent
    result = find_background(root, device, wavelength, integrations, exclude=folder)
    if result:
        result.update(target_run=folder.name, series_id=plan.series_id)
        write_json_atomic(folder / INHERITED_DARK_FILE, result)


def find_background(root, device, wavelength, integrations, *, exclude=None):
    if not device.get("serial") or not device.get("kind"):
        return None
    signature = {k: device.get(k) for k in DARK_DEVICE_FIELDS}
    candidates = []
    errors = (KeyError, OSError, TypeError, ValueError, RuntimeError, IndexError, AttributeError)
    paths = list(root.glob("*/run_metadata.json"))
    for manifest in root.glob("*/dual_run.json"):
        paths.extend(manifest.parent.glob("*/*/run_metadata.json"))
    for path in paths:
        parent = path.parent
        if parent == exclude:
            continue
        try:
            meta = read_json(path) or {}
            if signature != {k: meta["device"].get(k) for k in DARK_DEVICE_FIELDS}:
                continue
            state = read_json(parent / "run_state.json") or meta
            for record in state.get("dark_sets", []):
                label = record.get("label")
                if not record.get("complete") or record.get("error"):
                    continue
                if label == "night":
                    if record.get("covered") is not False or record.get("hdf5_group") != "night_spectra":
                        continue
                elif label not in ("pre", "manual", "post") or not (
                        record.get("covered", True) and record.get("use_for_background", True)):
                    continue
                candidates.append((dt.datetime.fromisoformat(record["end_local"]).timestamp(), parent, meta, record))
            for late in parent.glob("spectra_late_*.h5"):
                with h5py.File(late, "r") as h:
                    info = json.loads(h.attrs["device_info"])
                    if (not h.attrs["complete"] or not h.attrs["input_covered"]
                            or signature != {k: info.get(k) for k in DARK_DEVICE_FIELDS}):
                        continue
                    record = dict(label="late_covered", session=int(h["dark_scans/session"][0]),
                                  n_scans=len(h["dark_scans/session"]), end_local=h.attrs["end_local"])
                    candidates.append((dt.datetime.fromisoformat(record["end_local"]).timestamp(), parent, meta, record))
        except errors:
            continue

    result = None
    missing = set(integrations)
    for _, parent, meta, record in sorted(candidates, key=lambda item: item[0], reverse=True):
        try:
            ref = _session_reference(parent, meta, record, wavelength, missing)
        except errors:
            continue
        if not ref:
            continue
        ref["source_run"] = parent.relative_to(root).as_posix()
        if result is None:
            result = dict(ref, device=signature, previous_day=None,
                          wavelength_sha256=wavelength_digest(wavelength),
                          sources={}, fallback=True)
        for us in ref["mean_counts"]:
            result["sources"][us] = {k: ref[k] for k in ("source_run", "label", "session", "acquired_local")}
        for key in ("mean_counts", "floor_counts", "scan_counts"):
            result[key].update(ref[key])
        missing.difference_update(ref["mean_counts"])
        if not missing:
            break
    return result


def inherit_post_dark(folder, previous_day, plan, device, wavelength, integrations):
    """Publish a compact reference before the child is registered. The source frames stay in their original files."""
    if not plan.series_id:
        return
    signature = {k: device.get(k) for k in DARK_DEVICE_FIELDS}
    child, day, name = folder.name, plan.day_index, previous_day
    rejected = []
    # Follow only reciprocal links. Older runs may predate automatic night inheritance.
    while name and Path(name).name == name and name not in (".", ".."):
        parent = folder.parent / name
        journal = read_json(parent / "run_state.json") or {}
        meta = read_json(parent / "run_metadata.json") or {}
        if (journal.get("series_id") != plan.series_id or not 1 <= journal.get("day_index", 0) < day
                or journal.get("serial") != device["serial"] or journal.get("next_day_dir") != child
                or journal.get("phase") != "ROLLOVER" or journal.get("status") not in ("open", "closed")
                or not journal.get("uncovered")
                or signature != {k: meta.get("device", {}).get(k) for k in DARK_DEVICE_FIELDS}):
            break
        for record in reversed(journal.get("dark_sets", [])):
            label = record.get("label")
            if not record.get("complete") or record.get("error"):
                continue
            if label == "night":
                if record.get("covered") is not False or record.get("hdf5_group") != "night_spectra":
                    continue
            elif label not in ("post", "manual", "pre") or not (
                    record.get("covered") and record.get("use_for_background")):
                continue
            try:
                ref = _session_reference(parent, meta, record, wavelength, integrations)
            except (KeyError, OSError, TypeError, ValueError, RuntimeError) as exc:
                rejected.append(f"{name} {label}: {exc}")
                continue
            if ref:
                ref.update(series_id=plan.series_id, device=signature, wavelength_sha256=wavelength_digest(wavelength))
                break
        else:
            # A validated snapshot remains usable even if its original frames are offline.
            prior = journal.get("previous_day")
            ref = read_json(parent / INHERITED_DARK_FILE)
            if not (ref and inherited_dark(parent, wavelength, device, plan.series_id, prior, reference=ref)
                    and any(str(u) in ref["mean_counts"] for u in integrations)):
                child, day, name = name, journal["day_index"], prior
                continue
        ref.update(previous_day=previous_day, fallback=name != previous_day or ref["source_run"] != name
                   or day - journal["day_index"] > 1 or bool(rejected), rejected_sessions=rejected)
        write_json_atomic(folder / INHERITED_DARK_FILE, ref)
        return
    if rejected:
        raise ValueError(" | ".join(rejected))


def _session_reference(parent, meta, record, wavelength, integrations):
    key = record["session"], record["label"]
    files = sorted(p for p in parent.glob("spectra_*.h5") if p.name.startswith("spectra_late_") == (key[1] == "late_covered"))
    scans = _run_dark_sets(files, only=key, wavelength=wavelength, night=key[1] == "night").get(key, {})
    counts = {u: len(frames) for u, frames in scans.items()}
    if not counts or sum(counts.values()) != record["n_scans"]:
        raise ValueError("Incomplete archived background")
    means, floors = {}, {}
    for us in sorted(set(integrations) & scans.keys()):
        frames = np.asarray(scans[us], dtype=np.float32)
        if frames.shape[1:] != wavelength.shape or not np.isfinite(frames).all():
            raise ValueError(f"Non-finite values in the previous day's {us} µs dark")
        mean = frames.mean(axis=0, dtype=np.float64)
        floor = 5 * frames.std(axis=0, ddof=1, dtype=np.float64) if len(frames) > 1 else np.zeros_like(mean)
        means[us], floors[us] = mean.tolist(), floor.tolist()
    if not means:
        return
    hot = next((h for h in (meta.get("hot_pixels") or {}).get("sets", [])
                if (h.get("session"), h.get("label")) == key), None)
    return dict(
        source_run=parent.name, label=key[1], covered=key[1] != "night", session=key[0], acquired_local=record["end_local"],
        scan_counts={u: counts[u] for u in means}, mean_counts=means, floor_counts=floors, hot_pixels=hot if key[1] != "night" else None)


def inherited_dark(folder, wavelength, device, series_id, previous_day, *, reference=None):
    if reference is None:
        reference = read_json(folder / INHERITED_DARK_FILE)
    if not isinstance(reference, dict):
        return None
    standalone = previous_day is None and reference.get("target_run") == folder.name
    if (not (standalone or (series_id and previous_day))
            or reference.get("series_id") != series_id or reference.get("previous_day", reference.get("source_run")) != previous_day
            or reference.get("wavelength_sha256") != wavelength_digest(wavelength)):
        return None
    if reference.get("device") != {k: device.get(k) for k in DARK_DEVICE_FIELDS}:
        return None
    try:
        means = {int(us): np.asarray(arr, float) for us, arr in reference["mean_counts"].items()}
        floors = {int(us): np.asarray(arr, float) for us, arr in reference["floor_counts"].items()}
        if (not means or means.keys() != floors.keys() or
                any(arr.shape != wavelength.shape or not np.isfinite(arr).all()
                    for arr in (*means.values(), *floors.values()))):
            return None
        label = reference.get("label", "post")
        kind = "open-port night background" if label == "night" else "covered dark"
        prefix = "last good" if reference.get("fallback") else "previous day's"
        source = (f"{prefix} {kind} ({reference['source_run']}, {label} session {reference['session']}, "
                  f"{reference['acquired_local']})")
        if reference.get("sources"):
            source = "Reused backgrounds: " + " | ".join(
                f"{us} µs {s['label']} ({s['source_run']}, session {s['session']}, {s['acquired_local']})"
                for us, s in reference["sources"].items())
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    hot = reference.get("hot_pixels")
    if (not isinstance(hot, dict) or not isinstance(hot.get("int_us"), int)
            or any(not isinstance(hot.get(k), list) or any(not isinstance(i, int) for i in hot[k]) for k in ("hot", "cold"))):
        hot = None
    return dict(means=means, floors=floors, source=source, hot=hot)


def _archived_inherited_dark(files):
    if files:
        folder = Path(files[0]).parent
        if (folder / INHERITED_DARK_FILE).is_file():
            meta = read_json(folder / "run_metadata.json") or {}
            with h5py.File(files[0], "r") as data:
                if "wavelength_nm_device" in data:
                    return inherited_dark(folder, data["wavelength_nm_device"][:], meta.get("device", {}),
                                          (meta.get("plan") or {}).get("series_id"), meta.get("previous_day"))


def _selected_dark_set(sets):
    # Keep the historical pre-dark preference. A late operator-selected covered
    # reference supersedes the earlier choice. Only covered sessions reach this step.
    rank = {"late_covered": 4, "pre": 3, "manual": 2, "post": 2}
    return max(sets, key=lambda key: (rank[key[1]], key[0]))


def _dark_source(session, label):
    return f"{label.replace('_', ' ')} dark set (session {session})"


def _preferred_darks(files):
    sets = _run_dark_sets(files)
    if not sets:
        reference = _archived_inherited_dark(files)
        if reference:
            return reference["means"], reference["source"], reference
        return {}, "none", None
    session, label = key = _selected_dark_set(sets)
    return {u: np.mean(scans, axis=0) for u, scans in sets[key].items()}, _dark_source(session, label), None


def run_darks(files) -> tuple[dict, str]:
    """Mean dark per integration time from the preferred complete reference for this run."""
    means, source, _ = _preferred_darks(list(files))
    return means, source


def log_display_darks(files):
    """Matching mean darks and a conservative pixel-wise display floor in counts."""
    return log_display_reference(files)[:3]


def log_display_reference(files):
    """Also return any pixel exclusions attached to the inherited reference."""
    files = list(files)
    sets = _run_dark_sets(files)
    if not sets:
        reference = _archived_inherited_dark(files)
        if reference:
            hot = reference["hot"] or {"hot": [], "cold": []}
            return reference["means"], reference["floors"], reference["source"], hot["hot"] + hot["cold"]
        return {}, {}, "none", []
    session, label = key = _selected_dark_set(sets)
    pre = next((sets[k] for k in sorted(sets) if k[1] == "pre"), {})
    post = next((sets[k] for k in sorted(sets, reverse=True) if k[1] == "post"), {})
    means, floors = {}, {}
    for us, scans in sets[key].items():
        mean = means[us] = np.mean(scans, axis=0)
        floor = 5 * np.std(scans, axis=0, ddof=1) if len(scans) > 1 else np.zeros_like(mean)
        if us in pre and us in post:
            # Retain the original drift floor when a late covered sidecar supplies the subtraction.
            drift = np.mean(post[us], axis=0) - np.mean(pre[us], axis=0)
            floor = np.maximum(floor, 2 * np.abs(drift))
        floors[us] = floor
    return means, floors, _dark_source(session, label), []


def _dark_for(darks, us, n_px, *, exact_only=False):
    if int(us) in darks:
        return darks[int(us)]
    if not darks or exact_only:
        return np.zeros(n_px)
    return darks[min(darks, key=lambda k: abs(k - us))]


def load_run(run_dir, valid=None, progress=None, *, files=None) -> dict:
    """Everything the Waterfall and Time series tabs need from a recorded run. Read-only."""
    run_dir = Path(run_dir)
    files = sorted(run_dir.glob("spectra_*.h5")) if files is None else list(files)
    if not files:
        raise FileNotFoundError(f"no spectra_*.h5 files in {run_dir}")
    darks, dark_src, inherited = _preferred_darks(files)
    metadata = read_json(run_dir / "run_metadata.json") or {}
    device = metadata.get("device") or {}
    native_max = metadata.get("native_max_counts") or device.get("native_max_counts")
    model = device.get("model") or ""
    sizes = []
    wl = None; hot = []
    for f in files:
        with h5py.File(f, "r") as h:
            sizes.append(h["blocks/mean"].shape[0] if "blocks" in h else 0)
            if wl is None and "wavelength_nm_device" in h:
                wl = h["wavelength_nm_device"][:]
                model = h.attrs.get("model") or model
                native_max = native_max or h.attrs.get("native_max_counts")
            if not hot and "hot_pixels" in h.attrs:
                try:
                    import json
                    hot = json.loads(h.attrs["hot_pixels"]) + json.loads(h.attrs.get("cold_pixels", "[]"))
                except Exception:
                    hot = []
    total = sum(sizes)
    if total == 0 or wl is None:
        raise ValueError(f"{run_dir.name} has no recorded slots")
    if inherited and inherited["hot"]:
        hot = inherited["hot"]["hot"] + inherited["hot"]["cold"]
    if valid is None or len(valid) != len(wl):
        valid = np.ones(len(wl), bool)
        if hot:
            valid[[i for i in hot if 0 <= i < len(wl)]] = False
    masks = band_masks(wl, valid)
    weights = broad_band_weights(wl, valid)
    stride = max(1, math.ceil(total / MAX_SPECTRA))
    exact_only = inherited is not None
    slots, spectra, spectrum_metadata = [], [], []
    done, k = 0, 0
    for f, n in zip(files, sizes):
        if not n:
            continue
        with h5py.File(f, "r") as h:
            b = h["blocks"]
            it = b["int_us"][:]; t = b["t_wall_ns"][:]; ns = b["n_scans"][:]
            pk = b["max_raw_window"][:] if "max_raw_window" in b else np.full(n, np.nan)
            sat = b["n_saturated_scans"][:] if "n_saturated_scans" in b else np.zeros(n)
            for a in range(0, n, CHUNK):
                z = slice(a, min(n, a + CHUNK))
                mean = b["mean"][z].astype(np.float64)
                d = np.stack([_dark_for(darks, u, mean.shape[1], exact_only=exact_only) for u in it[z]])
                rate = (mean - d) / (it[z][:, None] / 1e6)
                met = band_metrics(rate, masks)
                eligible = (sat[z] == 0) & np.isin(it[z], list(darks))
                bg, frshare = broad_metrics(rate, weights, eligible)
                for j in range(mean.shape[0]):
                    i = a + j; tl = local_dt(int(t[i]))
                    slots.append(dict(t=tl, int_ms=it[i] / 1000, n=int(ns[i]), peak=float(pk[i]), nsat=int(sat[i]),
                                      par=float(met["par"][j]), rfr=float(met["rfr"][j]), nirred=float(met["nirred"][j]),
                                      o2a=float(met["o2a"][j]), bg=float(bg[j]), frshare=float(frshare[j])))
                    if k % stride == 0:
                        spectra.append((tl, rate[j].astype(np.float32), mean[j].astype(np.float32)))
                        spectrum_metadata.append((int(t[i]), int(it[i])))
                    k += 1
                done += mean.shape[0]
                if progress:
                    progress(done / total)
    return dict(name=run_dir.name, dir=str(run_dir), slots=slots, spectra=spectra, spectrum_metadata=spectrum_metadata,
                stride=stride, wl=wl, valid=valid, model=model, native_max_counts=native_max,
                darks=darks, dark_source=dark_src, files=[f.name for f in files], n_slots=total)


def usable_window(times, par, fraction=USABLE_FRACTION, hold_s=USABLE_HOLD_S):
    """(first, last) local time of usable daylight, or None. times: datetimes; par: 420-700 nm dark-corrected rate."""
    par = np.asarray(par, float)
    if len(par) < 3:
        return None
    ok = np.isfinite(par)
    if not ok.any():
        return None
    ref = np.nanpercentile(par, 99)
    if not np.isfinite(ref) or ref <= 0:
        return None
    above = (np.where(ok, par, -np.inf) > fraction * ref).astype(float)
    ts = np.array([x.timestamp() for x in times])
    step = float(np.median(np.diff(ts))) if len(ts) > 1 else 1.0
    win = max(1, int(round(hold_s / max(step, 1e-3))))
    if win > 1:
        sus = np.convolve(above, np.ones(win) / win, "same") > 0.9
    else:
        sus = above > 0
    idx = np.flatnonzero(sus)
    if not len(idx):
        return None
    return times[int(idx[0])], times[int(idx[-1])]


def summarize(run_dir, meta: dict, *, files=None) -> dict:
    """run_summary.json: one file that answers "was this a good run?". Reads the run's own files after they are closed."""
    from .schedule import solar_elevation
    run_dir = Path(run_dir)
    files = sorted(run_dir.glob("spectra_*.h5")) if files is None else files
    it, tw, nsat, temp = [], [], [], []
    dk, night = {}, []
    for (_, label), exposures in _run_dark_sets(files).items():
        for us, scans in exposures.items():
            dk.setdefault(label, {}).setdefault(us, []).extend(scans)
    for f in files:
        with h5py.File(f, "r") as h:
            if "blocks" in h:
                b = h["blocks"]
                it.append(b["int_us"][:]); tw.append(b["t_wall_ns"][:]); nsat.append(b["n_saturated_scans"][:])
                if "temperature_c" in b:
                    temp.append(b["temperature_c"][:])
            # Earlier versions stored open-port frames alongside detector darks.
            for group in ("night_spectra", "dark_scans"):
                if group not in h:
                    continue
                table = h[group]
                rows = np.arange(len(table["int_us"])) if group == "night_spectra" else np.flatnonzero(
                    table["label"].asstr()[:] == "night")
                if rows.size:
                    exposures, counts = np.unique(table["int_us"][:][rows], return_counts=True)
                    night.append(dict(file=Path(f).name, group=group, label="night",
                                      integration_ms=(exposures / 1000).tolist(), scans=counts.tolist()))
    it = np.concatenate(it) if it else np.zeros(0, int); tw = np.concatenate(tw) if tw else np.zeros(0, np.int64)
    nsat = np.concatenate(nsat) if nsat else np.zeros(0)
    loc = lambda ns: local_dt(int(ns)).isoformat(timespec="seconds")  # noqa: E731
    changes = [dict(local=loc(tw[i]), from_ms=float(it[i - 1]) / 1000, to_ms=float(it[i]) / 1000)
               for i in np.flatnonzero(np.diff(it) != 0) + 1]
    agree = []
    for u in sorted(set(dk.get("pre", {})) & set(dk.get("post", {}))):
        pre, post = np.mean(dk["pre"][u], 0), np.mean(dk["post"][u], 0)
        d = float(np.median(post - pre))
        agree.append(dict(int_ms=u / 1000, median_post_minus_pre_counts=round(d, 1),
                          relative_percent=round(100 * d / float(np.median(pre)), 2) if np.median(pre) else None))
    plan = meta.get("plan", {}); lat, lon = float(plan.get("site_lat", 0)), float(plan.get("site_lon", 0))

    def with_sun(t):
        el = float(solar_elevation(np.array([np.datetime64(t.astimezone(dt.timezone.utc).replace(tzinfo=None), "ns")]), lat, lon)[0])
        return dict(local=t.isoformat(timespec="seconds"), sun_elevation_deg=round(el, 2))
    usable, above100 = {}, {}
    if len(it):
        v = load_run(run_dir, files=files)
        times = [s["t"] for s in v["slots"]]; par = np.array([s["par"] for s in v["slots"]])
        rate_kind = "dark-corrected" if v["darks"] else "uncorrected"
        w = usable_window(times, par)
        if w:
            usable = dict(rule=f"420-700 nm {rate_kind} rate above {USABLE_FRACTION:.0%} of the run's 99th percentile "
                               f"for {USABLE_HOLD_S / 60:g} min", first_local=with_sun(w[0])["local"],
                          first_sun_elevation_deg=with_sun(w[0])["sun_elevation_deg"], last_local=with_sun(w[1])["local"],
                          last_sun_elevation_deg=with_sun(w[1])["sun_elevation_deg"])
        a = np.flatnonzero(par > 100)
        if len(a):
            above100 = dict(rule=f"420-700 nm {rate_kind} rate above 100 counts/s", first=with_sun(times[a[0]]), last=with_sun(times[a[-1]]))
    clocks = [c["offset_s"] for c in meta.get("clock_checks", []) if c.get("ok")]
    temp = np.concatenate(temp) if temp else np.zeros(0)
    temp = temp[np.isfinite(temp)]
    import csv
    import re
    events = run_dir / "events.csv"
    rows = []
    if events.exists():
        with events.open(encoding="utf-8", newline="") as stream:
            rows = list(csv.reader(stream))
    skipped = sum(1 for r in rows if len(r) > 2 and r[2] == "burst_skipped")
    bursts = meta.get("bursts_done") or []
    if not bursts:                  # runs before 0.3.8: the burst_start/burst_end events carry the same numbers
        start_ms = {}
        for r in rows:
            if len(r) > 3 and r[2] == "burst_start" and (m := re.match(r"#(\d+), ([\d.]+) ms", r[3])):
                start_ms[m.group(1)] = float(m.group(2))
            if len(r) > 3 and r[2] == "burst_end" and (m := re.match(r"#(\d+), (\d+) scans \(([\d.]+) per s\)", r[3])):
                bursts.append(dict(id=int(m.group(1)), int_ms=start_ms.get(m.group(1)), scans=int(m.group(2)),
                                   scans_per_s=float(m.group(3))))
    return dict(
        app=meta.get("app"), run=run_dir.name, written_local=dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        recording=dict(start_local=meta.get("resolved_start_local") or meta.get("planned_start_local"),
                       end_local=meta.get("recording_end_local"), segments=1 + len(meta.get("resumes", []))),
        slots=dict(recorded=int(len(it)), with_saturation=int((nsat > 0).sum())),
        exposure=dict(mode="automatic" if plan.get("auto_exposure") else "fixed with back-off" if meta.get("backoff") else "fixed",
                      integration_times_ms=sorted({float(u) / 1000 for u in np.unique(it)}) if len(it) else []),
        integration_changes=changes,
        bursts=dict(done=len(bursts), skipped=skipped, int_ms=sorted({b["int_ms"] for b in bursts if b.get("int_ms") is not None}),
                    scans_per_s_min=min((b["scans_per_s"] for b in bursts), default=None),
                    scans_per_s_max=max((b["scans_per_s"] for b in bursts), default=None)),
        dark_sets=dict(labels=sorted(dk), integration_times_ms=sorted({u / 1000 for l in dk.values() for u in l}),
                       pre_post_agreement=agree, post_darks_delay_min=meta.get("post_darks_delay_min"),
                       analysis_reference=v["dark_source"] if len(it) else "none"),
        night_spectra=night,
        usable_light=usable, signal_above_100_counts_per_s=above100,
        clock_offset_s=dict(min=min(clocks), max=max(clocks), checks=len(clocks)) if clocks else {},
        temperature_c=dict(source=meta.get("temperature_source"), min=round(float(temp.min()), 2), max=round(float(temp.max()), 2),
                           mean=round(float(temp.mean()), 2)) if len(temp) else dict(source=meta.get("temperature_source"), logged=False),
    )
