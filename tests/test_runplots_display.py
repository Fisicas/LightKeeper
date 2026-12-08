"""Regression checks for detector display limits and final-run plot exports."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import h5py
import numpy as np

from lightkeeper.display import display_channels, masked_pixel_segments, spectrum_trace
from lightkeeper.runplots import export_run_figures
from lightkeeper.runview import broad_band_weights, broad_metrics, load_run


class TestDisplayAndReport(unittest.TestCase):
    def test_detector_padding_in_detector_order(self):
        self.assertEqual(display_channels("MayaPro2000", 2068), slice(10, 2058))
        self.assertEqual(display_channels("Maya2000 Pro", 2304), slice(10, 2058))
        self.assertEqual(display_channels(b"MAYA2000PRO", 2304), slice(10, 2058))
        self.assertEqual(display_channels("Unknown", 100, np.zeros(100)), slice(None))
        padded = np.r_[np.zeros(20), np.full(80, 100), np.zeros(30)]
        self.assertEqual(display_channels("Unknown", 130, padded), slice(20, 100))
        usb650 = np.r_[0, np.full(649, 255)]
        self.assertEqual(display_channels("USB650", 650, usb650), slice(1, None))
        usb650_paired = np.r_[0, np.full(2047, 240)]
        self.assertEqual(display_channels("USB650", 2048, usb650_paired), slice(1, None))
        self.assertEqual(display_channels("USB650", 2048, usb650_paired / 10), slice(None))

    def test_plot_ends_at_native_support_and_leaves_masked_pixels_as_gaps(self):
        wavelengths = np.linspace(1220, 200, 2304)
        raw = np.full(wavelengths.shape, 200.)
        raw[:10] = 0
        raw[2068:] = -2831
        keep = np.zeros(wavelengths.shape, bool)
        keep[display_channels("Maya2000 Pro", len(raw), raw)] = True
        keep[12] = False
        x, displayed = spectrum_trace(wavelengths, raw, keep, normalize=True)
        np.testing.assert_array_equal(x, wavelengths)
        self.assertTrue(np.isnan(displayed[~keep]).all())
        self.assertEqual(displayed[10], 1.)
        self.assertEqual(displayed[2057], 1.)

    def test_plot_dark_subtraction_rate_and_log_preserve_native_samples(self):
        wavelengths = [750, 730, 710, 690]
        counts = [8, 99, 16, 13]
        dark = [10, 9, 12, 12]
        valid = [True, False, True, True]
        _, rate = spectrum_trace(wavelengths, counts, valid, int_us=20000, dark=dark, per_second=True)
        np.testing.assert_allclose(rate, [-100, np.nan, 200, 50])
        _, normalized = spectrum_trace(wavelengths, counts, valid, dark=dark, normalize=True)
        np.testing.assert_allclose(normalized, [-.5, np.nan, 1, .25])
        _, logarithmic = spectrum_trace(wavelengths, counts, valid, dark=dark, normalize=True, logarithmic=True)
        np.testing.assert_allclose(logarithmic, [np.nan, np.nan, 1, .25])

    def test_join_short_flagged_gaps_only(self):
        x = np.arange(755, 737, -1)
        y = np.arange(len(x), dtype=float)
        valid = np.ones_like(x, dtype=bool)
        valid[[0, 2, 5, 6, 7, 9, 10, 11, 12, 17]] = False
        y[~valid] = np.nan
        y[15] = np.nan  # this channel was not flagged by the dark set
        self.assertEqual(masked_pixel_segments(x, y, valid),
                         [[(754, 1), (752, 3)], [(751, 4), (747, 8)]])
        self.assertTrue(np.isnan(y[2]))

    def test_archived_exposure_follows_the_decimated_raw_slots(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "run_metadata.json").write_text(
                '{"device": {"model": "USB650", "native_max_counts": 4095}}', encoding="utf-8")
            with h5py.File(folder / "spectra_example.h5", "w") as h:
                h["wavelength_nm_device"] = [760, 720, 700]
                h["blocks/mean"] = np.arange(12, dtype=float).reshape(4, 3)
                h["blocks/t_wall_ns"] = 1_700_000_000_000_000_000 + np.arange(4) * 10**9
                h["blocks/int_us"] = [20_000, 40_000, 30_000, 10_000]
                h["blocks/n_scans"] = np.ones(4, dtype=int)
            with patch("lightkeeper.runview.MAX_SPECTRA", 2):
                viewed = load_run(folder)
            self.assertEqual(viewed["stride"], 2)
            self.assertEqual(viewed["spectrum_metadata"], [(1_700_000_000_000_000_000, 20_000),
                                                          (1_700_000_002_000_000_000, 30_000)])
            np.testing.assert_array_equal([slot[2] for slot in viewed["spectra"]], [[0, 1, 2], [6, 7, 8]])
            self.assertEqual(viewed["model"], "USB650")
            self.assertEqual(viewed["native_max_counts"], 4095)

    def test_broad_metrics_keep_axis_direction_and_omit_invalid_slots(self):
        wavelengths = np.arange(800, 380, -0.5)
        expected = np.ones((2, len(wavelengths)))
        bg, fr = broad_metrics(expected, broad_band_weights(wavelengths), np.array([True, False]))
        self.assertAlmostEqual(bg[0], 1)
        self.assertAlmostEqual(fr[0], 1 / 7)
        self.assertTrue(np.isnan(bg[1]) and np.isnan(fr[1]))

    def test_export_preserves_counts_axis_and_gaps(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            source = folder / "spectra_example.h5"
            with h5py.File(source, "w") as h:
                h["wavelength_nm_device"] = [760, 720, 700]
                h["blocks/mean"] = [[2, 3, -2], [3, 4, 5], [20, 30, 40]]
                h["blocks/t_wall_ns"] = 1_700_000_000_000_000_000 + np.array([0, 1, 10]) * 10**9
                h["blocks/int_us"] = [20_000, 20_000, 10_000]
                h["dark_scans/session"] = [1, 1, 2]
                h["dark_scans/label"] = [b"pre", b"pre", b"post"]
                h["dark_scans/int_us"] = [20_000, 20_000, 20_000]
                h["dark_scans/spectrum"] = [[1, 0, 1], [1, 2, 1], [1, 1, 4]]
            before = source.read_bytes()
            with patch("lightkeeper.runplots._write_figure", return_value="test.png") as captured, patch(
                "lightkeeper.runplots._write_qc_figure", return_value="qc.png"
            ):
                export_run_figures(folder, {"plan": {"slot_s": 1}})
            raw, rate = [call.args for call in captured.call_args_list]
            np.testing.assert_array_equal(raw[2], [760, 720, 700])
            np.testing.assert_array_equal(raw[3][0][1][0], [2, 3, -2])
            self.assertLess(raw[3][0][0][-1], raw[3][1][0][0])
            self.assertAlmostEqual(rate[3][0][1][0, 0], np.log10(50), places=5)
            np.testing.assert_array_equal(rate[3][0][1][:, 1:], np.float32(rate[4][0]))
            self.assertTrue(np.isnan(rate[3][1][1]).all())
            first = export_run_figures(folder, {"plan": {"slot_s": 1}})
            self.assertEqual(first["log_slots_without_matched_dark"], 1)
            self.assertEqual(first["log_pixels_below_floor"], 4)
            self.assertEqual(first["qc_overview"], "run_qc_overview.png")
            second = export_run_figures(folder, {"plan": {"slot_s": 1}})
            self.assertNotEqual(first["raw_counts"], second["raw_counts"])
            self.assertNotEqual(first["qc_overview"], second["qc_overview"])
            for report in (first, second):
                for key in ("raw_counts", "log10_counts_per_s", "qc_overview"):
                    self.assertTrue((folder / report[key]).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            with patch("lightkeeper.runplots._write_qc_figure", side_effect=ValueError("test QC failure")):
                third = export_run_figures(folder, {"plan": {"slot_s": 1}})
            self.assertEqual(third["qc_overview_error"], "ValueError: test QC failure")
            self.assertTrue((folder / third["raw_counts"]).is_file())
            self.assertTrue((folder / third["log10_counts_per_s"]).is_file())
            self.assertEqual(source.read_bytes(), before)

    def test_qc_uses_matched_darks_and_draws_acquisition_gaps(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            wavelengths = np.arange(800, 380, -0.5)
            n = len(wavelengths)
            means = np.repeat(np.array([[15], [11], [15], [15], [15]]), n, axis=1)
            hot = int(np.flatnonzero(wavelengths == 660)[0])
            means[:, hot] = 5000
            with h5py.File(folder / "spectra_example.h5", "w") as h:
                h.attrs["hot_pixels"] = f"[{hot}]"
                h["wavelength_nm_device"] = wavelengths
                h["blocks/mean"] = means
                h["blocks/t_wall_ns"] = 1_700_000_000_000_000_000 + np.array([0, 1, 2, 3, 10]) * 10**9
                h["blocks/int_us"] = [20_000, 20_000, 20_000, 10_000, 20_000]
                h["blocks/n_saturated_scans"] = [0, 0, 3, 0, 0]
                h["dark_scans/session"] = [1, 1, 2]
                h["dark_scans/label"] = [b"pre", b"pre", b"post"]
                h["dark_scans/int_us"] = [20_000, 20_000, 20_000]
                h["dark_scans/spectrum"] = np.repeat([[10], [10], [11]], n, axis=1)
            with patch("lightkeeper.runplots._write_figure", return_value="spectrogram.png"), patch(
                "lightkeeper.runplots._write_qc_figure", return_value="qc.png"
            ) as capture:
                report = export_run_figures(folder, {"plan": {"slot_s": 1}})
            self.assertEqual(report["qc_overview"], "qc.png")
            _, intervals, spectral, acquisition, _ = capture.call_args.args
            self.assertLess(intervals[0][1], intervals[1][0])
            np.testing.assert_allclose(spectral[0][1][0], [250, 1, 1, 100 / 7])
            np.testing.assert_allclose(spectral[1][1][0], spectral[0][1][0])
            self.assertTrue(np.isnan(spectral[0][1][1:3, 1:]).all())  # Below floor and saturated.
            self.assertTrue(np.isnan(spectral[0][1][3]).all())  # No matching dark.
            np.testing.assert_array_equal(acquisition[0][1], [[20, 0], [20, 0], [20, 3], [10, 0]])
