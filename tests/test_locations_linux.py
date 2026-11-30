"""Mounted media identity without a physical USB disk or a privileged mount namespace."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import patch

from lightkeeper import locations


class LinuxVolumeLocations(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.old, self.new = self.root / "Original", self.root / "New mount"
        self.mounts = []
        self.visible = {}
        for name, options in (("_volume_location", {"return_value": None}), ("_linux_mounts", {"return_value": self.mounts}),
                              ("_linux_mount_id", {"side_effect": self.visible_id})):
            mock = patch.object(locations, name, **options)
            mock.start()
            self.addCleanup(mock.stop)

    def visible_id(self, path):
        enclosing = [root for root in self.visible if path.is_relative_to(root)]
        return self.visible[max(enclosing, key=lambda p: len(p.parts))] if enclosing else None

    def mount(self, mount_id, folder, device="/dev/sda1", uuid="disk", root="/"):
        self.mounts.append(locations._LinuxMount(mount_id, folder, PurePosixPath(root), device, uuid))
        self.visible[folder] = mount_id

    def test_remount_and_wrong_volume_at_original_path(self):
        self.mount(1, self.old)
        saved = locations.remember_path(self.old / "DATA" / "run")
        self.assertEqual(saved["relative_path"], "DATA/run")
        self.mounts.clear()
        self.visible.clear()
        self.old.mkdir()  # OS leaves the underlying directory after unmount.
        self.assertIsNone(locations.resolve_path(saved))
        self.mount(2, self.old, device="/dev/sdb1", uuid="wrong")
        self.assertIsNone(locations.resolve_path(saved))
        self.mount(3, self.new, device="/dev/sdc2")
        self.assertEqual(locations.resolve_path(saved), self.new / "DATA" / "run")
        moved = locations.remember_path(self.new / "DATA" / "run")
        self.assertEqual(locations.location_key(saved), locations.location_key(moved))
        self.assertNotEqual(locations.location_key(saved), locations.location_key(dict(moved, relative_path="data/run")))
        for unsafe in ("../DATA", "/etc"):
            self.assertIsNone(locations.resolve_path(dict(saved, relative_path=unsafe)))

    def test_clones_and_shadowed_subtrees_are_refused(self):
        self.mount(1, self.old)
        saved = locations.remember_path(self.old / "science")
        self.mount(2, self.new, device="/dev/sde2")  # Two mounted devices with the same filesystem UUID.
        self.assertIsNone(locations.resolve_path(saved))
        self.mounts.pop()
        # An overmount hides the old nested mount even though the old row still appears in mountinfo.
        self.visible[self.old] = 17
        self.assertIsNone(locations.resolve_path(saved))

    def test_bind_mount_coordinates_and_ambiguity(self):
        self.mount(1, self.old, root="/research")
        saved = locations.remember_path(self.old / "survey")
        self.assertEqual(saved["relative_path"], "research/survey")
        self.mounts.clear()
        self.visible.clear()
        self.mount(2, self.new)
        self.assertEqual(locations.resolve_path(saved), self.new / "research" / "survey")
        self.mount(3, self.root / "also-mounted", root="/research")
        self.assertIsNone(locations.resolve_path(saved))  # Two equally valid new mount points.

    def test_unidentified_and_old_paths_remain_path_based(self):
        self.mount(1, self.old, device="", uuid="")
        folder = self.old / "legacy"
        self.assertEqual(locations.remember_path(folder), {"path": str(folder)})
        self.assertEqual(locations.resolve_path({"path": str(folder)}), folder)
        self.assertEqual(locations.resolve_path(str(folder)), folder)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux util-linux and /proc")
class LinuxMountTable(unittest.TestCase):
    def test_root_and_wsl_do_not_acquire_persistent_identities(self):
        rows = [dict(id=1, target="/", source="/dev/sda2", fsroot="/", uuid="root-volume"),
                dict(id=2, target="/mnt/c", source="C:", fsroot="/", uuid=None),
                dict(id=3, target="/media/data files", source="/dev/sdb1[/science]", fsroot="/science", uuid="data-volume")]
        result = subprocess.CompletedProcess([], 0, json.dumps({"filesystems": rows}).encode())
        with patch.object(subprocess, "run", return_value=result):
            table = locations._linux_mounts()
        self.assertEqual([m.uuid for m in table], ["", "", "data-volume"])
        self.assertEqual(table[2].root, PurePosixPath("/science"))
        self.assertEqual(table[2].target, Path("/media/data files"))

    def test_pending_directory_inherits_existing_parent_kernel_mount_id(self):
        with tempfile.TemporaryDirectory() as td:
            mount_id = locations._linux_mount_id(Path(td))
            self.assertIsInstance(mount_id, int)
            self.assertEqual(locations._linux_mount_id(Path(td) / "future" / "run"), mount_id)
