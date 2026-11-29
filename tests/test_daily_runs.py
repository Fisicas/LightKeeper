"""Calendar, folder handoff, background window and restart regressions without attached hardware."""
import datetime as dt
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_midnight_retry_then_next_day_files_and_explicit_stop(self):
        original = self.start_run()
        self.assertIn("day_01", original.name)
        journal = lambda fp: json.loads((fp / "run_state.json").read_text())
        self.end_day()
        with patch.object(self.engine, "_try_night_background", side_effect=[False, True]) as try_bg:
            self.engine._tick_post_run()
            self.assertEqual(try_bg.call_count, 0)
            self.clock.return_value = local(6, 0)
            self.engine._tick_post_run()
            self.clock.return_value = local(6, 0, 1)
            self.engine._tick_post_run()
            self.assertEqual(try_bg.call_count, 1)
            self.clock.return_value = local(6, 0, 5)
            self.engine._tick_post_run()
            self.assertEqual(try_bg.call_count, 2)
        child = self.engine.ctx["dir"]
        self.assertEqual(self.engine.state, "STANDBY")
        self.assertIn("day_02", child.name)
        self.assertIn("_day_02.h5", self.engine.ctx["writer"]._path(0).name)
        self.assertEqual(journal(original)["next_day_dir"], child.name)
        self.assertEqual(journal(original)["status"], "closed")
        self.assertEqual(journal(child)["previous_day"], original.name)
        self.assertEqual(journal(child)["series_id"], journal(original)["series_id"])
        self.assertEqual(self.engine.ctx["t_start"].hour, 7)
        self.engine._c_stop()
        self.engine._c_finish()
        self.assertIsNone(self.engine.ctx)

    def test_window_expires_advances_and_manual_dark_suppresses_probe(self):
        self.start_run()
        self.end_day()
        self.clock.return_value = local(6, 1)
        with patch.object(self.engine, "_try_night_background") as probe:
            self.engine._tick_post_run()
            probe.assert_not_called()
        self.assertEqual(self.engine.ctx["plan"].day_index, 2)
        self.stop = local(6, 17)
        self.end_day()
        self.engine.ctx["dark_sets"].append(dict(label="manual", complete=True))
        self.clock.return_value = local(7, 0)
        with patch.object(self.engine, "_try_night_background") as probe:
            self.engine._tick_post_run()
            probe.assert_not_called()
        self.assertIsNone(self.engine.ctx)

    def test_usb650_early_probe_opt_in(self):
        self.start_run(early_sky_background=True)
        self.end_day()
        self.clock.return_value = local(5, 18)
        with patch.object(self.engine, "_try_night_background", return_value=False) as probe:
            self.engine.ctx["meta"]["device"]["model"] = "MayaPro2000"
            self.engine._tick_post_run()
            probe.assert_not_called()
            self.engine.ctx["meta"]["device"]["model"] = "USB650"
            self.engine._tick_post_run()
            probe.assert_called_once()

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
