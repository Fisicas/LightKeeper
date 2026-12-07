"""A portable index for two independent LightKeeper recordings."""
from __future__ import annotations

import shutil
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from .locations import remember_path, resolve_path
from .procs import (
    app_home,
    live_sessions,
    open_runs,
    read_json,
    supervisor_alive,
    write_json_atomic,
)
from .schedule import RunPlan
from .storage import now_local, unique_dir

MANIFEST = "dual_run.json"
MANIFEST_FORMAT = "lightkeeper-dual-run"
MANIFEST_VERSION = 1


@dataclass(frozen=True)
class Instrument:
    label: str
    color: str


INSTRUMENTS = {
    "maya": Instrument("Maya2000 Pro", "#52d273"),
    "usb650": Instrument("USB650", "#ffce45"),
}


@dataclass(frozen=True)
class StreamPlan:
    key: str
    serial: str
    plan: RunPlan
    device_id: int | None = None


@dataclass(frozen=True)
class DualRun:
    root: Path
    run_id: str
    label: str
    created_local: str
    streams: dict[str, StreamPlan]

    @property
    def manifest_path(self) -> Path:
        return self.root / MANIFEST

    @classmethod
    def create(cls, output: str | Path, label: str, streams: Iterable[StreamPlan]) -> DualRun:
        streams = list(streams)
        entries = {stream.key: stream for stream in streams}
        if len(streams) != len(INSTRUMENTS) or entries.keys() != INSTRUMENTS.keys():
            raise ValueError("A paired run requires a Maya2000 Pro plan and a USB650 plan.")
        _check_serials(entries)
        run_id = uuid.uuid4().hex
        now = now_local()
        label = (label or "").strip() or "Paired run"
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label)[:80].strip("_") or "run"
        output = Path(output).resolve()
        output.mkdir(parents=True, exist_ok=True)
        base = output / f"{now:%Y-%m-%d}_{safe}_pair"
        while True:
            root = unique_dir(base)
            try:
                root.mkdir()
                break
            except FileExistsError:
                continue

        portable_streams = {}
        for key, instrument in INSTRUMENTS.items():
            stream = entries[key]
            folder = root / key
            folder.mkdir()
            photo_name = ""
            if stream.plan.setup_photo:
                source = Path(stream.plan.setup_photo)
                suffix = source.suffix.lower()
                photo_name = "setup_photo" + suffix
                shutil.copy2(source, folder / photo_name)
            plan = replace(stream.plan, out_dir="", out_dir_location=None, setup_photo=photo_name,
                           dual_run_id=run_id, dual_stream=key)
            portable_streams[key] = {"directory": key, "model": instrument.label, "serial": stream.serial,
                                     "plan": plan.to_dict()}
        write_json_atomic(root / MANIFEST, {"format": MANIFEST_FORMAT, "format_version": MANIFEST_VERSION,
                                             "run_id": run_id, "label": label, "created_local": now.isoformat(),
                                             "streams": portable_streams})
        pair = cls.load(root)
        return replace(pair, streams={key: replace(stream, device_id=entries[key].device_id)
                                      for key, stream in pair.streams.items()})

    @classmethod
    def load(cls, root_or_json: str | Path) -> DualRun:
        path = Path(root_or_json).resolve()
        root = path if path.is_dir() else path.parent
        if not path.is_dir() and path.name != MANIFEST:
            raise ValueError(f"Select a paired run folder or its {MANIFEST} file.")
        data = read_json(root / MANIFEST)
        if not (isinstance(data, dict) and data.get("format") == MANIFEST_FORMAT
                and data.get("format_version") == MANIFEST_VERSION):
            raise ValueError(f"Missing, unreadable, or unsupported paired run manifest in {root}.")
        run_id = data.get("run_id")
        if not isinstance(run_id, str) or len(run_id) != 32 or any(ch not in "0123456789abcdef" for ch in run_id):
            raise ValueError("The paired run manifest has an invalid run ID.")
        raw_streams = data.get("streams")
        if not isinstance(raw_streams, dict) or raw_streams.keys() != INSTRUMENTS.keys():
            raise ValueError("The paired run manifest must contain both instruments.")
        streams = {}
        for key, instrument in INSTRUMENTS.items():
            entry = raw_streams[key]
            if not (isinstance(entry, dict) and entry.get("directory") == key
                    and isinstance(entry.get("plan"), dict)):
                raise ValueError(f"Invalid stream configuration for {instrument.label}.")
            plan = RunPlan.from_dict(entry["plan"])
            if plan.dual_run_id != run_id or plan.dual_stream != key:
                raise ValueError(f"Incorrect run ID or role in {instrument.label}'s plan.")
            folder = root / key
            if folder.resolve() != folder:
                raise ValueError(f"The paired stream directory {folder} resolves outside its run location.")
            photo = plan.setup_photo
            if not isinstance(photo, str) or (photo and (Path(photo).name != photo or not photo.startswith("setup_photo"))):
                raise ValueError(f"Invalid setup photo path for {instrument.label}.")
            plan = replace(plan, out_dir=str(folder), out_dir_location=remember_path(folder),
                           setup_photo=str(folder / photo) if photo else "")
            streams[key] = StreamPlan(key, entry.get("serial"), plan)
        _check_serials(streams)
        return cls(root, run_id, str(data.get("label") or root.name), str(data.get("created_local") or ""), streams)

    @classmethod
    def for_run_folder(cls, folder: str | Path) -> DualRun | None:
        """Find a paired manifest from an instrument's daily archive directory."""
        folder = Path(folder)
        key = folder.parent.name
        if key not in INSTRUMENTS:
            return None
        try:
            pair = cls.load(folder.parent.parent)
        except (OSError, ValueError):
            return None
        if pair._matches(key, read_json(folder / "run_state.json")):
            return pair
        return None

    def _matches(self, key: str, state) -> bool:
        return (isinstance(state, dict) and state.get("dual_run_id") == self.run_id
                and state.get("dual_stream") == key and state.get("serial") == self.streams[key].serial
                and isinstance(state.get("day_index"), int) and state["day_index"] >= 1)

    def _daily_runs(self, key: str) -> dict[int, tuple[Path, dict]]:
        folder = self.root / key
        days = {}
        for state_path in folder.glob("*/run_state.json"):
            day_folder = state_path.parent
            if day_folder.resolve().parent != folder:
                continue
            state = read_json(state_path)
            if not self._matches(key, state):
                continue
            index = state["day_index"]
            if index in days:
                raise ValueError(f"Multiple {INSTRUMENTS[key].label} archives claim day {index} in {self.root}.")
            days[index] = (day_folder, state)
        return dict(sorted(days.items()))

    def stream_status(self, key: str) -> tuple[Path | None, dict | None]:
        days = self._daily_runs(key)
        return days[max(days)] if days else (None, None)

    def spectra_folders(self, key: str) -> dict[int, Path]:
        return {day: folder for day, (folder, _) in self._daily_runs(key).items()
                if next(folder.glob("spectra_*.h5"), None) is not None}

    def latest_spectra_folder(self, key: str) -> Path | None:
        folders = self.spectra_folders(key)
        return folders[max(folders)] if folders else None

    def start_commands(self, keys: Iterable[str] | None = None) -> dict[str, list[str]]:
        """Prepare independent starts, including a retry of a stream with no journal yet."""
        commands = {}
        live = {session.get("serial") for session in live_sessions()}
        for key in self.streams if keys is None else keys:
            stream = self.streams[key]
            if stream.serial in live or self.stream_status(key)[1] is not None:
                continue
            location = resolve_path(stream.plan.out_dir_location)
            if location is None or location.resolve().parent != self.root or not location.is_dir():
                raise OSError(f"The paired data folder for {INSTRUMENTS[key].label} is unavailable. Reopen {MANIFEST} from the drive.")
            plan_file = app_home() / "pending" / f"pair_{self.run_id}_{key}_{uuid.uuid4().hex}.json"
            write_json_atomic(plan_file, stream.plan.to_dict())
            cmd = ["--supervisor", "--plan", str(plan_file), "--serial", stream.serial]
            if stream.device_id is not None and stream.device_id >= 0:
                cmd += ["--device-id", str(stream.device_id)]
            commands[key] = cmd
        return commands

    def resume_commands(self, keys: Iterable[str] | None = None) -> dict[str, list[str]]:
        """Resume surviving journals on this machine using the currently mounted paths."""
        commands = {}
        live = {session.get("serial") for session in live_sessions()}
        for key in self.streams if keys is None else keys:
            folder, state = self.stream_status(key)
            serial = self.streams[key].serial
            if (state and state.get("status") in ("open", "interrupted") and serial not in live
                    and not supervisor_alive(folder)):
                commands[key] = ["--supervisor", "--resume", str(folder)]
        return commands


def _check_serials(streams: dict[str, StreamPlan]) -> None:
    serials = [stream.serial for stream in streams.values()]
    if any(not isinstance(serial, str) or not serial or serial.strip() != serial for serial in serials):
        raise ValueError("Both instruments must have known serial numbers.")
    if len({serial.casefold() for serial in serials}) != len(serials):
        raise ValueError("Choose a different instrument for each stream.")


def active_dual_runs() -> list[DualRun]:
    """Find locally recoverable and connected pairs, newest live pair last."""
    pairs = {}
    for record in open_runs():
        if not record["state"].get("dual_run_id"):
            continue
        pair = DualRun.for_run_folder(record["run_dir"])
        if pair:
            pairs[pair.run_id] = pair
    connected = set()
    for session in live_sessions():
        key = session.get("dual_stream")
        if key not in INSTRUMENTS or not session.get("dual_run_id") or not session.get("dual_root"):
            continue
        try:
            pair = DualRun.load(session["dual_root"])
        except (OSError, ValueError):
            continue
        if pair.run_id == session["dual_run_id"] and pair.streams[key].serial == session.get("serial"):
            pairs[pair.run_id] = pair
            connected.add(pair.run_id)
    return sorted(pairs.values(), key=lambda pair: (pair.run_id in connected, pair.created_local))
