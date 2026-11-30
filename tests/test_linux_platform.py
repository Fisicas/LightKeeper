"""Linux state directories, reboot identity, hardware handoff and recovery units."""
import datetime as dt
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from lightkeeper import devices, linux, procs


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux process and service integration")
class LinuxPlatform(unittest.TestCase):
    def test_profile_and_process_identity(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
            with patch.dict(os.environ, {"LIGHTKEEPER_HOME": ""}):
                self.assertEqual(procs.app_home(), Path(tmp) / "lightkeeper")
            self.assertTrue(procs.windows_boot_id().startswith("linux:"))
            self.assertTrue(procs.pid_alive(os.getpid(), started=dt.datetime.now().astimezone().isoformat()))
            self.assertFalse(procs.pid_alive(os.getpid(), started="1971-01-01T00:00:00+00:00"))

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd unit verifier unavailable")
    def test_recovery_units_with_spaces_and_percent(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            python = folder / "python with space %"
            python.symlink_to(sys.executable)
            args = [str(python), "/a folder/LightKeeper.py", "--watchdog"]
            with patch.dict(os.environ, {"OCEANDIRECT_HOME": "/SDK path/100%"}):
                unit, timer = linux._unit_text(args, "lightkeeper-test")
            self.assertIn('Environment="OCEANDIRECT_HOME=/SDK path/100%%"', unit)
            service_path, timer_path = folder / "lightkeeper-test.service", folder / "lightkeeper-test.timer"
            service_path.write_text(unit)
            timer_path.write_text(timer)
            result = subprocess.run(["systemd-analyze", "verify", str(service_path), str(timer_path)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_user_timer_lifecycle_and_unavailable_manager(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}), \
                patch("lightkeeper.linux.subprocess.run") as ctl:
            ctl.side_effect = FileNotFoundError("systemctl")
            args = [sys.executable, "--watchdog"]
            self.assertIn("unavailable", linux.set_watchdog(True, args))
            self.assertEqual(list(Path(tmp).rglob("*.service")), [])
            ctl.side_effect = None
            self.assertIn("timer set", linux.set_watchdog(True, args))
            self.assertEqual(len(list(Path(tmp).rglob("*.timer"))), 1)
            self.assertIn("timer removed", linux.set_watchdog(False, args))
            self.assertEqual(list(Path(tmp).rglob("*.timer")), [])

    def test_detector_axis_digest_distinguishes_pixel_reordering(self):
        axis = np.array([400.0, 500.0, 600.0], dtype=">f8")
        self.assertEqual(devices.wavelength_digest(axis), devices.wavelength_digest(axis.astype("<f8")))
        self.assertNotEqual(devices.wavelength_digest(axis), devices.wavelength_digest(axis[::-1]))
