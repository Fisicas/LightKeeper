# Windows setup

1. On an x64 Windows 10 or 11 PC, double-click `LightKeeper-0.6.0-Windows-x64-Setup.exe`. Keep **Install USB drivers**
   selected for a fresh Maya2000Pro and USB650 station.
2. Approve the Windows administrator prompt if Setup needs to add the Visual C++ Runtime or USB drivers. Restart Windows
   if asked. If the Visual C++ setup requests a restart before LightKeeper is installed, reopen the installer after restarting.
3. Plug in both spectrometers, close any other spectroscopy app, and open **LightKeeper** from the Start menu. If a device
   is missing after driver setup, reconnect its USB cable, then refresh devices in LightKeeper.
4. Attach the recording drive and select a folder on it in LightKeeper. After a recording, wait for both writers to close
   and the run to finish, then eject the drive in Windows. On a second computer, browse to the run's folder on the drive.

The installer includes the Python runtime, SeaBreeze and libusb, and all scripts needed to record and recover runs. The
Maya2000Pro and USB650 use the included WinUSB driver packages. If Windows needs a driver repair, close LightKeeper
when runs are idle and double-click `LightKeeper-USB-Drivers.exe` in the LightKeeper installation directory, normally
`%LOCALAPPDATA%\Programs\LightKeeper`. Then reconnect the instruments and reopen LightKeeper.

The optional OceanDirect SDK supports the OceanDirect backend for compatible single-instrument runs. Use the licensed
vendor installer to add it if needed.

## Build the installer

Build with 64-bit CPython 3.12 in a separate environment and Inno Setup 6.3 or later. From the checkout, install the
requirements and build into a new directory. These commands are for creating the installer.

```text
python -m pip install -r requirements-windows-build.txt
python -X utf8 tools/build_windows.py --output dist/windows-0.6.0
```

The builder downloads and verifies the upstream driver archive and Microsoft Visual C++ Redistributable, freezes the
application, checks its Qt, HDF5, numerical and USB dependencies without accessing hardware, and emits an offline setup
executable with a SHA-256 sidecar. For an offline build once the Python requirements are installed, pass
`--driver-archive` and `--vc-redist` using the pinned files. Use `--iscc` when the Inno Setup compiler is installed elsewhere.
