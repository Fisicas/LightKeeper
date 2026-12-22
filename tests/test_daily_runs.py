"""Calendar, folder handoff, background window and restart regressions without attached hardware."""
import datetime as dt
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from lightkeeper import runview
from lightkeeper.devices import SIM_ID
from lightkeeper.engine import Engine
from lightkeeper.schedule import RunPlan, first_day_label, following_day, next_label, night_background_window, sun_events
from lightkeeper.storage import LOCAL_TZ


def local(day, hour, minute=0):
    return dt.datetime(2026, 11, day, hour, minute, tzinfo=LOCAL_TZ)


class TestDailyRuns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        for context in (patch.dict(os.environ, LIGHTKEEPER_HOME=str(self.folder / "settings")),
                        patch("lightkeeper.engine.Engine._clock_check"),
                        patch("lightkeeper.engine.time_sync_status", return_value="simulated"),
                        patch("lightkeeper.engine.prevent_sleep"),
                        patch("lightkeeper.runplots.export_run_figures", return_value={}),
                        patch("lightkeeper.engine.runview.summarize", return_value={"slots":{"recorded":0},"integration_changes":[]})):
            context.start()
            self.addCleanup(context.stop)
        self.start, self.stop = local(5, 7), local(5, 17)
        self.clock = patch("lightkeeper.engine.now_local", return_value=self.start).start()
        self.addCleanup(patch.stopall)
        self.engine = Engine()
        self.engine._c_connect(SIM_ID)
        self.addCleanup(self.cleanup_engine)

    def cleanup_engine(self):
        if self.engine.ctx and not self.engine.ctx["writer"].closed:
            self.engine.ctx["writer"].close()
        self.engine._shutdown()

    def start_run(self, **kw):
        args = dict(run_days=2, label="canopy", out_dir=str(self.folder), start_now=False,
                    start_local=self.start.isoformat(), stop_local=self.stop.isoformat(),
                    int_ms=8, pre_darks=False, auto_background=True, post_darks=True,
                    burst_every_min=0, long_dark_ms=0, dark_s_per_int=.01)
        self.engine._c_start(RunPlan(**(args | kw)).to_dict())
        return self.engine.ctx["dir"]

    def end_day(self):
        self.clock.return_value = self.stop
        self.engine._end_recording()
        self.engine.ctx["meta"]["recording_end_local"] = self.stop.isoformat()
        self.assertEqual(self.engine.state, "POST_RUN")

    def test_midnight_countdown_then_raw_archive_and_next_day(self):
        original = self.start_run()
        self.assertIn("day_01", original.name)
        journal = lambda fp: json.loads((fp / "run_state.json").read_text())
        self.end_day()
        self.engine._tick_post_run()
        self.assertEqual(self.engine.state, "POST_RUN")
        self.clock.return_value = local(6, 0)
        self.engine._tick_post_run()
        self.assertEqual(self.engine.state, "NIGHT_PROMPT")
        deadline = self.engine.ctx["night_prompt_deadline"]
        self.assertEqual(deadline, local(6, 0, 10).timestamp())
        self.clock.return_value = local(6, 0, 9)
        self.engine._tick_post_run()
        self.assertEqual(self.engine.ctx["dark_sets"], [])
        self.clock.return_value = local(6, 0, 10)
        self.engine._c_night_decision(str(original), deadline, True)  # Too late to request a covered dark.
        records = journal(original)["dark_sets"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["consent"], "timeout")
        self.assertTrue(records[0]["complete"])
        child = self.engine.ctx["dir"]
        self.assertEqual(self.engine.state, "STANDBY")
        self.assertIn("day_02", child.name)
        self.assertIn("_day_02.h5", self.engine.ctx["writer"]._path(0).name)
        self.assertEqual(journal(original)["next_day_dir"], child.name)
        self.assertEqual(journal(original)["status"], "closed")
        self.assertEqual(journal(child)["previous_day"], original.name)
        self.assertEqual(journal(child)["series_id"], journal(original)["series_id"])
        self.assertEqual(self.engine.ctx["t_start"].hour, 7)
        ref = json.loads((child / "inherited_dark.json").read_text())
        self.assertFalse(ref["covered"])
        self.assertEqual(ref["label"], "night")
        self.assertEqual(ref["source_run"], original.name)
        import h5py
        frames = []
        for path in original.glob("spectra_*.h5"):
            with h5py.File(path) as data:
                if "night_spectra" in data:
                    g = data["night_spectra"]
                    frames.extend(g["spectrum"][:][g["int_us"][:] == 8000])
        np.testing.assert_allclose(self.engine.darks[8000], np.mean(frames, axis=0, dtype=float))
        self.engine._c_stop()
        self.engine._c_finish()
        self.assertIsNone(self.engine.ctx)

    def test_missed_night_retains_original_reference_on_restart_and_replay(self):
        first = self.start_run(run_days=3, int_ms=50, backoff_step_ms=0)
        self.end_day()
        self.clock.return_value = local(6, 0)
        self.engine._tick_post_run()
        self.clock.return_value = local(6, 0, 10)
        self.engine._tick_post_run()
        second = self.engine.ctx["dir"]
        expected = self.engine.darks[50000].copy()
        first.rename(first.with_name("offline"))
        self.stop = local(6, 17)
        self.end_day()
        self.clock.return_value = local(7, 1)
        self.engine._tick_post_run()
        third = self.engine.ctx["dir"]
        ref = json.loads((third / "inherited_dark.json").read_text())
        self.assertTrue(ref["fallback"])
        self.assertEqual(ref["source_run"], first.name)
        self.assertEqual(ref["previous_day"], second.name)
        np.testing.assert_array_equal(self.engine.darks[50000], expected)
        self.engine._c_interrupt()
        self.engine._shutdown()
        self.engine = Engine()
        self.engine._c_connect(SIM_ID)
        self.engine._c_resume(third)
        np.testing.assert_array_equal(self.engine.darks[50000], expected)
        self.clock.return_value = local(7, 7)
        self.engine._begin_recording()
        self.engine._record_slot()
        self.engine._c_interrupt()
        replay = runview.load_run(third)
        self.assertIn("last good open-port night background", replay["dark_source"])
        _, rate, counts = replay["spectra"][0]
        np.testing.assert_allclose(rate, (counts - expected) / 0.05, rtol=1e-6)

    def test_new_night_replaces_previous_reference(self):
        self.start_run(run_days=3)
        for day in (5, 6):
            source = self.engine.ctx["dir"]
            self.stop = local(day, 17)
            self.end_day()
            self.clock.return_value = local(day + 1, 0)
            self.engine._tick_post_run()
            self.clock.return_value = local(day + 1, 0, 10)
            self.engine._tick_post_run()
            ref = json.loads((self.engine.ctx["dir"] / "inherited_dark.json").read_text())
            self.assertEqual(ref["source_run"], source.name)
            self.assertFalse(ref["fallback"])

    def test_window_expires_advances_and_manual_dark_suppresses_probe(self):
        self.start_run()
        self.end_day()
        self.clock.return_value = local(6, 1)
        with patch.object(self.engine, "_archive_night_spectra") as probe:
            self.engine._tick_post_run()
            probe.assert_not_called()
        self.assertEqual(self.engine.ctx["plan"].day_index, 2)
        self.stop = local(6, 17)
        self.end_day()
        self.engine.ctx["dark_sets"].append(dict(label="manual", complete=True))
        self.clock.return_value = local(7, 0)
        with patch.object(self.engine, "_archive_night_spectra") as probe:
            self.engine._tick_post_run()
            probe.assert_not_called()
        self.assertIsNone(self.engine.ctx)

    def test_usb650_early_probe_opt_in(self):
        self.start_run(early_sky_background=True)
        self.end_day()
        self.clock.return_value = local(5, 18)
        with patch.object(self.engine, "_sky_is_dim", return_value=False) as probe:
            self.engine.ctx["meta"]["device"]["model"] = "MayaPro2000"
            self.engine._tick_post_run()
            probe.assert_not_called()
            self.engine.ctx["meta"]["device"]["model"] = "USB650"
            self.engine._tick_post_run()
            probe.assert_called_once()

    def test_restart_keeps_deadline_and_decline_archives_once(self):
        first = self.start_run()
        self.end_day()
        self.clock.return_value = local(6, 0)
        self.engine._tick_post_run()
        deadline = self.engine.ctx["night_prompt_deadline"]
        self.engine._c_interrupt()
        self.clock.return_value = local(6, 0, 5)
        self.engine._c_resume(first)
        self.assertEqual(self.engine.state, "NIGHT_PROMPT")
        self.assertEqual(self.engine.ctx["night_prompt_deadline"], deadline)
        self.engine._c_night_decision("wrong run", deadline, True)
        self.engine._c_night_decision(str(first), deadline - 60, True)
        self.assertEqual(self.engine.state, "NIGHT_PROMPT")
        self.engine._c_night_decision(str(first), deadline, False)
        self.engine._c_night_decision(str(first), deadline, False)
        records = json.loads((first / "run_state.json").read_text())["dark_sets"]
        self.assertEqual([(r["label"], r["consent"]) for r in records], [("night", "declined")])
        self.assertEqual(self.engine.state, "STANDBY")

    def test_yes_waits_for_physical_confirmation_and_uncover(self):
        first = self.start_run()
        self.end_day()
        self.clock.return_value = local(6, 0)
        self.engine._tick_post_run()
        self.engine._c_night_decision(str(first), self.engine.ctx["night_prompt_deadline"], True)
        self.assertEqual(self.engine.state, "AWAIT_COVER")
        self.assertEqual(self.engine.ctx["dark_sets"], [])
        self.engine._c_interrupt()
        self.clock.return_value = local(6, 0, 12)
        self.engine._c_resume(first)
        self.assertEqual(self.engine.state, "AWAIT_COVER")
        self.engine._c_collect_dark()
        self.assertEqual(self.engine.state, "AWAIT_UNCOVER")
        records = self.engine.ctx["dark_sets"]
        self.assertEqual([(r["label"], r["use_for_background"]) for r in records], [("post", True)])
        expected = self.engine.darks[8_000].copy()
        self.engine._c_continue()
        self.assertEqual(self.engine.state, "STANDBY")
        np.testing.assert_allclose(self.engine.darks[8_000], expected, rtol=1e-6, atol=1e-5)

    def test_post_dark_carries_to_next_day_and_manual_dark_supersedes_it(self):
        first = self.start_run(int_ms=50, auto_background=False)
        self.end_day()
        self.engine._c_pause_dark()
        self.assertEqual(self.engine.state, "AWAIT_COVER")
        self.engine._c_collect_dark()
        self.assertEqual(self.engine.state, "AWAIT_UNCOVER")
        expected = self.engine.darks[50_000].copy()
        record, = self.engine.ctx["dark_sets"]
        self.assertEqual(record["label"], "post")
        self.assertTrue(record["complete"])

        with patch.object(self.engine, "emit", wraps=self.engine.emit) as emit:
            self.engine._c_continue()
        self.assertEqual(self.engine.state, "STANDBY")
        child = self.engine.ctx["dir"]
        self.assertNotEqual(child, first)
        self.assertEqual(self.engine.ctx["dark_sets"], [])
        np.testing.assert_allclose(self.engine.darks[50_000], expected, rtol=1e-6, atol=1e-5)
        kinds = [call.args[0] for call in emit.call_args_list]
        for kind in ("darks", "hot_pixels"):
            self.assertLess(kinds.index("run"), kinds.index(kind))
            event, = [call.kwargs for call in emit.call_args_list if call.args == (kind,)]
            self.assertTrue(event["inherited"])
            if kind == "darks":
                self.assertIn(first.name, event["source"])

        reference = json.loads((child / "inherited_dark.json").read_text())
        self.assertEqual(reference["source_run"], first.name)
        self.assertEqual(reference["session"], record["session"])
        self.assertEqual(reference["acquired_local"], record["end_local"])
        np.testing.assert_allclose(reference["mean_counts"]["50000"], expected, rtol=1e-6, atol=1e-5)
        floor = np.asarray(reference["floor_counts"]["50000"])
        self.assertEqual(floor.shape, expected.shape)
        self.assertTrue(np.isfinite(floor).all() and (floor >= 0).all())
        self.assertIsInstance(reference["hot_pixels"], dict)

        self.engine._c_interrupt()
        self.engine._shutdown()
        self.engine = Engine()
        self.engine._c_connect(SIM_ID)
        self.engine._c_resume(child)
        self.assertEqual(self.engine.state, "STANDBY")
        np.testing.assert_allclose(self.engine.darks[50_000], expected, rtol=1e-6, atol=1e-5)

        self.engine._c_pause_dark()
        with patch.object(self.engine, "emit", wraps=self.engine.emit) as emit:
            self.engine._c_collect_dark()
            self.engine._c_continue()
        self.assertEqual(self.engine.state, "STANDBY")
        manual, = self.engine.ctx["dark_sets"]
        self.assertEqual(manual["label"], "manual")
        self.assertTrue(manual["complete"])
        event, = [call.kwargs for call in emit.call_args_list if call.args == ("darks",)]
        self.assertFalse(event.get("inherited", False))
        np.testing.assert_array_equal(self.engine.darks[50_000].astype(np.float32), event["darks"][50_000])

    def test_archived_day_uses_inherited_reference_at_exact_integration_only(self):
        first = self.start_run(int_ms=50, auto_background=False, backoff_step_ms=0)
        self.end_day()
        self.engine._c_post_dark()
        self.engine._c_continue()
        child = self.engine.ctx["dir"]
        self.clock.return_value = local(6, 7)
        self.engine._begin_recording()
        self.engine._record_slot()
        self.engine._set_int(40_000, "unmatched test exposure")
        self.engine._record_slot()
        self.engine._c_interrupt()
        first.rename(first.with_name("moved_after_acquisition"))

        recorded = runview.load_run(child)
        self.assertIn(first.name, recorded["dark_source"])
        self.assertEqual(set(recorded["darks"]), {50_000})
        for slot, (_, rate, counts) in zip(recorded["slots"], recorded["spectra"], strict=True):
            if slot["int_ms"] == 50:
                np.testing.assert_allclose(rate, (counts - recorded["darks"][50_000]) / 0.05, rtol=1e-6)
            else:
                self.assertEqual(slot["int_ms"], 40)
                np.testing.assert_allclose(rate, counts / 0.04, rtol=1e-6)
                self.assertTrue(np.isnan(slot["bg"]))
        means, floors, source = runview.log_display_darks(recorded_file for recorded_file in child.glob("spectra_*.h5"))
        self.assertEqual(source, recorded["dark_source"])
        self.assertEqual(set(means), set(floors))

    def test_restart_after_timeout_retries_failed_raw_capture_without_new_consent(self):
        first = self.start_run()
        self.end_day()
        self.clock.return_value = local(6, 0)
        self.engine._tick_post_run()
        self.engine._c_interrupt()
        self.clock.return_value = local(6, 0, 12)
        with patch.object(self.engine, "_archive_night_spectra", side_effect=RuntimeError("device busy")) as capture:
            self.engine._c_resume(first)
            self.engine._tick_post_run()
            capture.assert_called_once()
        self.assertEqual(self.engine.state, "POST_RUN")
        self.clock.return_value = local(6, 0, 13)
        self.engine._tick_post_run()
        self.assertEqual(self.engine.state, "STANDBY")
        records = json.loads((first / "run_state.json").read_text())["dark_sets"]
        self.assertEqual([(r["label"], r["consent"]) for r in records], [("night", "timeout")])

    def test_cancel_after_yes_requires_operator_to_confirm_open_then_saves_raw(self):
        first = self.start_run()
        self.end_day()
        self.clock.return_value = local(6, 0)
        self.engine._tick_post_run()
        self.engine._c_pause_dark()  # A stale, unscoped command from the post-run screen.
        self.assertEqual(self.engine.state, "NIGHT_PROMPT")
        self.engine._c_night_decision(str(first), self.engine.ctx["night_prompt_deadline"], True)
        self.engine._c_cancel_dark()
        self.assertEqual(self.engine.state, "STANDBY")
        records = json.loads((first / "run_state.json").read_text())["dark_sets"]
        self.assertEqual([(r["label"], r["consent"]) for r in records], [("night", "cover_cancelled")])

    def test_completed_night_notice_replayed_without_recapture(self):
        for notice_already_saved in (False, True):
            with self.subTest(notice_already_saved=notice_already_saved):
                self.clock.return_value = self.start
                first = self.start_run(run_days=1, label=f"overnight_{int(notice_already_saved)}")
                self.end_day()
                self.clock.return_value = local(6, 0)
                self.engine._tick_post_run()
                self.clock.return_value = local(6, 0, 10)
                self.engine.ctx["night_answer"] = "timeout"
                self.engine._dark_set("night")  # All rows and the complete journal are on disk.
                record, = self.engine.ctx["dark_sets"]
                if notice_already_saved:
                    self.engine._notify_night_saved(record)
                self.engine._c_interrupt()
                with (patch.object(self.engine, "emit", wraps=self.engine.emit) as emit,
                      patch.object(self.engine, "_archive_night_spectra") as capture):
                    self.engine._c_resume(first)
                capture.assert_not_called()
                notices = [call.kwargs for call in emit.call_args_list if call.args == ("background_notification",)]
                notice, = notices
                self.assertEqual(notice["acquired_local"], record["end_local"])
                self.assertEqual(notice["session"], record["session"])
                self.assertFalse(notice["use_for_background"])
                meta = json.loads((first / "run_metadata.json").read_text())
                self.assertEqual(meta["background_notification"], notice)
                self.assertEqual(meta["dark_sets"], [record])

    def test_crash_between_cover_confirmation_and_acquisition_requires_uncover(self):
        first = self.start_run()
        self.end_day()
        self.clock.return_value = local(6, 0)
        self.engine._tick_post_run()
        self.engine._c_night_decision(str(first), self.engine.ctx["night_prompt_deadline"], True)
        with patch.object(self.engine, "_c_post_dark"):
            self.engine._c_collect_dark()  # Stop immediately after journaling the operator's confirmation.
        self.engine._c_interrupt()
        self.clock.return_value = local(6, 7)
        self.engine._c_resume(first)
        self.assertEqual(self.engine.state, "AWAIT_UNCOVER")
        self.assertEqual(self.engine.ctx["dir"], first)
        self.assertFalse(self.engine.ctx["uncovered"])
        self.engine._c_continue()
        self.assertEqual(self.engine.ctx["plan"].day_index, 2)

    def test_last_attended_night_waits_for_fiber_reconnection(self):
        first = self.start_run(run_days=1)
        self.end_day()
        self.clock.return_value = local(6, 0)
        self.engine._tick_post_run()
        self.engine._c_night_decision(str(first), self.engine.ctx["night_prompt_deadline"], True)
        self.engine._c_collect_dark()
        self.assertEqual(self.engine.state, "AWAIT_UNCOVER")
        self.engine._c_continue()
        self.assertIsNone(self.engine.ctx)

    def test_resume_before_handoff_after_user_covered_port(self):
        first = self.start_run()
        self.end_day()
        self.engine._c_post_dark()
        self.assertEqual(self.engine.state, "AWAIT_UNCOVER")
        self.engine._c_interrupt()
        self.engine._c_resume(first)
        self.assertEqual(self.engine.state, "AWAIT_UNCOVER")
        self.assertEqual(self.engine.ctx["dir"], first)
        self.engine._c_continue()
        self.assertEqual(self.engine.ctx["plan"].day_index, 2)
        self.assertEqual(self.engine.state, "STANDBY")

    def test_retry_rollover_reuses_child_journal(self):
        first = self.start_run()
        self.end_day()
        self.engine._c_finish()
        child = self.engine.ctx["dir"]
        self.engine.ctx["writer"].close()
        self.engine.ctx = None
        st = json.loads((first / "run_state.json").read_text())
        st.update(status="open", phase="ROLLOVER")
        (first / "run_state.json").write_text(json.dumps(st))
        self.engine._c_resume(first)
        self.assertEqual(self.engine.state, "ROLLOVER")
        self.engine._advance_day()
        self.assertEqual(self.engine.ctx["dir"], child)
        self.assertEqual(self.engine.ctx["segment"], 1)
        self.assertEqual(len(list(self.folder.glob("*day_02*"))), 1)

    def test_rollover_follows_confirmed_data_volume(self):
        location = dict(path=str(self.folder), filesystem_uuid="test-uuid", relative_path="data")
        with patch("lightkeeper.engine.resolve_path", return_value=self.folder):
            first = self.start_run(out_dir_location=location)
            self.end_day()
            with patch.object(self.engine, "_advance_day"):
                self.engine._c_finish()
        new_root = self.folder / "remounted"
        new_root.mkdir()
        expected = self.engine.ctx["next_day_dir"]
        with patch("lightkeeper.engine.resolve_path", return_value=None), self.assertRaises(OSError):
            self.engine._advance_day()
        with patch("lightkeeper.engine.resolve_path", return_value=new_root):
            with self.assertRaises(OSError):
                self.engine._advance_day()
            first.rename(new_root / first.name)
            self.engine._advance_day()
        self.assertEqual(self.engine.ctx["dir"], new_root / expected)
        self.assertFalse((self.folder / expected).exists())

    def test_stop_cancels_remaining_days_and_keeps_completed_file(self):
        first = self.start_run(run_days=4)
        self.engine._begin_recording()
        self.engine._c_stop()
        self.engine._record_slot()
        self.assertEqual(self.engine.state, "POST_RUN")
        self.engine._c_post_dark()
        self.assertIsNone(self.engine.ctx)
        self.assertEqual(len(list(self.folder.glob("*day_*"))), 1)
        state = json.loads((first / "run_state.json").read_text())
        self.assertTrue(state["series_cancelled"])
        self.assertEqual(state["status"], "closed")

    def test_outage_skips_expired_windows_without_extending_series(self):
        self.start_run(run_days=4)
        self.end_day()
        self.clock.return_value = local(8, 5)
        self.engine._tick_post_run()
        while self.engine.state == "ROLLOVER":
            self.engine._advance_day()
        self.assertEqual(self.engine.ctx["plan"].day_index, 4)
        self.assertEqual(self.engine.ctx["t_start"], local(8, 7))
        self.assertEqual(len(list(self.folder.glob("*day_*"))), 2)

    def test_covered_dark_carries_across_missed_days(self):
        self.start_run(run_days=4, auto_background=False)
        self.end_day()
        self.engine._c_post_dark()
        self.assertEqual(self.engine.state, "AWAIT_UNCOVER")
        self.assertIn(8_000, self.engine.darks)
        self.clock.return_value = local(8, 5)
        self.engine._c_continue()
        while self.engine.state == "ROLLOVER":
            self.engine._advance_day()
        self.assertEqual(self.engine.ctx["plan"].day_index, 4)
        self.assertIn(8000, self.engine.darks)
        self.assertTrue(json.loads((self.engine.ctx["dir"] / "inherited_dark.json").read_text())["fallback"])

    def test_slow_report_allows_next_day_slots_and_drains_before_close(self):
        first = self.start_run()
        self.end_day()
        first_report = threading.Event()
        release = threading.Event()
        final_report = threading.Event()
        order = []

        def gated_export(folder, meta, *, files):
            order.append(folder)
            if folder == first:
                first_report.set()
                if not release.wait(10):
                    raise TimeoutError("Day 2 could not acquire while the first report was open")
            else:
                final_report.set()
            return {"test": folder.name}

        with patch("lightkeeper.runplots.export_run_figures", side_effect=gated_export):
            try:
                self.engine._c_finish()
                self.assertTrue(first_report.wait(2))
                self.assertEqual(self.engine.state, "STANDBY")
                self.assertFalse((first / "run_summary.json").exists())
                second = self.engine.ctx["dir"]
                self.clock.return_value = local(6, 7)
                self.engine._begin_recording()
                self.engine._record_slot()
                self.assertEqual(self.engine.ctx["n_slots"], 1)
                self.engine._c_stop()
                self.engine._record_slot()
                finisher = threading.Thread(target=self.engine._c_finish)
                finisher.start()
                self.assertFalse(final_report.wait(0.1))
                self.assertTrue(finisher.is_alive())
            finally:
                release.set()
            finisher.join(5)
            self.assertFalse(finisher.is_alive())
        self.assertIsNone(self.engine.ctx)
        self.assertEqual(order, [first, second])
        for day in (first, second):
            summary = json.loads((day / "run_summary.json").read_text())
            self.assertEqual(summary["spectrograms"]["test"], day.name)
            self.assertEqual((day / "events.csv").read_text().count(",run_summary,"), 1)

    def test_direct_resume_requeues_unfinished_report_from_prior_process(self):
        first = self.start_run()
        self.end_day()
        self.engine._c_finish()
        second = self.engine.ctx["dir"]
        self.engine._c_interrupt()
        self.engine._shutdown()
        # Simulate an old recorder which crashed while its report was running.
        (first / "run_summary.json").unlink()
        self.engine = Engine()
        self.engine._c_connect(SIM_ID)
        self.engine._c_resume(second)
        self.engine._wait_for_reports()
        self.assertTrue((first / "run_summary.json").is_file())
        self.assertFalse((second / "run_summary.json").is_file())
        self.assertEqual(self.engine.state, "STANDBY")

    def test_last_day_with_no_qualifying_light_remains_available(self):
        self.start_run(run_days=1)
        self.end_day()
        self.clock.return_value = local(6, 1)
        self.engine._tick_post_run()
        self.assertEqual(self.engine.state, "POST_RUN")
        self.assertTrue(self.engine.ctx["night_window_reported"])
        self.engine._c_post_dark()
        self.assertIsNone(self.engine.ctx)

    def test_resuming_registered_child_repairs_matching_predecessor(self):
        first = self.start_run()
        self.end_day()
        self.engine._c_finish()
        child = self.engine.ctx["dir"]
        self.engine._c_interrupt()
        state_path = first / "run_state.json"
        journal = json.loads(state_path.read_text())
        journal.update(status="open", phase="ROLLOVER")
        state_path.write_text(json.dumps(journal))
        self.engine._c_resume(child)
        self.assertEqual(json.loads(state_path.read_text())["status"], "closed")
        journal["series_id"] = "unrelated"
        state_path.write_text(json.dumps(journal))
        self.engine._close_predecessor(child, json.loads((child / "run_state.json").read_text()))
        self.assertEqual(json.loads(state_path.read_text())["status"], "open")

    def test_failed_pre_dark_waits_for_operator_to_uncover(self):
        with patch.object(self.engine, "_dark_set", side_effect=RuntimeError("simulated failure")):
            folder = self.start_run(pre_darks=True)
        self.assertEqual(self.engine.state, "AWAIT_UNCOVER")
        self.engine._c_interrupt()
        self.engine._c_resume(folder)
        self.assertEqual(self.engine.state, "AWAIT_UNCOVER")
        self.engine._c_continue()
        self.assertEqual(self.engine.state, "RECORDING")

    def test_labels_dst_and_solar_recalculation(self):
        self.assertEqual(first_day_label("forest day 8"), "forest day 08")
        self.assertEqual(next_label("forest_day_009"), "forest_day_010")
        self.assertEqual(next_label("forest"), "forest")
        first = dt.datetime(2026, 10, 31, 7, tzinfo=LOCAL_TZ)
        stop = first.replace(hour=18)
        p = RunPlan(run_days=3, start_now=False, start_local=first.isoformat(), stop_local=stop.isoformat())
        nextp = following_day(p, first, stop)
        self.assertEqual(nextp.start_dt().hour, 7)
        self.assertEqual(nextp.start_dt().timestamp()-first.timestamp(), 25*3600)
        p.start_event, p.stop_event, p.site_lat, p.site_lon = "sunrise", "sunset", 34, -84
        p.start_offset_min, p.stop_offset_min = -10, 20
        ev0 = sun_events(first.date(), 34, -84)
        ev1 = sun_events(first.date()+dt.timedelta(days=1), 34, -84)
        nextp = following_day(p, ev0["sunrise"]-dt.timedelta(minutes=10), ev0["sunset"]+dt.timedelta(minutes=20))
        self.assertEqual(nextp.start_dt(), ev1["sunrise"]-dt.timedelta(minutes=10))
        self.assertEqual(nextp.stop_dt(), ev1["sunset"]+dt.timedelta(minutes=20))
        self.assertEqual(night_background_window(local(6, 0, 5))[0].date(), local(6, 0).date())
