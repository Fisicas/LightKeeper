# -*- mode: python ; coding: utf-8 -*-
"""Build the Windows x64 LightKeeper application and its background processes."""

from importlib.metadata import distribution
from pathlib import Path
import re
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules, copy_metadata
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo,
)

root = Path(SPECPATH).parent
icon = root / "LightKeeper.ico"
version = re.search(r'^VERSION = "(\d+\.\d+\.\d+)"$', (root / "lightkeeper/__init__.py").read_text(),
                    re.MULTILINE)[1]
version_tuple = (*map(int, version.split(".")), 0)
version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=version_tuple, prodvers=version_tuple),
    kids=[
        StringFileInfo([StringTable("040904B0", [
            StringStruct("ProductName", "LightKeeper"),
            StringStruct("FileDescription", "LightKeeper spectrometer recorder"),
            StringStruct("ProductVersion", version),
            StringStruct("FileVersion", version),
            StringStruct("OriginalFilename", "LightKeeper.exe"),
        ])]),
        VarFileInfo([VarStruct("Translation", [1033, 1200])]),
    ],
)

datas = [
    (str(icon), "."),
    (str(root / "lightkeeper/data"), "lightkeeper/data"),
    (str(root / "THIRD_PARTY.md"), "."),
    (str(root / "LICENSE"), "."),
    (str(Path(sys.base_prefix) / "LICENSE.txt"), "licenses/cpython"),
    (str(Path(SPECPATH) / "licenses"), "licenses"),
]
datas += collect_data_files("tzdata")
for name in (
    "seabreeze", "pyusb", "libusb-package", "importlib-resources", "numpy", "scipy", "matplotlib", "h5py",
    "contourpy", "cycler", "fonttools", "kiwisolver", "packaging", "pillow", "pyparsing", "python-dateutil",
    "six", "PySide6-Essentials", "shiboken6", "PyInstaller", "tzdata",
):
    datas += copy_metadata(name)
    dist = distribution(name)
    for entry in dist.files:
        if "license" in entry.name.lower() or "copying" in entry.name.lower():
            path = Path(dist.locate_file(entry))
            if ".dist-info" in str(entry) and path.is_file():
                datas.append((str(path), str(Path(entry).parent)))

a = Analysis(
    [str(root / "LightKeeper.py")],
    pathex=[str(root)],
    binaries=collect_dynamic_libs("libusb_package"),
    datas=datas,
    hiddenimports=["usb.backend.libusb1", "lightkeeper.windows_setup", *collect_submodules("seabreeze.pyseabreeze")],
    hooksconfig={"matplotlib": {"backends": ["QtAgg"]}},
    module_collection_mode={"PySide6": "py", "shiboken6": "py"},
    excludes=["PyQt5", "PyQt6", "PySide2", "tkinter", "IPython", "seabreeze.cseabreeze", "pytest", "pandas", "jinja2"],
)
# Qt 6.11 uses Windows ICU. Avoid bundling another application's ICU from PATH.
a.binaries = [entry for entry in a.binaries if Path(entry[0]).name.lower() != "icuuc.dll"]
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="LightKeeper", console=False, icon=str(icon),
          version=version_info, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="LightKeeper", upx=False)
