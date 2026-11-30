"""Linux session integration for recording and run-scoped recovery."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile


def xdg_dir(variable: str, default: str) -> Path:
    value = Path(os.environ.get(variable) or "")
    return value if value.is_absolute() else Path.home() / default


def boot_id() -> str | None:
    try:
        return "linux:" + Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None


def boot_time() -> float | None:
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def _unit_arg(arg: str) -> str:
    """Quote systemd syntax including specifiers. ExecStart uses ':' to disable variable expansion."""
    if any(ord(ch) < 32 for ch in arg):
        raise ValueError("A systemd setting contains a control character")
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _unit_text(args: list[str], timer_name: str) -> tuple[str, str]:
    environment = ("LIGHTKEEPER_HOME", "LIGHTKEEPER_PYTHON", "LIGHTKEEPER_WATCHDOG", "LIGHTKEEPER_TZ",
                   "LIGHTKEEPER_DATA_ROOT", "LIGHTKEEPER_SIMULATOR_ONLY", "OCEANDIRECT_HOME", "LD_LIBRARY_PATH",
                   "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "QT_QPA_PLATFORM")
    lines = ["[Unit]", "Description=LightKeeper run recovery", "[Service]", "Type=oneshot",
             # A supervisor launched by the watchdog must survive the watchdog's exit.
             "KillMode=process"]
    for key in environment:
        if key in os.environ:
            lines.append(f"Environment={_unit_arg(key + '=' + os.environ[key])}")
    lines.append("ExecStart=" + " ".join(_unit_arg(arg) for arg in [":" + args[0], *args[1:]]))
    timer = ("[Unit]\nDescription=Check active LightKeeper recordings\n[Timer]\n"
             "OnStartupSec=1min\nOnUnitInactiveSec=1min\nAccuracySec=5s\n"
             f"Unit={timer_name}.service\n[Install]\nWantedBy=timers.target\n")
    return "\n".join(lines) + "\n", timer


def _write_unit(path: Path, contents: str):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as stream:
        stream.write(contents)
        tmp = Path(stream.name)
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def set_watchdog(on: bool, args: list[str]) -> str:
    units = xdg_dir("XDG_CONFIG_HOME", ".config") / "systemd" / "user"
    home = os.environ.get("LIGHTKEEPER_HOME")
    suffix = "-" + hashlib.sha256(home.encode()).hexdigest()[:12] if home else ""
    name = "lightkeeper-watchdog" + suffix
    service, timer = units / (name + ".service"), units / (name + ".timer")
    if not on and not service.exists() and not timer.exists():
        return "watchdog: no Linux user timer"

    def systemctl(*params):
        subprocess.run(["systemctl", "--user", *params], check=True, capture_output=True, text=True, timeout=12)

    try:
        systemctl("show-environment")
        if on:
            service_text, timer_text = _unit_text(args, name)
            units.mkdir(parents=True, exist_ok=True)
            first_install = not service.exists() and not timer.exists()
            try:
                _write_unit(service, service_text)
                _write_unit(timer, timer_text)
                systemctl("daemon-reload")
                systemctl("enable", "--now", timer.name)
            except (OSError, subprocess.SubprocessError):
                if first_install:
                    try:
                        systemctl("disable", "--now", timer.name)
                    except (OSError, subprocess.SubprocessError):
                        pass
                    timer.unlink(missing_ok=True)
                    service.unlink(missing_ok=True)
                raise
            return f"watchdog timer set ({timer.name})"
        if timer.exists():
            systemctl("disable", "--now", timer.name)
        timer.unlink(missing_ok=True)
        service.unlink(missing_ok=True)
        systemctl("daemon-reload")
        return "watchdog timer removed"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        details = getattr(exc, "stderr", "") or str(exc)
        return f"watchdog: Linux user timer unavailable ({details.strip()})"


_inhibitor = None


def prevent_sleep(on: bool):
    """The recorder owns the pipe. Exiting or crashing closes it and releases the logind lock."""
    global _inhibitor
    if on:
        if _inhibitor is None or _inhibitor.poll() is not None:
            try:
                _inhibitor = subprocess.Popen(
                    ["systemd-inhibit", "--what=sleep:idle", "--who=LightKeeper", "--why=Spectrometer recording",
                     "--mode=block", "cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                pass
    elif _inhibitor is not None:
        _inhibitor.stdin.close()
        try:
            _inhibitor.wait(timeout=2)
        except subprocess.TimeoutExpired:
            _inhibitor.terminate()
        _inhibitor = None
