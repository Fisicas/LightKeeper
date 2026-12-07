"""Paired run configuration, independent recorders and recovery from a relocated drive."""
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import h5py

from lightkeeper import procs
from lightkeeper.devices import SimDevice, wavelength_digest
from lightkeeper.dual import (
    INSTRUMENTS,
    MANIFEST,
    DualRun,
    StreamPlan,
    active_dual_runs,
)
from lightkeeper.schedule import RunPlan
from lightkeeper.storage import now_local
from tests.test_recorder_resume import Client, kill_hard


def plans(start, **options):
    streams = []
    for key, usb650, integration, fiber in (("maya", False, 20, "Maya 600 µm"), ("usb650", True, 10, "Sky 50 µm")):
        simulator = SimDevice(usb650=usb650)
        plan = RunPlan(label="two instruments", start_now=True, resolved_start_local=start.isoformat(),
                       stop_local=(start + dt.timedelta(seconds=90)).isoformat(), slot_s=0.5,
                       int_ms=integration, min_int_ms=integration, max_int_ms=integration,
                       device_backend="SIMULATED", device_axis_sha256=wavelength_digest(simulator.wavelengths),
                       fiber_id=fiber, fiber_core_um=50 if usb650 else 600, geometry="zenith" if usb650 else "canopy",
                       pre_darks=False, post_darks=False, burst_every_min=0, flush_s=1,
                       auto_resume_logon=False, **options)
        streams.append(StreamPlan(key, simulator.serial, plan))
    return streams


class TestDualManifest(unittest.TestCase):
    def test_document_contains_independent_portable_plans_and_photo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(os.environ, {"LIGHTKEEPER_HOME": str(root / "home")}):
                start = now_local() - dt.timedelta(seconds=2)
                photo = root / "Maya setup.jpg"
                photo.write_bytes(b"photo test fixture")
                streams = plans(start)
                streams[0].plan.setup_photo = str(photo)
                self.assertGreater(streams[0].plan.start_dt(), start)  # legacy Start now still uses the current time
                pair = DualRun.create(root / "disk", "Canopy and sky", streams)
                self.assertEqual(pair.streams["maya"].plan.start_dt(), start)
                document = json.loads(pair.manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(set(document["streams"]), set(INSTRUMENTS))
                self.assertNotIn(str(root), pair.manifest_path.read_text(encoding="utf-8"))
                self.assertEqual(document["streams"]["maya"]["plan"]["setup_photo"], "setup_photo.jpg")
                self.assertEqual(document["streams"]["usb650"]["plan"]["fiber_core_um"], 50)
                self.assertEqual(Path(pair.streams["maya"].plan.setup_photo).read_bytes(), photo.read_bytes())
                relocated = root / "new mount" / "archive"
                relocated.parent.mkdir()
                pair.root.rename(relocated)
                pair = DualRun.load(relocated / MANIFEST)
                self.assertEqual(pair.streams["maya"].plan.out_dir, str(relocated / "maya"))
                self.assertEqual(pair.streams["usb650"].plan.fiber_id, "Sky 50 µm")
                self.assertEqual(pair.resume_commands(), {})
                commands = pair.start_commands()
                self.assertEqual(set(commands), set(INSTRUMENTS))
                plan = procs.read_json(commands["maya"][2])
                self.assertEqual(plan["setup_photo"], str(relocated / "maya" / "setup_photo.jpg"))
                self.assertEqual(plan["out_dir"], str(relocated / "maya"))
                self.assertEqual(plan["dual_run_id"], document["run_id"])

    def test_duplicate_serials_are_rejected_before_reserving_a_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            maya, usb650 = plans(now_local())
            with self.assertRaisesRegex(ValueError, "different instrument"):
                DualRun.create(tmp, "pair", [maya, StreamPlan("usb650", maya.serial.lower(), usb650.plan)])
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_foreign_host_pids_are_ignored_on_portable_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            marker = folder / "supervisor.json"
            record = {"pid": os.getpid(), "started": now_local().isoformat()}
            procs.write_json_atomic(marker, dict(record, host_id="different computer"))
            self.assertFalse(procs.supervisor_alive(folder))
            procs.write_json_atomic(marker, dict(record, host_id=procs.supervisor_host_id()))
            self.assertTrue(procs.supervisor_alive(folder))

    def test_active_pair_takes_precedence_over_an_interrupted_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            start = now_local()
            old = DualRun.create(tmp, "active", plans(start))
            pending = DualRun.create(tmp, "interrupted", plans(start))
            maya = pending.streams["maya"]
            folder = pending.root / "maya" / "day"
            folder.mkdir()
            state = {"status": "interrupted", "day_index": 1, "dual_stream": "maya",
                     "dual_run_id": pending.run_id, "serial": maya.serial}
            procs.write_json_atomic(folder / "run_state.json", state)
            active = {"dual_root": str(old.root), "dual_run_id": old.run_id,
                      "dual_stream": "maya", "serial": old.streams["maya"].serial}
            with (patch("lightkeeper.dual.open_runs", return_value=[{"run_dir": str(folder), "state": state}]),
                  patch("lightkeeper.dual.live_sessions", return_value=[active])):
                self.assertEqual([run.run_id for run in active_dual_runs()], [pending.run_id, old.run_id])


class TestDualRecorder(unittest.TestCase):
    def test_simultaneous_acquisition_and_resume_after_relocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with patch.dict(os.environ, {"LIGHTKEEPER_HOME": str(base / "first computer"),
                                         "LIGHTKEEPER_SIMULATOR_ONLY": "1", "LIGHTKEEPER_WATCHDOG": "0",
                                         "QT_QPA_PLATFORM": "offscreen"}):
                start = now_local()
                pair = DualRun.create(base / "drive", "canopy and sky", plans(start))
                pids = []
                links = []

                def launch(which):
                    for args in which.values():
                        pids.append(procs.spawn_detached(procs.entry_args(*args)))

                def connect(run, key):
                    client = Client(procs, run.streams[key].serial, timeout=25)
                    links.append(client)
                    self.assertEqual(client.link.session["dual_stream"], key)
                    self.assertEqual(client.link.session["dual_run_id"], run.run_id)
                    self.assertEqual(client.link.session["dual_root"], str(run.root))
                    return client

                def wait_for_slot(client, count):
                    return client.wait(lambda event: event["type"] == "slot" and event["n_slots"] >= count, 25)

                def stop(client, command, event):
                    client.link.send(command)
                    client.wait(lambda msg: msg["type"] == event, 25)
                    client.close()

                def cleanup():
                    for link in links:
                        link.close()
                    for task in pids:
                        if task.poll() is None:
                            task.kill()
                            task.wait(10)
                    for session in procs.live_sessions():
                        if session.get("dual_run_id") == pair.run_id:
                            kill_hard(session["pid"])

                try:
                    launch(pair.start_commands())
                    maya, usb650 = (connect(pair, key) for key in INSTRUMENTS)
                    wait_for_slot(maya, 3)
                    first_usb_count = wait_for_slot(usb650, 3)["n_slots"]
                    self.assertEqual([run.run_id for run in active_dual_runs()], [pair.run_id])
                    self.assertEqual(pair.start_commands(), {})
                    stop(maya, "interrupt", "run_interrupted")
                    wait_for_slot(usb650, first_usb_count + 2)
                    stop(usb650, "stop", "run_closed")
                    for task in pids:
                        self.assertEqual(task.wait(15), 0)
                    stopped_maya = pair.stream_status("maya")[1]
                    self.assertEqual(stopped_maya["status"], "interrupted")
                    self.assertEqual(pair.stream_status("usb650")[1]["status"], "closed")
                finally:
                    cleanup()

                relocated = base / "new drive letter" / pair.root.name
                relocated.parent.mkdir()
                pair.root.rename(relocated)
                with patch.dict(os.environ, {"LIGHTKEEPER_HOME": str(base / "second computer")}):
                    try:
                        moved = DualRun.load(relocated)
                        self.assertEqual(active_dual_runs(), [])
                        self.assertEqual(set(moved.resume_commands()), {"maya"})
                        launch(moved.resume_commands())
                        maya = connect(moved, "maya")
                        wait_for_slot(maya, stopped_maya["n_slots"] + 2)
                        stop(maya, "stop", "run_closed")
                        self.assertEqual(pids[-1].wait(15), 0)
                        self.assertEqual(moved.resume_commands(), {})
                    finally:
                        cleanup()

                for key, width, expected_segments in (("maya", 2068, {0, 1}), ("usb650", 2048, {0})):
                    self.assertEqual(set(moved.spectra_folders(key)), {1})
                    day = moved.latest_spectra_folder(key)
                    self.assertEqual(DualRun.for_run_folder(day).run_id, moved.run_id)
                    self.assertEqual(moved.stream_status(key)[1]["planned_start_local"], start.isoformat())
                    segments = set()
                    for file in day.glob("spectra_*.h5"):
                        with h5py.File(file) as h5:
                            self.assertEqual(h5.attrs["dual_run_id"], moved.run_id)
                            self.assertEqual(h5.attrs["dual_stream"], key)
                            self.assertEqual(h5.attrs["fiber_id"], moved.streams[key].plan.fiber_id)
                            if "blocks" in h5:
                                self.assertEqual(h5["blocks/mean"].shape[1], width)
                                segments.update(h5["blocks/segment"][:])
                    self.assertEqual(segments, expected_segments)


if __name__ == "__main__":
    unittest.main()
