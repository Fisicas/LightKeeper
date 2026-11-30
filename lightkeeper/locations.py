"""Remember run locations across Windows volume and Linux filesystem mount-point changes."""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import NamedTuple


class _LinuxMount(NamedTuple):
    mount_id: int
    target: Path
    root: PurePosixPath  # Root of this mount inside the filesystem (bind mounts and subvolumes).
    device: str
    uuid: str


def _linux_mounts() -> list[_LinuxMount]:
    """Read the live mount namespace. Virtual mounts still matter when they hide a known volume."""
    if not sys.platform.startswith("linux"):
        return []
    try:
        result = subprocess.run(["findmnt", "--kernel", "--list", "--json", "--output", "ID,TARGET,SOURCE,FSROOT,UUID"],
                                capture_output=True, check=True, timeout=3)
        mounts = []
        for row in json.loads(result.stdout)["filesystems"]:
            target = Path(row["target"])
            source = (row.get("source") or "").partition("[")[0]
            device = os.path.realpath(source) if source.startswith("/dev/") else ""
            root = PurePosixPath(row.get("fsroot") or ".")
            # Ordinary root filesystem paths and virtual/network drives retain path-based behavior.
            uuid = (row["uuid"] or "") if device and target != target.parent and root.is_absolute() else ""
            mounts.append(_LinuxMount(int(row["id"]), target, root, device, uuid))
        return mounts
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return []


def _linux_mount_id(path: Path) -> int | None:
    """Kernel mount ID of the nearest existing parent. An overmount can hide a nested entry in findmnt."""
    while True:
        try:
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        except FileNotFoundError:
            if path == path.parent:
                return None
            path = path.parent
            continue
        try:
            for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
                if line.startswith("mnt_id:"):
                    return int(line.split()[1])
            return None
        finally:
            os.close(fd)


def _linux_location(path: Path, mounts: list[_LinuxMount]) -> tuple[str, PurePosixPath] | None:
    if not mounts:
        return None
    try:
        path = path.resolve()
        mount_id = _linux_mount_id(path)
    except (OSError, RuntimeError):
        return None
    mount = next((item for item in mounts if item.mount_id == mount_id), None)
    if not mount or not mount.uuid or not path.is_relative_to(mount.target):
        return None
    relative = mount.root.joinpath(*path.relative_to(mount.target).parts).relative_to("/")
    return mount.uuid, relative


def _resolve_linux(record: dict, mounts: list[_LinuxMount]) -> Path | None:
    value = record.get("relative_path")
    if not isinstance(value, str):
        return None
    relative = PurePosixPath(value)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    uuid = record["filesystem_uuid"]
    matches = [mount for mount in mounts if mount.uuid == uuid]
    if len({mount.device for mount in matches}) != 1:  # Missing, or distinct disks with a cloned UUID.
        return None
    original = record.get("path")
    if original and _linux_location(Path(original), mounts) == (uuid, relative):
        return Path(original)
    candidates = set()
    fs_path = PurePosixPath("/") / relative
    for mount in matches:
        if fs_path.is_relative_to(mount.root):
            path = mount.target.joinpath(*fs_path.relative_to(mount.root).parts)
            if _linux_location(path, mounts) == (uuid, relative):
                candidates.add(path)
    return candidates.pop() if len(candidates) == 1 else None


@lru_cache(maxsize=1)
def _volume_api():
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    for fn in (api.GetVolumePathNameW, api.GetVolumeNameForVolumeMountPointW):
        fn.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        fn.restype = wintypes.BOOL
    api.GetVolumePathNamesForVolumeNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                                                    ctypes.POINTER(wintypes.DWORD)]
    api.GetVolumePathNamesForVolumeNameW.restype = wintypes.BOOL
    api.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
                                          ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                          ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD]
    api.GetVolumeInformationW.restype = wintypes.BOOL
    api.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    api.GetDriveTypeW.restype = wintypes.UINT
    api.GetLogicalDrives.argtypes = []
    api.GetLogicalDrives.restype = wintypes.DWORD
    api.GetThreadErrorMode.argtypes = []
    api.GetThreadErrorMode.restype = wintypes.DWORD
    api.SetThreadErrorMode.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    api.SetThreadErrorMode.restype = wintypes.BOOL
    return api


def _volume_serial(root: str) -> str:
    api = _volume_api()
    if api.GetDriveTypeW(root) not in (2, 3, 6):  # Removable, fixed and RAM disks.
        return ""
    serial = wintypes.DWORD()
    previous = wintypes.DWORD()
    # An empty removable drive should return an error instead of opening a Windows dialog.
    changed = api.SetThreadErrorMode(api.GetThreadErrorMode() | 0x0001, ctypes.byref(previous))
    try:
        found = api.GetVolumeInformationW(root, None, 0, ctypes.byref(serial), None, None, None, 0)
        return f"{serial.value:08x}" if found and serial.value else ""
    finally:
        if changed:
            api.SetThreadErrorMode(previous.value, None)


def _volume_location(path: Path) -> tuple[str, str, PureWindowsPath] | None:
    """(Volume GUID, filesystem serial, relative path), following junctions and mounted folders."""
    if os.name != "nt":
        return None
    try:
        canonical = path.resolve()
    except (OSError, RuntimeError):
        return None
    api = _volume_api()
    root = ctypes.create_unicode_buffer(len(str(canonical)) + 6)
    guid = ctypes.create_unicode_buffer(50)
    if not api.GetVolumePathNameW(str(canonical), root, len(root)):
        return None
    api.GetVolumeNameForVolumeMountPointW(root.value, guid, len(guid))
    serial = _volume_serial(root.value)
    if not (guid.value or serial):
        return None  # Network shares and some virtual filesystems have no local volume ID.
    try:
        relative = canonical.relative_to(root.value)
    except ValueError:
        return None
    return guid.value.casefold(), serial, PureWindowsPath(relative)


def _volume_mounts(guid: str) -> list[str]:
    if os.name != "nt" or not guid:
        return []
    paths = _volume_api().GetVolumePathNamesForVolumeNameW
    size = wintypes.DWORD()
    paths(guid, None, 0, ctypes.byref(size))
    if not size.value:
        return []
    buf = ctypes.create_unicode_buffer(size.value)
    if not paths(guid, buf, len(buf), ctypes.byref(size)):
        return []
    return [s for s in buf[:].split("\0") if s]


def _serial_mounts(serial: str) -> list[str]:
    """Fallback for systems that deny volume GUID lookup, using lettered Windows drives only."""
    if os.name != "nt" or not serial:
        return []
    mask = _volume_api().GetLogicalDrives()
    roots = (f"{chr(65 + i)}:\\" for i in range(26) if mask & (1 << i))
    return [root for root in roots if _volume_serial(root) == serial]


def remember_path(path: str | Path) -> dict[str, str]:
    """Store the last known path plus a local volume-relative identity when available."""
    if not path:
        return {"path": ""}
    absolute = Path(os.path.abspath(path))
    record = {"path": str(absolute)}
    location = _volume_location(absolute)
    if location:
        guid, serial, relative = location
        record.update(volume_guid=guid, volume_serial=serial, relative_path=str(relative))
    else:
        linux_location = _linux_location(absolute, _linux_mounts())
        if linux_location:
            uuid, relative = linux_location
            record.update(filesystem_uuid=uuid, relative_path=str(relative))
    return record


def resolve_path(record: dict | str | Path | None) -> Path | None:
    """Find the saved location. A known volume that is unavailable never falls back to its old letter."""
    if not record:
        return None
    if not isinstance(record, dict):
        return Path(record)  # Pre-identity settings and registry records.
    if record.get("unverified_legacy_path"):
        return None
    if record.get("filesystem_uuid"):
        return _resolve_linux(record, _linux_mounts())
    original = record.get("path")
    guid = record.get("volume_guid") or ""
    serial = record.get("volume_serial") or ""
    if not (guid or serial):
        return Path(original) if original else None
    if not isinstance(record.get("relative_path"), str):
        return None
    relative = PureWindowsPath(record["relative_path"])
    if relative.anchor or ".." in relative.parts:
        return None

    def match_kind(path: Path) -> str:
        location = _volume_location(path)
        if location is None or location[2] != relative:
            return ""
        current_guid, current_serial, _ = location
        if guid and current_guid:
            return "guid" if current_guid == guid and (not serial or not current_serial or current_serial == serial) else ""
        return "serial" if serial and current_serial == serial else ""

    candidates = [Path(original)] if original else []
    candidates.extend(Path(root).joinpath(*relative.parts) for root in _volume_mounts(guid))
    serial_matches = {}
    for path in candidates:
        match = match_kind(path)
        if match == "guid":
            return path
        if match == "serial":
            serial_matches[os.path.normcase(str(path))] = path
    for root in _serial_mounts(serial):
        path = Path(root).joinpath(*relative.parts)
        match = match_kind(path)
        if match == "guid":
            return path
        if match == "serial":
            serial_matches[os.path.normcase(str(path))] = path
    return next(iter(serial_matches.values())) if len(serial_matches) == 1 else None


def location_key(record: dict | str | Path) -> str:
    """A comparison key for saved locations, independent of the current mount path."""
    if isinstance(record, dict):
        if record.get("filesystem_uuid"):
            return "linux:" + record["filesystem_uuid"] + "|" + record.get("relative_path", "")
        identity = record.get("volume_guid") or record.get("volume_serial")
        if identity:
            return identity + "|" + record.get("relative_path", "").casefold()
    return os.path.normcase(os.path.abspath(record.get("path", "") if isinstance(record, dict) else record))
