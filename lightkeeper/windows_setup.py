"""Open the bundled Windows USB driver wizard, or the upstream instructions."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import webbrowser


def open_driver_setup() -> None:
    if sys.platform != "win32":
        raise OSError("The Windows driver installer requires Windows.")

    from .procs import live_sessions, open_runs
    if live_sessions() or open_runs(include_unavailable=True):
        raise OSError("Finish open LightKeeper runs before installing USB drivers.")

    wizard = Path(sys.executable).with_name("LightKeeper-USB-Drivers.exe")
    if getattr(sys, "frozen", False) and wizard.is_file():
        os.startfile(wizard)
    else:
        if not webbrowser.open("https://github.com/ap--/python-seabreeze/tree/main/os_support"):
            raise OSError("Could not open the Windows driver instructions.")


def check_bundle(report: Path) -> int:
    """Build-time smoke check. Import transports and runtime libraries without opening hardware."""
    import json
    import traceback

    try:
        os.environ.pop("LIGHTKEEPER_SIMULATOR_ONLY", None)
        from importlib.metadata import version
        from zoneinfo import ZoneInfo
        import h5py
        import libusb_package
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from PySide6 import QtWidgets
        from scipy.signal import find_peaks
        from . import VERSION
        from .devices import seabreeze_backend, seabreeze_error
        from .procs import ROOT, entry_args

        app = QtWidgets.QApplication([])
        assert FigureCanvasQTAgg is not None and app is not None
        assert ZoneInfo("America/New_York").key == "America/New_York"
        assert find_peaks([0, 2, 0])[0].tolist() == [1]
        assert (ROOT / "LightKeeper.ico").is_file()
        assert any((ROOT / "lightkeeper/data/nist_asd").glob("*.tsv"))
        with h5py.File("bundled-runtime", "w", driver="core", backing_store=False) as store:
            store["values"] = [1, 2]
            assert store["values"][:].tolist() == [1, 2]
        sb = seabreeze_backend()
        if sb is None:
            raise RuntimeError(seabreeze_error())
        bundle = Path(sys._MEIPASS)
        if not (Path(sb["root"]).is_relative_to(bundle)
                and libusb_package.get_library_path().is_relative_to(bundle)):
            raise RuntimeError("A USB library came from outside the bundle.")
        if entry_args("--watchdog") != [sys.executable, "--watchdog"]:
            raise RuntimeError("The frozen executable will not host the background processes.")
        result = {"ok": True, "lightkeeper": VERSION, "versions": {
            name: version(name) for name in ("PySide6-Essentials", "numpy", "scipy", "matplotlib", "h5py",
                                               "tzdata", "seabreeze", "pyusb", "libusb-package")
        }}
    except Exception:
        result = {"ok": False, "error": traceback.format_exc()}
    report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return 0 if result["ok"] else 1
