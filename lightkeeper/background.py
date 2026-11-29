"""Count-domain screening of uncovered nighttime references. No radiometric calibration is assumed."""
from __future__ import annotations

import numpy as np

PROBE_FRAMES = 3
LOW_FRACTION = 0.01  # fraction of native maximum, in detector counts above the reference


class BrightBackground(ValueError):
    """A fresh probe or a scan in the candidate set exceeded the low-light criterion."""


def screen_counts(scan, reference, mask, native_max, saturation):
    """Use the 99.5th percentile after a 3-channel running minimum to reject isolated hot pixels."""
    window = np.asarray(scan, dtype=np.float64)[mask]
    if window.size < 3 or not np.isfinite(window).all():
        raise BrightBackground("too few usable channels or non-finite probe counts")
    raw = np.minimum(np.minimum(window[:-2], window[1:-1]), window[2:])
    if raw.max() >= saturation:
        raise BrightBackground("probe includes saturated adjacent channels")
    if reference is not None:
        window = window - np.asarray(reference)[mask]
    smooth = np.minimum(np.minimum(window[:-2], window[1:-1]), window[2:])
    level = float(np.percentile(smooth, 99.5))
    limit = LOW_FRACTION * native_max
    if not np.isfinite(level) or level > limit:
        raise BrightBackground(f"p99.5 {level:.1f} counts exceeds {limit:.1f} counts")
    return level
