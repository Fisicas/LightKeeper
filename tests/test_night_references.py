"""Recorder dark-state and low-light provenance tests using deterministic detector frames."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import h5py
import numpy as np

from lightkeeper import background, runview
from lightkeeper.devices import SimDevice
from lightkeeper.engine import Engine
from lightkeeper.schedule import RunPlan
from lightkeeper.storage import now_local


class TestNightReferences(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.e = eng = Engine()
        eng.dev = SimDevice()
        eng.dev.model = "USB650"
        eng.dev.max_counts = 4095
        eng.lv["sat"] = 3749
        self.level = 0.1
        def frame():
            light = 0 if eng.dev.mode == "dark" else self.level * eng.dev.int_us / 1000
            return np.full(len(eng.dev.wavelengths), 269.0 + light)
        eng.dev.scan = frame
        eng.state = "IDLE"
        for name in ("_clock_check", "_hot_from_darks"):
            patcher = patch.object(eng, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        plan = RunPlan(out_dir=str(self.folder), stop_local=(now_local() + dt.timedelta(minutes=30)).isoformat(),
                       pre_darks=False, int_ms=20, long_dark_ms=40, dark_s_per_int=0.01, burst_every_min=0)
        with patch("lightkeeper.engine.time_sync_status", return_value="test"):
            eng._c_start(plan.to_dict())
        self.run_dir = eng.ctx["dir"]
        self.addCleanup(lambda: eng._c_interrupt("test complete") if eng.ctx else None)

    def test_reuse_from_paired_folder_requires_matching_detector_and_exposure(self):
        e = self.e
        e._dark_set("pre")
        e._c_interrupt()
        pair = self.folder / "paired"
        stream = pair / "usb650"
        stream.mkdir(parents=True)
        (pair / "dual_run.json").write_text("{}")
        self.run_dir.rename(stream / self.run_dir.name)
        device, wl = e.dev.info(), e.dev.wavelengths
        found = runview.find_background(self.folder, device, wl, [20000, 20001])
        self.assertEqual(set(found["mean_counts"]), {20000})
        self.assertTrue(found["source_run"].startswith("paired/usb650/"))
        self.assertIsNone(runview.find_background(self.folder, dict(device, serial="OTHER"), wl, [20000]))
        self.assertIsNone(runview.find_background(self.folder, device, wl[::-1], [20000]))
        self.assertIsNone(runview.find_background(self.folder, device, wl, [20001]))

    def test_start_now_reuses_latest_and_writes_both_count_arrays(self):
        e = self.e
        plan = e.ctx["plan"]
        e._dark_set("pre")
        e._archive_night_spectra()
        e._c_interrupt()
        plan.reuse_background = True
        plan.save_all_frames = True
        plan.slot_s = 0.05
        with patch("lightkeeper.engine.time_sync_status", return_value="test"):
            e._c_start(plan.to_dict())
        np.testing.assert_allclose(e.darks[20000], 271)
        self.assertEqual(e.state, "STANDBY")
        self.level = 0.3
        e._begin_recording()
        e._record_slot()
        e.ctx["writer"].flush()
        files = list(e.ctx["dir"].glob("spectra_*.h5"))
        darks, source = runview.run_darks(files)
        self.assertIn("night", source)
        np.testing.assert_allclose(darks[20000], 271)
        with h5py.File(files[0]) as h:
            for table, key in (("blocks", "mean"), ("burst", "spectrum")):
                np.testing.assert_allclose(h[table][key][0], 275)
                np.testing.assert_allclose(h[table][key + "_corrected"][0], 4)
                self.assertEqual(h[table]["background_matched"][0], 1)
        unmatched = e._with_background(dict(int_us=20001, mean=np.array([275.0])), "mean")
        self.assertFalse(unmatched["background_matched"])
        self.assertTrue(np.isnan(unmatched["mean_corrected"]).all())

    def test_raw_open_port_archive_and_later_covered_reference(self):
        e = self.e
        e.set_state("POST_RUN")
        e._archive_night_spectra()
        s = e.ctx["dark_sets"][-1]
        self.assertFalse(s["covered"])
        self.assertTrue(s["complete"])
        self.assertEqual(s["label"], "night")
        self.assertFalse(s["use_for_background"])
        self.assertFalse(e.ctx["meta"]["background_notification"]["use_for_background"])
        self.assertFalse(e.darks)
        files = list(self.run_dir.glob("spectra_*.h5"))
        self.assertEqual(runview.run_darks(files), ({}, "none"))
        with h5py.File(files[0]) as f:
            self.assertNotIn("dark_scans", f)
            g = f["night_spectra"]
            self.assertFalse(g.attrs["use_for_background"])
            self.assertFalse(g.attrs["covered"])
            np.testing.assert_allclose(g["spectrum"][g["int_us"][:] == 20_000], 271.0)
        e._dark_set("post")
        darks, source = runview.run_darks(files)
        self.assertIn("post", source)
        np.testing.assert_allclose(darks[20_000], 269.0)
        self.assertEqual(e.ctx["meta"]["dark_sets"][0]["label"], "night")

    def test_bright_early_sky_probe_rejected_but_raw_capture_records_it(self):
        e = self.e
        e.set_state("POST_RUN")
        self.level = 50
        original = e.dev.int_us
        self.assertFalse(e._sky_is_dim())
        self.assertEqual(e.dev.int_us, original)
        self.assertFalse(e.ctx["dark_sets"])
        e._archive_night_spectra()
        self.assertTrue(e.ctx["dark_sets"][0]["complete"])
        self.assertFalse(e.darks)

    def test_device_failure_leaves_partial_raw_rows_archived_and_ineligible(self):
        e = self.e
        e.set_state("POST_RUN")
        original = e._scan
        def changing():
            if e.state == "DARK" and e.dev.int_us == 40_000:
                raise RuntimeError("lost connection")
            return original()
        e._scan = changing
        with self.assertRaisesRegex(RuntimeError, "lost connection"):
            e._archive_night_spectra()
        self.assertFalse(e.ctx["dark_sets"][0]["complete"])
        files = list(self.run_dir.glob("spectra_*.h5"))
        with h5py.File(files[0], "r") as h:
            self.assertGreater(len(h["night_spectra/session"]), 0)
        self.assertEqual(runview.run_darks(files), ({}, "none"))
        self.assertFalse(e.darks)
        self.assertNotIn("background_notification", e.ctx["meta"])
        self.assertEqual(e.dev.int_us, 20_000)

    def test_pause_with_confirmed_cover_and_uncover(self):
        e = self.e
        e._begin_recording()
        seg = e.ctx["segment"]
        e._c_pause_dark()
        self.assertEqual(e.state, "AWAIT_COVER")
        e._c_continue()
        self.assertEqual(e.state, "AWAIT_COVER")
        e._c_collect_dark()
        self.assertEqual(e.state, "AWAIT_UNCOVER")
        self.assertFalse(e.ctx["uncovered"])
        self.assertEqual(e.ctx["dark_sets"][0]["label"], "manual")
        self.assertEqual(e.ctx["n_slots"], 0)
        e._c_continue()
        self.assertEqual(e.state, "RECORDING")
        e._c_continue()
        self.assertEqual(e.state, "RECORDING")
        self.assertEqual(e.ctx["segment"], seg + 1)
        self.assertTrue(e.ctx["uncovered"])
        e._c_pause_dark()
        e._c_cancel_dark()
        self.assertEqual(e.state, "RECORDING")
        self.assertEqual(len(e.ctx["dark_sets"]), 1)

    def test_late_folder_request_never_finalizes_waiting_day(self):
        e = self.e
        e.set_state("POST_RUN")
        e._c_pause_dark("earlier run")
        with patch.object(e, "_acquire_late_dark", create=True) as acquire:
            e._c_collect_dark()
            acquire.assert_called_once_with("earlier run")
        self.assertEqual(e.state, "AWAIT_UNCOVER")
        e._c_continue()
        self.assertEqual(e.state, "POST_RUN")
        self.assertEqual(e.ctx["dark_sets"], [])

    def test_failed_manual_post_capture_allows_retry_after_uncover(self):
        e = self.e
        e.set_state("POST_RUN")
        e._c_pause_dark()
        with patch.object(e, "_dark_set", side_effect=RuntimeError("read failed")):
            with self.assertRaises(RuntimeError):
                e._c_collect_dark()
        self.assertEqual(e.state, "AWAIT_UNCOVER")
        e._c_continue()
        self.assertEqual(e.state, "POST_RUN")
        e._c_pause_dark()
        self.assertEqual(e.state, "AWAIT_COVER")

    def test_late_covered_takes_precedence_over_the_uncovered_set(self):
        e = self.e
        e.set_state("POST_RUN")
        e._archive_night_spectra()
        with h5py.File(self.run_dir / "spectra_late_01.h5", "w") as sidecar:
            sidecar["dark_scans/session"] = [1234567890123]
            sidecar["dark_scans/label"] = [b"late_covered"]
            sidecar["dark_scans/int_us"] = [20_000]
            sidecar["dark_scans/spectrum"] = [np.full(len(e.dev.wavelengths), 267.0)]
        darks, source = runview.run_darks(sorted(self.run_dir.glob("spectra_*.h5")))
        self.assertIn("late covered", source)
        np.testing.assert_allclose(darks[20_000], 267.0)

    def test_recovery_from_long_dark_resumes_the_journaled_science_exposure(self):
        e = self.e
        e._begin_recording()
        science_us = e.dev.int_us
        e._c_pause_dark()
        e.set_state("DARK")
        e.dev.set_int(40_000)
        self.assertNotEqual(e.dev.int_us, science_us)
        e._c_interrupt("test interruption during a long dark")
        e._c_resume(self.run_dir)
        self.assertEqual(e.state, "AWAIT_UNCOVER")
        self.assertEqual(e.dev.int_us, science_us)
        # Even a device that lost its setting before uncover must return to the science integration.
        e.dev.set_int(40_000)
        e._c_continue()
        self.assertEqual(e.state, "RECORDING")
        self.assertEqual(e.dev.int_us, science_us)
        self.assertNotIn("dark_resume_int_us", e.ctx)

    def test_late_correction_keeps_pre_post_drift_and_late_noise_floor(self):
        import json

        folder = self.folder / "closed"
        folder.mkdir()
        (folder / "run_state.json").write_text(json.dumps({"dark_sets": [
            {"session": 1, "label": "pre", "complete": True},
            {"session": 2, "label": "post", "complete": True}]}))
        source = folder / "spectra_test.h5"
        with h5py.File(source, "w") as h:
            h["dark_scans/session"] = [1, 2, 1000, 1000]
            h["dark_scans/label"] = [b"pre", b"post", b"late_covered", b"late_covered"]
            h["dark_scans/int_us"] = [20_000] * 4
            h["dark_scans/spectrum"] = [[269, 269], [274, 274], [267, 265], [267, 269]]
        means, floors, label = runview.log_display_darks([source])
        self.assertIn("late covered", label)
        np.testing.assert_allclose(means[20_000], [267, 267])
        np.testing.assert_allclose(floors[20_000], [10, 5 * np.sqrt(8)])

    def test_invalid_and_saturated_probes_rejected(self):
        w = np.ones(10, dtype=bool)
        for values in (np.full(10, np.nan), np.full(10, 4000)):
            with self.assertRaises(background.BrightBackground):
                background.screen_counts(values, values, w, 4095, 3749)
