"""Detector-channel limits and transformations for spectral display."""
from __future__ import annotations

import re

import numpy as np


def active_channels(model: str, size: int) -> slice:
    # Ocean Optics Maya2000Pro OEM data sheet, 020-00000-001-05-201603, p. 7.
    # The same detector order is present in the 2068-channel OceanDirect recordings.
    if isinstance(model, bytes):
        model = model.decode("ascii", errors="replace")
    model = re.sub(r"[^a-z0-9]", "", str(model).casefold())
    if model in ("maya2000pro", "mayapro2000") and size in (2068, 2304):
        return slice(10, 2058)
    return slice(None)


def display_channels(model: str, size: int, raw=None) -> slice:
    known = active_channels(model, size)
    if known.start is not None or raw is None or size < 48:
        return known
    # CzernyScope's conservative zero-padding rule. A dim spectrum or an edge with
    # a few low readings is insufficient evidence to remove detector channels.
    values = np.atleast_2d(raw)
    if values.ndim != 2 or values.shape[1] != size:
        return known

    # In archived USB650 output, including the 2048-channel paired SeaBreeze
    # adapter, pixel 0 can be zero while the adjacent channels retain the baseline.
    if ("usb650" in str(model).casefold() and size in (650, 2048) and np.all(values[:, 0] == 0)
            and np.min(np.median(np.abs(values[:, 1:9]), axis=0)) > 32):
        return slice(1, None)

    def edge_length(rows):
        nonzero = np.flatnonzero(np.any(rows != 0, axis=0))
        if not nonzero.size:
            return 0
        length = int(nonzero[0])
        adjacent = rows[:, length:length + 8]
        if length >= 16 and adjacent.shape[1] == 8 and np.min(np.median(np.abs(adjacent), axis=0)) > 32:
            return length
        return 0

    left = edge_length(values)
    right = edge_length(values[:, ::-1])
    if 0 < left + right <= size // 2:
        return slice(left, size - right)
    return known


def spectrum_trace(wavelength, counts, valid, *, int_us=None, dark=None, per_second=False,
                   normalize=False, logarithmic=False):
    """Apply display options in native channel order, preserving excluded channels as gaps.

    The caller supplies a same-instrument dark at the exact exposure, if requested and available.
    The logarithmic option masks nonpositive values for a log scale on the plotting axes.
    """
    x = np.asarray(wavelength, dtype=float)
    y = np.asarray(counts, dtype=float)
    mask = np.asarray(valid, dtype=bool)
    if x.ndim != 1 or x.shape != y.shape or x.shape != mask.shape:
        return (), ()
    if dark is not None:
        reference = np.asarray(dark, dtype=float)
        if reference.shape != y.shape:
            return (), ()
        y = y - reference
    if per_second:
        if int_us is None or not np.isfinite(int_us) or int_us <= 0:
            return (), ()
        y = y * (1e6 / int_us)
    good = mask & np.isfinite(x) & np.isfinite(y)
    if logarithmic:
        good &= y > 0
    if not good.any():
        return (), ()
    result = np.full_like(y, np.nan)
    if normalize:
        peak = np.max(y[good])
        if peak <= 0:
            return (), ()
        result[good] = y[good] / peak
    else:
        result[good] = y[good]
    return x, result


def masked_pixel_segments(x, y, valid):
    """Join measured endpoints across up to three flagged channels for display."""
    drawn = np.flatnonzero(np.isfinite(x) & np.isfinite(y))
    left, right = drawn[:-1], drawn[1:]
    short = (right - left >= 2) & (right - left <= 4)
    return [[(x[a], y[a]), (x[b], y[b])] for a, b in zip(left[short], right[short])
            if not valid[a + 1:b].any()]
