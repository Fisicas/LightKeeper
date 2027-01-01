"""Exercise actual Matplotlib mouse callbacks using synthetic spectra only."""
import unittest

import numpy as np
from matplotlib.backend_bases import MouseEvent
import test_dual_display as cases


class OverlayZoomTests(unittest.TestCase):
    setUp = cases.DualDisplayTests.setUp
    _preview = cases.DualDisplayTests._preview

    def test_zoom(self):
        w = self.window
        for i, page in enumerate((self.maya,self.usb)):
            x = np.linspace(350,1000,2048)
            y = (50 + 220*np.exp(-((x-500)/170)**2)-25*np.exp(-((x-761)/2)**2))*(1-i*.25)
            self._preview(page, ["Maya2000 Pro","USB650"][i], x, y, 10000)
            page.darks = {10000:np.ones_like(y)}
            page.dark_source = "Reused backgrounds: " + "1234567890"*300
        w.resize(1500,860)
        w.show()
        self.app.processEvents()
        w._draw_overlay()
        w.canvas.draw()
        self.assertLess(len(w.summary.text()),180)
        self.assertTrue(w.overlay_status.isHidden())
        self.assertIn("1234567890",w.overlay_status.text())
        def drag(canvas,ax,a,b):
            for action, point in [('button_press_event',a),('motion_notify_event',b),('button_release_event',b)]:
                px,py = ax.transData.transform(point)
                MouseEvent(action,canvas,px,py,button=3)._process()
        drag(w.canvas,w.axis,(775,.4),(750,.4))
        np.testing.assert_allclose(w.axis.get_xlim(),[750,775],atol=1)
        self.assertFalse(w.overlay_auto.isChecked())
        self.assertLess(w.axis.get_ylim()[1],.5)
        w.band_zoom.range(750,775)
        self.maya.latest_t += 1000000
        w._draw_overlay()
        self.assertEqual(w.axis.get_xlim(),(750,775))
        lo,hi = w.axis.get_ylim()
        drag(w.canvas,w.axis,(760,lo+.2*(hi-lo)),(760,lo+.8*(hi-lo)))
        self.assertLess(np.ptp(w.axis.get_ylim()),.7*(hi-lo))
        w._overlay_fit_y()
        self.assertEqual(w.axis.get_xlim(),(750,775))
        w.overlay_tb.back()
        self.assertEqual(w.axis.get_xlim(),(750,775))
        w._overlay_full_scale()
        w.overlay_auto.setChecked(True)
        self.assertGreater(np.ptp(w.axis.get_xlim()),400)
        w.band_zoom.range(750, 775)
        w.band_peak.setChecked(True)
        for line in w.lines.values():
            x,y = line.get_data()
            self.assertAlmostEqual(np.nanmax(y[(x >= 750)&(x <= 775)]),1.)
        w._overlay_fit_xy()
        self.assertFalse(w.band_peak.isChecked())
        self.assertGreater(np.ptp(w.axis.get_xlim()),400)
        page = self.usb
        page.history_button.setChecked(False)
        self.assertFalse(page.c_spec.ax[1].get_visible())
        page.history_button.setChecked(True)
        self.assertTrue(page.c_spec.ax[1].get_visible())
        page.compact_stats.setChecked(True)
        self.assertTrue(page.metric_groups["size"].isHidden())
        page.compact_stats.setChecked(False)
        self.assertFalse(page.metric_groups["size"].isHidden())
