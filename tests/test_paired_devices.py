"""Hardware-free contract checks for paired instrument discovery and handoff."""
from __future__ import annotations

import sys
import unittest
from types import ModuleType
from unittest.mock import Mock, call, patch

import numpy as np

from lightkeeper import devices
from lightkeeper.engine import Engine


class PairedDeviceTests(unittest.TestCase):
    def test_bundle_with_usb_import_error_never_invokes_pip(self):
        with (patch.object(devices, "simulator_only", return_value=False),
              patch.object(devices, "seabreeze_backend", return_value=None),
              patch.object(devices, "IS_LINUX", False),
              patch.object(sys, "frozen", True, create=True),
              patch("subprocess.run") as run):
            self.assertFalse(devices.ensure_seabreeze(install=True))
        run.assert_not_called()

    def test_simulator_choices_keep_distinct_serials_scales_and_native_axes(self):
        with patch.dict("os.environ", {"LIGHTKEEPER_SIMULATOR_ONLY": "1"}):
            self.assertEqual(devices.list_devices()[0], [(devices.SIM_ID, devices.SIM_LABEL)])
            choices, error = devices.list_devices(paired=True)
            self.assertIsNone(error)
            self.assertEqual([devices.paired_device_role(label) for _, label in choices], ["maya", "usb650"])
            opened = [devices.open_device(key) for key, _ in choices]
            for device, serial, pixels, full_scale in zip(opened, ("SIM0001", "SIM0002"), (2068, 2048), (65535, 4095)):
                with self.subTest(serial=serial):
                    self.assertEqual(device.serial, serial)
                    self.assertEqual(device.max_counts, full_scale)
                    self.assertEqual(device.wavelengths.shape, (pixels,))
                    reopened = devices.open_by_serial(serial, backends=("SIMULATED",))
                    np.testing.assert_array_equal(device.wavelengths, reopened.wavelengths)

    def test_paired_discovery_and_serial_open_only_probe_expected_products(self):
        maya_backend = "seabreeze-maya2000pro"
        usb650_backend = "seabreeze-usb650"
        raw_maya = object()
        raw_usb650 = object()
        core = ModuleType("usb.core")
        usb = ModuleType("usb")
        usb.core = core
        core.find = Mock(side_effect=lambda idProduct, **_: iter({
            devices.MAYA_PID: (raw_maya,), devices.USB650_PID: (raw_usb650,),
        }[idProduct]))
        raw = {raw_maya: Mock(serial_number="MAYA001"), raw_usb650: Mock(serial_number="USB650001")}
        maya, usb650 = Mock(), Mock()
        for spec, device, model, pixels, max_counts in (
                (maya, raw[raw_maya], "MAYA2000PRO", 2304, 64_000),
                (usb650, raw[raw_usb650], "USB650", 2048, 4095)):
            spec.serial_number = device.serial_number
            spec.model = model
            spec.integration_time_micros_limits = (7200, 65_000_000) if spec is maya else (3000, 655_350_000)
            spec.wavelengths.return_value = np.linspace(200, 1000, pixels)
            spec.max_intensity = max_counts
            spec._dp, spec._nc = ([0, 1] if spec is maya else []), None
            spec.f.spectrometer._normalization_value = 0.98
        fake_backend = {
            "version": "2.11.0", "root": "/mock/seabreeze", "libusb": object(),
            "usb_handle": Mock(side_effect=lambda device: device),
            "device_class": Mock(side_effect=raw.__getitem__),
            "maya_spectrometer": Mock(return_value=maya), "Spectrometer": Mock(return_value=usb650),
        }
        with (patch.dict(sys.modules, {"usb": usb, "usb.core": core}),
              patch.object(devices, "simulator_only", return_value=False),
              patch.object(devices, "seabreeze_backend", return_value=fake_backend),
              patch.object(devices, "_drain_usb_device") as drain,
              patch.object(devices, "_od_list", side_effect=AssertionError("broad discovery")),
              patch.object(devices, "_sb_list", side_effect=AssertionError("broad discovery")),
              patch.object(devices, "drain_usb", side_effect=AssertionError("broad drain")),
              patch.object(devices.SeaBreezeDevice, "_drain")):
            choices, error = devices.list_devices(include_sim=False, paired=True)
            self.assertIsNone(error)
            self.assertEqual([id_ for id_, _ in choices], [f"{maya_backend}:MAYA001", f"{usb650_backend}:USB650001"])
            other_choices, error = devices.list_devices(include_sim=False, paired=True, roles=("usb650",))
            self.assertIsNone(error)
            self.assertEqual(other_choices, [choices[1]])
            with self.assertRaisesRegex(RuntimeError, "requires its spectrometer serial"):
                devices.open_by_serial("", backends=(maya_backend,))
            maya_connection = devices.open_device(choices[0][0])
            usb_connection = devices.open_by_serial("USB650001", backends=(usb650_backend,))
            try:
                self.assertEqual(maya_connection.info()["kind"], maya_backend)
                self.assertEqual(usb_connection.info()["kind"], usb650_backend)
                self.assertEqual(maya_connection.min_us, 8000)
                self.assertTrue(maya_connection.edc)
                self.assertIsNone(maya_connection.nlc)
                self.assertIsNone(usb_connection.edc)
                self.assertEqual(maya_connection.info()["seabreeze_saturation_scale"], 0.98)
                fake_backend["Spectrometer"].from_serial_number.assert_not_called()
            finally:
                maya_connection.close()
                usb_connection.close()
            self.assertEqual(drain.call_args_list, [call(raw_maya), call(raw_usb650), call(raw_usb650),
                                                   call(raw_maya), call(raw_usb650)])
            self.assertEqual(core.find.call_args_list, [
                call(find_all=True, idVendor=devices.OCEAN_VID, idProduct=product, backend=fake_backend["libusb"])
                for product in (devices.MAYA_PID, devices.USB650_PID, devices.USB650_PID,
                                devices.MAYA_PID, devices.USB650_PID)
            ])

    def test_second_preview_skips_active_sibling_of_same_model(self):
        backend = "seabreeze-maya2000pro"
        active, other = Mock(bus=2, address=7), Mock(bus=2, address=9)
        spec = Mock(serial_number="M2")
        sb = dict(usb_handle=lambda raw: raw, device_class=lambda handle: handle,
                  maya_spectrometer=Mock(return_value=spec))
        with (patch.dict(devices._preview_addresses, {(backend, "M2"): (2, 9)}),
              patch.object(devices, "_usb_devices", return_value=[active, other]),
              patch.object(devices, "_drain_usb_device") as drain):
            result = devices.SeaBreezeDevice._open_paired(Mock(backend=backend), sb, "M2")
            self.assertIs(result, spec)
            drain.assert_called_once_with(other)
            sb["maya_spectrometer"].assert_called_once_with(other)

    def test_paired_engine_reopen_pins_backend_and_rejects_changed_axis(self):
        engine = Engine()
        engine.dev = Mock(serial="MAYA001", simulated=False, wavelengths=np.array([450.0, 451.0]),
                          levels=devices.levels(64_000))
        engine.dev.info.return_value = {"kind": "seabreeze-maya2000pro"}
        replacement = Mock(wavelengths=np.array([450.0, 452.0]))
        original = engine.dev
        with (patch.object(engine, "_emit_saved_hot"), patch("lightkeeper.engine.open_by_serial", return_value=replacement) as reopen,
              patch("lightkeeper.engine.time.sleep")):
            engine._device_connected(True, True)
            engine._reopen()
        reopen.assert_called_once_with("MAYA001", True, True, None, ("seabreeze-maya2000pro",))
        replacement.close.assert_called_once_with()
        replacement.set_int.assert_not_called()
        self.assertIs(engine.dev, original)

    def test_maya_eeprom_accepts_full_width_coefficient_without_null(self):
        feature = Mock(_spectrum_length=2304)
        messages = [b"200.0625", b"0.4755", b"-1.389e-5", b"-8.26318141e-11"]
        feature.protocol.receive.side_effect = [bytes((5, slot)) + val.ljust(15, b"\x00")
                                                for slot, val in enumerate(messages, start=1)]
        wavelengths = devices._maya_wavelengths(feature)
        self.assertEqual(wavelengths.size, 2304)
        self.assertEqual(wavelengths[0], 200.0625)
        self.assertAlmostEqual(wavelengths[2067], sum(float(val) * 2067**i for i, val in enumerate(messages)))
        self.assertEqual(feature.protocol.send.call_args_list, [call(5, slot) for slot in range(1, 5)])


if __name__ == "__main__":
    unittest.main()
