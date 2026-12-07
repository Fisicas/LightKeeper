"""Build and smoke-test the offline Windows x64 LightKeeper installer."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import urllib.request
import zipfile


ROOT = Path(__file__).resolve().parents[1]
DRIVER_URL = ("https://raw.githubusercontent.com/ap--/python-seabreeze/v2.11.0/"
              "os_support/windows-driver-files.zip")
DRIVER_HASH = "46a6d1aba32e3b76db5ea7a4fc908cd8b99d9e87e2021c93113be2372706e378"
DRIVER_FILES = (
    "OOI_Maya2000Pro.inf", "OOI_Maya2000Pro.cat", "OOI_USB650.inf", "OOI_USB650.cat",
    "amd64/WinUSBCoInstaller.dll", "amd64/WdfCoInstaller01007.dll",
)
VC_HASH = "9c02c9ed120f671b900e6b9471d890e3b2414117a7e53f4ae2e855466fa2b7c9"
VC_URL = ("https://download.visualstudio.microsoft.com/download/pr/"
          f"78d061c5-9ef3-42ab-98ed-3309d1095dc4/{VC_HASH.upper()}/VC_redist.x64.exe")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verified_file(source: Path | None, destination: Path, url: str, sha256: str) -> Path:
    if source is None:
        with urllib.request.urlopen(url, timeout=60) as response, destination.open("xb") as target:
            shutil.copyfileobj(response, target)
        source = destination
    if digest(source) != sha256:
        raise ValueError(f"SHA-256 mismatch for {source}")
    return source


def find_iscc(explicit: Path | None) -> Path:
    if explicit:
        return explicit.absolute()
    if command := shutil.which("ISCC.exe"):
        return Path(command)
    for name, subdir in (
        ("LOCALAPPDATA", "Programs/Inno Setup 6"), ("ProgramFiles(x86)", "Inno Setup 6"),
    ):
        if parent := os.environ.get(name):
            candidate = Path(parent) / subdir / "ISCC.exe"
            if candidate.is_file():
                return candidate
    raise FileNotFoundError("Inno Setup 6.3+ is required. Pass its compiler with --iscc.")


def run(command: list[str], env=None) -> None:
    subprocess.run(command, cwd=ROOT, env=env, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory for the build and installer")
    parser.add_argument("--iscc", type=Path, help="Inno Setup compiler path")
    parser.add_argument("--driver-archive", type=Path, help="Use a locally cached copy of the pinned archive")
    parser.add_argument("--vc-redist", type=Path, help="Use a locally cached copy of the pinned Microsoft package")
    args = parser.parse_args()
    if (sys.platform != "win32" or platform.machine() != "AMD64" or sys.version_info[:2] != (3, 12)
            or sys.maxsize < 2**32):
        parser.error("Build with 64-bit CPython 3.12 on x64 Windows.")

    iscc = str(find_iscc(args.iscc))
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    archive = verified_file(args.driver_archive, output / "windows-driver-files.zip", DRIVER_URL, DRIVER_HASH)
    vc = verified_file(args.vc_redist, output / "VC_redist.x64.exe", VC_URL, VC_HASH).absolute()
    drivers = output / "usb-driver-files"
    with zipfile.ZipFile(archive) as driver_archive:
        driver_archive.extractall(drivers, DRIVER_FILES)

    bundle = output / "app" / "LightKeeper"
    env = os.environ.copy()
    env["PYINSTALLER_CONFIG_DIR"] = str(output / "pyinstaller-cache")
    run([sys.executable, "-X", "utf8", "-m", "PyInstaller", "--noconfirm", "--clean",
         "--distpath", str(bundle.parent), "--workpath", str(output / "work"),
         str(ROOT / "packaging/lightkeeper.spec")], env)

    report = output / "bundle-smoke.json"
    smoke_env = {key: value for key, value in os.environ.items()
                 if not key.startswith(("LIGHTKEEPER_", "PYTHON", "QT_", "MPL"))}
    smoke_env.update(LIGHTKEEPER_HOME=str(output / "test-home"), LIGHTKEEPER_NO_INSTALL="1",
                     QT_QPA_PLATFORM="offscreen", MPLCONFIGDIR=str(output / "test-matplotlib"))
    run([str(bundle / "LightKeeper.exe"), "--bundle-check", str(report)], smoke_env)
    if json.loads(report.read_text(encoding="utf-8")).get("ok") is not True:
        raise RuntimeError(f"Review {report} before distributing the installer.")

    run([iscc, f"/O{bundle}", f"/DDriverDir={drivers}", str(ROOT / "packaging/windows-drivers.iss")])
    run([iscc, f"/O{output}", f"/DBundleDir={bundle}", f"/DVCRedist={vc}",
         str(ROOT / "packaging/lightkeeper.iss")])
    installer, = output.glob("LightKeeper-*-Windows-x64-Setup.exe")
    installer.with_suffix(".exe.sha256").write_text(f"{digest(installer)}  {installer.name}\n", encoding="ascii")
    print(installer, flush=True)


if __name__ == "__main__":
    main()
