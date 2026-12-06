"""Two days through recorder IPC and a late dark while the next day is armed."""
import datetime as dt
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lightkeeper import procs
from lightkeeper.schedule import RunPlan
from lightkeeper.storage import now_local
from tests.test_recorder_resume import Client


class SeriesRecorder(unittest.TestCase):
    def test_rollover_reattach_and_covered_dark_for_previous_day(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "LIGHTKEEPER_HOME": str(Path(td) / "home"), "QT_QPA_PLATFORM": "offscreen",
            "LIGHTKEEPER_AUTOCONNECT": "0", "LIGHTKEEPER_NO_INSTALL": "1", "LIGHTKEEPER_WATCHDOG": "0"
        }):
            deadline = now_local() + dt.timedelta(seconds=30)
            plan = RunPlan(label="canopy", out_dir=str(Path(td) / "runs"), stop_local=deadline.isoformat(),
                           run_days=2, pre_darks=False, post_darks=True, auto_background=False,
                           int_ms=8, long_dark_ms=0, burst_every_min=0, dark_s_per_int=0.01, flush_s=1)
            plan_path = Path(td) / "plan.json"
            procs.write_json_atomic(plan_path, plan.to_dict())
            args = [sys.executable, "-X", "utf8", str(procs.ENTRY), "--recorder", "--serial", "SIM0001",
                    "--plan", str(plan_path)]
            proc = subprocess.Popen(args, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            client = None
            try:
                client = Client(procs, "SIM0001")

                def phase(s):
                    return client.wait(lambda e: e.get("type") == "state" and e["state"] == s, 45)

                client.wait(lambda e: e["type"] == "slot", 40)
                client.link.send("pause_dark")
                phase("AWAIT_COVER")
                client.link.send("cancel_dark")
                phase("RECORDING")
                phase("POST_RUN")
                client.link.send("pause_dark")
                phase("AWAIT_COVER")
                client.link.send("collect_dark")
                phase("AWAIT_UNCOVER")
                client.link.send("continue")
                event = client.wait(lambda e: e["type"] == "day_closed", 45)
                self.assertTrue(event["post_dark_saved"])
                first, second = Path(event["dir"]), Path(event["next_dir"])
                self.assertIn("day_01", first.name)
                self.assertIn("day_02", second.name)
                client.close()
                client = Client(procs, "SIM0001")
                self.assertEqual(Path(client.snapshot["run"]["dir"]), second)
                self.assertEqual(client.snapshot["history"], [])
                self.assertIn(8_000, client.snapshot["darks"])
                self.assertIn(first.name, client.snapshot["dark_source"])
                self.assertTrue(client.snapshot["hot"]["inherited"])
                self.assertEqual(client.snapshot["counters"]["dark_sets"], 0)
                self.assertEqual([Path(r["run_dir"]) for r in procs.open_runs()], [second])
                client.link.send("pause_dark", str(first))
                phase("AWAIT_COVER")
                client.link.send("collect_dark")
                saved = client.wait(lambda e: e["type"] == "late_dark_saved", 15)
                self.assertEqual(Path(saved["file"]).parent, first)
                self.assertTrue(Path(saved["file"]).is_file())
                phase("AWAIT_UNCOVER")
                client.link.send("continue")
                phase("STANDBY")
                client.link.send("stop")
                phase("POST_RUN")
                client.link.send("finish")
                client.wait(lambda e: e["type"] == "run_closed", 30)
                self.assertEqual(proc.wait(timeout=15), 0)
                self.assertEqual(list((procs.app_home() / "open_runs").glob("*.json")), [])
            finally:
                if client:
                    client.close()
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=15)
