"""Offscreen paired display checks with isolated settings and no recorder processes."""
import datetime as dt
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PySide6 import QtGui, QtWidgets as Q

from lightkeeper.dualui import DualWindow
from lightkeeper.tracecolor import visible_segments, wavelength_colors


class TracePaletteTests(unittest.TestCase):
    def test_native_order_gaps_and_visible_edges(self):
        x = np.array([850., 750., 550., 550., 515., 400., 300.])
        y = np.array([10., 0., -2., 3., np.nan, 4., 9.])
        before = x.copy(), y.copy()
        np.testing.assert_allclose(visible_segments(x, y), [
            [[780, 3], [750, 0]], [[750, 0], [550, -2]], [[550, -2], [550, 3]],
            [[400, 4], [380, 5]],
        ])
        np.testing.assert_array_equal(x, before[0])
        np.testing.assert_array_equal(y, before[1])
        self.assertEqual(visible_segments([], []).shape, (0, 2, 2))
        self.assertEqual(visible_segments([800, 900], [1, 2]).size, 0)
        colors = wavelength_colors([440, 459, 478])
        np.testing.assert_allclose(colors[0], np.array([136, 153, 237]) / 255)
        np.testing.assert_allclose(colors[1], (colors[0] + colors[2]) / 2)


class DualDisplayTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {
            "QT_QPA_PLATFORM": "offscreen",
            "LIGHTKEEPER_HOME": str(Path(folder) / "home"),
            "LIGHTKEEPER_AUTOCONNECT": "0",
            "LIGHTKEEPER_WATCHDOG": "0",
        }))
        self.app = Q.QApplication.instance() or Q.QApplication([])
        self.window = DualWindow(auto_confirm=True)
        self.addCleanup(self.window.close)
        self.window.tabs.setCurrentIndex(2)
        self.maya, self.usb = self.window.windows.values()

    def _preview(self, page, model, wavelengths, counts, int_us, *, offset_ns=0):
        page.state = "PREVIEW"
        page.info = {"model": model, "native_max_counts": 64000 if page is self.maya else 4095}
        page.wl_dev = np.asarray(wavelengths)
        page.axis = page.wl_dev.copy()
        page.latest = np.asarray(counts)
        page.latest_int = int_us
        page.latest_t = 1_796_660_000_000_000_000 + offset_ns
        page.valid = np.ones_like(page.latest, dtype=bool)

    def test_color_choices_survive_redraw_and_reopen(self):
        window = self.window
        maya, usb = window.trace_styles.values()
        self.assertTrue(self.maya.live_color.rainbow and self.usb.live_color.rainbow)
        self._preview(self.maya, "Maya2000 Pro", [375., 490., 520., 550., 610.], [8, 9, 99, 6, 4], 50000)
        self.maya.valid[2] = False
        window._draw_overlay()
        maya.by_nm.trigger()
        np.testing.assert_allclose(maya.band.get_segments()[-1], [[490, 1], [550, 6 / 9]])
        self.assertTrue(np.isnan(maya.line.get_ydata()[2]))
        self.maya.axis += 10
        self.maya.cb_cal.setEnabled(True)
        window._overlay_options_changed()
        self.assertEqual(maya.band.get_segments()[0][0, 0], 385)
        window.overlay_cal["maya"].setChecked(False)
        self.assertEqual(maya.band.get_segments()[0][0, 0], 380)
        with patch.object(Q.QColorDialog, "getColor", return_value=QtGui.QColor()):
            maya.pick_color()
        self.assertTrue(maya.rainbow)
        with patch.object(Q.QColorDialog, "getColor", return_value=QtGui.QColor("#ad2a77")):
            usb.pick_color()
        self.assertEqual(usb.line.get_color(), "#ad2a77")
        usb.by_nm.trigger()
        usb.uniform.trigger()
        self.assertEqual(usb.line.get_color(), "#ad2a77")
        self.maya.live_color.set_style(False, "#ab9876")
        window.settings.sync()
        reopened = DualWindow(auto_confirm=True)
        self.addCleanup(reopened.close)
        self.assertTrue(reopened.trace_styles["maya"].rainbow)
        self.assertEqual(reopened.lines["usb650"].get_color(), "#ad2a77")
        self.assertEqual(reopened.windows["maya"].l_live.get_color(), "#ab9876")
        self.assertTrue(reopened.windows["usb650"].live_color.rainbow)

    def test_live_dark_selection_axes_and_native_support(self):
        window = self.window
        counts = np.full(2304, 100.)
        counts[12] = 200
        counts[13] = 20
        counts[2058:] = -3000
        self._preview(self.maya, "", np.linspace(200, 1220, 2304), counts, 50_000)
        self._preview(self.usb, "USB650", np.linspace(345, 1045, 2048), np.full(2048, 50.), 10_000, offset_ns=26_200)
        self.maya.darks = {50_000: np.full(2304, 30.)}
        self.usb.darks = {50_000: np.full(2048, 20.)}
        self.maya.valid[11] = False
        self.maya.cb_edges.setChecked(True)
        self.assertTrue(window.overlay_dark.isChecked())
        self.assertTrue(self.maya.cb_dark.isChecked())
        window._overlay_options_changed()
        maya_line, usb_line = window.lines.values()
        y = maya_line.get_ydata()
        self.assertTrue(np.isnan(y[:10]).all())
        self.assertTrue(np.isnan(y[11]))
        self.assertTrue(np.isnan(y[2058:]).all())
        np.testing.assert_allclose(window.gap_segments["maya"].get_segments(),
                                   [[(self.maya.wl_dev[10], y[10]), (self.maya.wl_dev[12], y[12])]])
        self.assertIn("Short masked gaps joined", window.overlay_status.text())
        window.overlay_mask.setChecked(False)
        self.assertEqual(window.gap_segments["maya"].get_segments(), [])
        window.overlay_mask.setChecked(True)
        self.assertLess(window.axis.get_xlim()[1], self.maya.wl_dev[-1])
        self.assertAlmostEqual(y[13], -10 / 170)
        self.assertAlmostEqual(np.nanmax(y), 1)
        self.assertAlmostEqual(usb_line.get_ydata()[100], 1)
        self.assertIn("Time difference 26.2 µs", window.overlay_status.text())
        self.assertIn("subtracted matched dark", window.overlay_status.text())
        self.assertIn("no matched dark", window.overlay_status.text())

        window._overlay_full_scale()
        self.assertLess(window.axis.get_ylim()[0], y[13])
        window.overlay_normalize.setChecked(False)
        window.overlay_rate.setChecked(True)
        self.assertAlmostEqual(maya_line.get_ydata()[12], 3400)
        self.assertAlmostEqual(usb_line.get_ydata()[100], 5000)
        self.assertEqual(window.axis.get_ylabel(), "Counts/s")
        window.overlay_log.setChecked(True)
        self.assertTrue(np.isnan(maya_line.get_ydata()[13]))

        window._overlay_scroll(SimpleNamespace(inaxes=window.axis, xdata=500., ydata=2000.,
                                                button="up", key="shift"))
        limits = window.axis.get_xlim()
        self.maya.latest = self.maya.latest * 2
        self.maya.latest_t += 100_000
        window._draw_overlay()
        self.assertFalse(window.overlay_auto.isChecked())
        self.assertEqual(window.axis.get_xlim(), limits)
        window.overlay_auto.setChecked(True)
        self.assertNotEqual(window.axis.get_xlim(), limits)
        self.assertEqual(self.maya.latest[12], 400)
        self.assertEqual(self.maya.darks[50_000][12], 30)

    def test_archive_dark_is_from_the_retained_slot_and_its_own_stream(self):
        window = self.window
        window.archive = SimpleNamespace(streams={
            key: SimpleNamespace(plan=SimpleNamespace(slot_s=1)) for key in window.windows
        })
        start = dt.datetime(2026, 12, 7, 17, tzinfo=dt.timezone.utc)
        for page, wavelength, counts, dark, source, int_us in (
            (self.maya, [550, 500, 470], [100, 200, 300], [10, 20, 30], "pre dark set", 50_000),
            (self.usb, [470, 505, 552], [30, 60, 90], [3, 6, 9], "post dark set", 10_000),
        ):
            raw, reference = np.array(counts), np.array(dark)
            page.viewing = dict(
                spectra=[(start, np.zeros(3), raw), (start + dt.timedelta(seconds=4), np.zeros(3), raw)],
                spectrum_metadata=[(int(start.timestamp()) * 10**9, int_us * 2),
                                   ((int(start.timestamp()) + 4) * 10**9, int_us)],
                stride=4, wl=np.array(wavelength),
                valid=np.ones(3, dtype=bool), model="", darks={int_us: reference},
                dark_source=source, native_max_counts=None,
            )
        window.overlay_normalize.setChecked(False)
        window.overlay_dark.setChecked(True)
        self.assertEqual(window.overlay_status.text().count("no matched dark"), 2)
        window.timeline.setValue(40)
        style = window.trace_styles["maya"]
        style.by_nm.trigger()
        np.testing.assert_allclose(style.band.get_segments()[0], [[550, 90], [500, 180]])
        window.timeline.setValue(0)
        np.testing.assert_allclose(style.band.get_segments()[0], [[550, 100], [500, 200]])
        window.timeline.setValue(40)
        maya_line, usb_line = window.lines.values()
        np.testing.assert_array_equal(maya_line.get_xdata(), [550, 500, 470])
        np.testing.assert_array_equal(maya_line.get_ydata(), [90, 180, 270])
        np.testing.assert_array_equal(usb_line.get_ydata(), [27, 54, 81])
        self.assertIn("subtracted pre dark set", window.overlay_status.text())
        self.assertIn("subtracted post dark set", window.overlay_status.text())


if __name__ == "__main__":
    unittest.main()
