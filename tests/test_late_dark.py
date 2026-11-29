import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import h5py
import numpy as np

from lightkeeper.devices import SimDevice
from lightkeeper.late_dark import acquire
from lightkeeper.procs import current_series_day, recovery_deadline, restart_phase_ok
from lightkeeper.runview import run_darks


class FinishedDayDark(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.dev = SimDevice()
        self.start_us = self.dev.int_us
        self.original = self.folder / "spectra_20261128.h5"
        with h5py.File(self.original, "w") as h:
            h.create_dataset("wavelength_nm_device", data=self.dev.wavelengths)
        self.meta = dict(device=self.dev.info(), dark_ladder_us=[8000, 10000], plan=dict(dark_s_per_int=0.01))
        (self.folder / "run_metadata.json").write_text(json.dumps(self.meta))
        (self.folder / "run_state.json").write_text('{"status":"closed"}')

    def capture(self, scan=None):
        return acquire(self.folder, self.dev, scan or (lambda: np.ones_like(self.dev.wavelengths)), 2, Mock())

    def test_append_twice_preserves_originals_and_reader_picks_up_reference(self):
        originals = {p: p.read_bytes() for p in self.folder.iterdir()}
        first, second = self.capture(), self.capture()
        self.assertNotEqual(first, second)
        self.assertEqual(originals, {p: p.read_bytes() for p in originals})
        with h5py.File(second) as h:
            self.assertTrue(h.attrs["complete"])
            self.assertTrue(h.attrs["input_covered"])
            np.testing.assert_array_equal(h["dark_scans/int_us"][:], [8000] * 5 + [10000] * 5)
            self.assertEqual(h["dark_scans/spectrum"].shape, (10, len(self.dev.wavelengths)))
        self.assertEqual(self.dev.int_us, self.start_us)
        darks, source = run_darks(sorted(self.folder.glob("spectra_*.h5")))
        self.assertEqual(set(darks), {8000, 10000})
        self.assertIn("covered", source.lower())

    def test_failed_scan_restores_settings_and_publishes_nothing(self):
        count = 0

        def scan():
            nonlocal count
            count += 1
            if count == 6:
                raise OSError("device disconnected")
            return np.zeros_like(self.dev.wavelengths)

        before = set(self.folder.iterdir())
        with self.assertRaises(OSError):
            self.capture(scan)
        self.assertEqual(set(self.folder.iterdir()), before)
        self.assertEqual((self.dev.int_us, self.dev.mode), (self.start_us, "sky"))

    def test_requires_closed_run_matching_serial_corrections_and_axis(self):
        scan = Mock(side_effect=AssertionError("spectrometer read during validation"))
        self.dev.serial = "another"
        with self.assertRaisesRegex(ValueError, "spectrometer"):
            self.capture(scan)
        self.dev.serial = self.meta["device"]["serial"]
        self.dev.edc = False
        with self.assertRaisesRegex(ValueError, "correction"):
            self.capture(scan)
        self.dev.edc = True
        self.dev.wavelengths = self.dev.wavelengths[::-1]
        with self.assertRaisesRegex(ValueError, "wavelength"):
            self.capture(scan)
        (self.folder / "run_state.json").write_text('{"status":"open"}')
        with self.assertRaisesRegex(ValueError, "finished"):
            self.capture(scan)


class SeriesRecovery(unittest.TestCase):
    def test_validated_folder_handoff(self):
        with tempfile.TemporaryDirectory() as td:
            first, next_day = (Path(td) / f"day{i}" for i in (1, 2))
            first.mkdir()
            next_day.mkdir()
            parent = dict(status="closed", series_id="series", serial="serial", day_index=1,
                          run_days=3, next_day_dir=next_day.name, next_day_plan=dict(day_index=2))
            (first / "run_state.json").write_text(json.dumps(parent))
            child = dict(status="open", series_id="series", serial="serial", day_index=2, previous_day=first.name)
            for changes, expected in [({}, next_day), (dict(status="interrupted"), next_day),
                                      (dict(serial="other"), first), (dict(series_id="other"), first),
                                      (dict(day_index=3), first), (dict(previous_day="other"), first)]:
                (next_day / "run_state.json").write_text(json.dumps({**child, **changes}))
                self.assertEqual(current_series_day(first)[0], expected)

    def test_overnight_recovery_must_be_in_the_plan(self):
        st = dict(phase="POST_RUN", planned_stop_local="2026-11-29T18:00:00-05:00")
        self.assertFalse(restart_phase_ok(st))
        old_end = recovery_deadline(st)
        st["recovery_until_local"] = "2026-11-30T01:00:00-05:00"
        self.assertTrue(restart_phase_ok(st))
        self.assertEqual((recovery_deadline(st) - old_end).total_seconds(), 7 * 3600)
