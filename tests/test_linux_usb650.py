"""Hardware-free checks for USB650 discovery, frame parsing, and exposure handling."""
from __future__ import annotations

import sys
import unittest
from types import ModuleType
from unittest.mock import Mock, call, patch

import numpy as np

from lightkeeper import devices
from lightkeeper.devices import SeaBreezeDevice


class USB650DiscoveryTests(unittest.TestCase):
    def test_reopen_retries_a_usb_timeout_once(self):
        class USBTimeoutError(OSError):
            pass

        core = ModuleType("usb.core")
        core.USBTimeoutError = USBTimeoutError
        device = Mock()
        timed_out = Mock(side_effect=[USBTimeoutError(), USBTimeoutError()])
        denied = Mock(side_effect=PermissionError())
        with patch.dict(sys.modules, {"usb.core": core}), patch.object(devices.time, "sleep"):
            with self.assertRaises(USBTimeoutError):
                devices._open_usb650(device, timed_out)
            with self.assertRaises(PermissionError):
                devices._open_usb650(device, denied)
        self.assertEqual(timed_out.call_count, 2)
        denied.assert_called_once_with()
        device.close.assert_called_once_with()

    def test_linux_discovers_only_usb650_and_opens_the_requested_serial(self):
        core = ModuleType("usb.core")
        usb = ModuleType("usb")
        usb.core = core
        raw_devices = [object(), object()]
        core.find = Mock(return_value=iter(raw_devices))

        handles = [object(), object()]
        wrapped_devices = [object(), object()]
        first = Mock(serial_number="USB2G00001")
        requested = Mock(serial_number="USB2G00002", model="USB650",
                         integration_time_micros_limits=(3_000, 655_350_000),
                         max_intensity=4095)
        requested.wavelengths.return_value = np.linspace(340, 1025, 2048)
        requested._dev.f.spectrometer._dark_pixel_indices = ()
        backend = {
            "version": "2.11.0",
            "root": "/mock/seabreeze",
            "libusb": object(),
            "usb_handle": Mock(side_effect=handles),
            "factory": Mock(side_effect=wrapped_devices),
            "Spectrometer": Mock(side_effect=[first, requested]),
        }
        with (patch.dict(sys.modules, {"usb": usb, "usb.core": core}),
              patch.object(devices, "IS_LINUX", True),
              patch.object(devices, "seabreeze_backend", return_value=backend),
              patch.object(SeaBreezeDevice, "_drain")):
            opened = SeaBreezeDevice("USB2G00002")
        try:
            core.find.assert_called_once_with(find_all=True, idVendor=0x2457, idProduct=0x1014,
                                              backend=backend["libusb"])
            self.assertEqual(backend["usb_handle"].call_args_list, [call(raw) for raw in raw_devices])
            self.assertEqual(backend["factory"].call_args_list, [call(handle) for handle in handles])
            self.assertEqual(backend["Spectrometer"].call_args_list, [call(dev) for dev in wrapped_devices])
            backend["Spectrometer"].from_serial_number.assert_not_called()
            first.close.assert_called_once_with()
            requested.close.assert_not_called()
            self.assertIs(opened.spec, requested)
            self.assertEqual(opened.device_id, "sb:USB2G00002")
        finally:
            opened.close()
        requested.close.assert_called_once_with()


class USB650FrameTests(unittest.TestCase):
    def setUp(self):
        # Isolate the production frame reader from device discovery and USB I/O.
        self.device = SeaBreezeDevice.__new__(SeaBreezeDevice)
        self.device.legacy = True
        self.device.int_us = 20_000
        self.device.wavelengths = np.linspace(340, 1025, 2048)
        self.protocol = Mock()
        self.device._proto = Mock(return_value=self.protocol)
        counts = (np.arange(2048, dtype=np.uint16) * 29) & 0x0FFF
        counts[-1] = 4095
        self.expected = counts
        grouped = counts.reshape(32, 64)
        frame = np.empty((32, 128), dtype=np.uint8)
        frame[:, :64] = grouped & 0x00FF
        frame[:, 64:] = (grouped >> 8) | 0xA0
        self.frame = frame.tobytes() + b"\x69"

    def test_scan_decodes_12_bit_pixels_in_detector_order(self):
        self.protocol.transport.read.return_value = self.frame

        counts = self.device.scan()

        self.protocol.send.assert_called_once_with(0x09)
        self.protocol.transport.read.assert_called_once_with(
            size=8192, timeout_ms=2020, mode="high_speed"
        )
        self.assertEqual(counts.dtype, np.dtype("float64"))
        np.testing.assert_array_equal(counts, self.expected)

    def test_scan_rejects_incomplete_bad_sync_and_wrong_axis(self):
        for frame in (self.frame[:-1], self.frame[:-1] + b"\x00"):
            with self.subTest(length=len(frame), sync=frame[-1:]):
                self.protocol.transport.read.return_value = frame
                with self.assertRaisesRegex(RuntimeError, "invalid USB650 frame"):
                    self.device.scan()

        self.protocol.transport.read.return_value = self.frame
        self.device.wavelengths = self.device.wavelengths[:-1]
        with self.assertRaisesRegex(RuntimeError, "wrong length"):
            self.device.scan()

    def test_usb650_quantizes_and_reports_actual_whole_millisecond_exposure(self):
        self.device.spec = Mock()
        self.device.min_us = 3_000
        self.device.max_us = 60_000_000
        for request, expected in ((1, 3_000), (20_750, 20_000), (70_000_000, 60_000_000)):
            with self.subTest(request=request):
                self.assertEqual(self.device.set_int(request), expected)
                self.assertEqual(self.device.int_us, expected)
                self.device.spec.integration_time_micros.assert_called_with(expected)


if __name__ == "__main__":
    unittest.main()
