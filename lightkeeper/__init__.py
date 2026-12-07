"""LightKeeper -- time-resolved spectroscopy logger for Ocean Insight spectrometers (OceanDirect SDK).

Sibling of GammaKeeper. Records raw spectra on a fixed time grid with scheduled fast bursts, pre-/post-run dark sets
over the whole integration-time ladder, and emission-line wavelength calibration against bundled NIST ASD line lists.
"""
import sys

APP_NAME = "LightKeeper"
VERSION = "0.6.0"
UI_FONT = "Segoe UI" if sys.platform == "win32" else "DejaVu Sans"
