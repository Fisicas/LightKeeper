"""A bright or dim open-port observation must have no effect on science products."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import h5py
import numpy as np

from lightkeeper import runplots, runview


class NightSpectrumArchiveTests(unittest.TestCase):
    def test_new_and_legacy_optical_frames_are_inventory_only(self):
        wl = np.arange(390., 801., 5.)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "spectra_test.h5"
            with h5py.File(path, "w") as h:
                h["wavelength_nm_device"] = wl
                h["blocks/mean"] = np.full((3, len(wl)), 60.)
                h["blocks/n_scans"] = [1, 1, 1]
                h["blocks/n_saturated_scans"] = [0, 0, 0]
                h["blocks/int_us"] = [20000] * 3
                h["blocks/t_wall_ns"] = (1700000000 + np.arange(3)) * np.int64(10**9)
                for group in ("night_spectra", "dark_scans"):
                    h[f"{group}/int_us"] = [20000, 20000]
                    h[f"{group}/spectrum"] = np.full((2, len(wl)), 59.)
                    h[f"{group}/session"] = [1, 1]
                    h[f"{group}/label"] = [b"night", b"night"]
            source = path.read_bytes()
            state = folder / "run_state.json"
            for journal in (False, True):
                if journal:
                    # The early development version marked the collection complete.
                    state.write_text(json.dumps({"dark_sets": [
                        {"session": 1, "label": "night", "complete": True}]}), encoding="utf-8")
                with self.subTest(journal=journal):
                    self.assertEqual(runview.log_display_darks([path]), ({}, {}, "none"))
                    viewed = runview.load_run(folder)
                    self.assertEqual(viewed["dark_source"], "none")
                    np.testing.assert_allclose(viewed["spectra"][0][1], 3000.)
                    summary = runview.summarize(folder, {})
                    self.assertEqual(summary["dark_sets"]["labels"], [])
                    self.assertEqual({entry["group"]: entry["scans"] for entry in summary["night_spectra"]},
                                     {"night_spectra": [2], "dark_scans": [2]})
                    self.assertIn("uncorrected", summary["signal_above_100_counts_per_s"]["rule"])
                    with patch.object(runplots, "_write_figure", return_value="plot.png") as plots, \
                            patch.object(runplots, "_write_qc_figure", return_value="qc.png"):
                        result = runplots.export_run_figures(folder, {})
                    self.assertEqual(result["log_dark_source"], "none")
                    self.assertEqual(result["log_slots_without_matched_dark"], 3)
                    np.testing.assert_allclose(plots.call_args.args[3][0][1], np.log10(3000.))
            self.assertEqual(path.read_bytes(), source)

    def test_explicitly_ineligible_reference_cannot_override_one_covered_dark(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "spectra_test.h5"
            with h5py.File(path, "w") as h:
                h["dark_scans/session"] = [1, 2, 3]
                h["dark_scans/label"] = [b"post", b"pre", b"manual"]
                h["dark_scans/int_us"] = [30000] * 3
                h["dark_scans/spectrum"] = [[7., 8.], [80., 81.], [75., 76.]]
            meta = {"dark_sets": [
                {"session": 1, "label": "post", "complete": True},
                {"session": 2, "label": "pre", "complete": True, "covered": False},
                {"session": 3, "label": "manual", "complete": True, "use_for_background": False}]}
            (folder / "run_metadata.json").write_text(json.dumps(meta), encoding="utf-8")
            means, name = runview.run_darks([path])
            self.assertIn("post", name)
            np.testing.assert_array_equal(means[30000], [7., 8.])
