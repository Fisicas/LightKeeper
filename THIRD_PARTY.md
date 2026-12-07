# Third-party notices

## OceanDirect SDK (Ocean Insight)
LightKeeper loads the OceanDirect SDK's Python bindings and native library at run time from `OCEANDIRECT_HOME`
(default `C:\Program Files\Ocean Optics\OceanDirect SDK`). The SDK is **not** included in this repository; obtain and
install it from Ocean Insight under their license terms.

## NIST Atomic Spectra Database line lists
`lightkeeper/data/nist_asd/*.tsv` are unmodified output of the NIST Atomic Spectra Database (ASD) lines query,
retrieved 2026-10-31; the query parameters are in `PROVENANCE.json`. Cite as: Kramida, A., Ralchenko, Yu., Reader, J.,
and NIST ASD Team, NIST Atomic Spectra Database (version 5.x), National Institute of Standards and Technology,
Gaithersburg, MD, https://physics.nist.gov/asd.

## Python packages
The Windows application bundle includes CPython, Qt and PySide6 (LGPLv3), NumPy, SciPy, Matplotlib, h5py,
tzdata, python-seabreeze, PyUSB, and libusb-package with libusb. License files and package metadata accompany the
bundle. Qt libraries are separate DLLs and can be replaced with ABI-compatible versions. Source downloads include
[Qt 6.11.2](https://download.qt.io/archive/qt/6.11/6.11.2/submodules/),
[PySide 6.11.2](https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.11.2-src/),
[libusb 1.0.30](https://github.com/libusb/libusb/releases/tag/v1.0.30), and
[libusb-package 1.0.30.1](https://codeload.github.com/pyocd/libusb-package/tar.gz/09711f4056efd55f5591ecfad1826c83b411c7c2).

## Windows prerequisites

The Windows setup extracts the device-specific Ocean Optics INF files and Microsoft-signed catalogs from
[python-seabreeze 2.11.0's driver archive](https://raw.githubusercontent.com/ap--/python-seabreeze/v2.11.0/os_support/windows-driver-files.zip).
It includes Microsoft's [redistributable WinUSB and WDF components](https://learn.microsoft.com/windows-hardware/drivers/wdf/installation-components-for-kmdf-drivers)
and [Visual C++ Redistributable](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist). The build pins both
upstream package hashes. OceanDirect SDK is separately licensed.
