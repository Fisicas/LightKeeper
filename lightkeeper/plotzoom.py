"""Right-button range selection for LightKeeper spectrum canvases."""
from PySide6 import QtWidgets as Q, QtGui
import numpy as np


class SpectrumZoom:
    def __init__(self, canvas, toolbar, axes, manual, fit_y, reset, cursor, after_y=None):
        self.canvas, self.toolbar, self.axes = canvas, toolbar, axes
        self.manual, self.fit_y, self.reset = manual, fit_y, reset
        self.cursor, self.after_y = cursor, after_y
        self.start = None
        for name, callback in (("button_press_event", self.press), ("motion_notify_event", self.move),
                               ("button_release_event", self.release), ("key_press_event", self.key)):
            canvas.mpl_connect(name, callback)
        canvas.setToolTip("Right-drag across wavelengths to zoom and fit y. Drag vertically to select y. "
                          "Right-click for O₂ bands. Wheel scales y, Shift+wheel x, Ctrl+wheel both.")

    def key(self, e):
        if e.key == "escape":
            self.cancel()

    def cancel(self):
        if self.start:
            self.start = None
            self.toolbar.remove_rubberband()

    def press(self, e):
        self.cancel()
        if e.button != 3 or e.inaxes not in self.axes or self.toolbar.mode or e.dblclick:
            return
        if self.cursor.annotation is not None and self.cursor.annotation.contains(e)[0]:
            return
        self.canvas.setFocus()
        self.start = e.inaxes, e.x, e.y

    def limits(self, e):
        ax, x, y = self.start
        box = ax.bbox
        u, v = np.clip([e.x,e.y], box.min, box.max)
        return ax, x, y, u, v, abs(u-x) >= abs(v-y)

    def move(self, e):
        if self.start:
            ax, x, y, u, v, horizontal = self.limits(e)
            box = ax.bbox
            xy = (x, box.y0, u, box.y1) if horizontal else (box.x0, y, box.x1, v)
            self.toolbar.draw_rubberband(e, *xy)

    def release(self, e):
        if not self.start or e.button != 3:
            return
        ax, x, y, u, v, horizontal = self.limits(e)
        self.cancel()
        if self.toolbar.mode:
            return
        if max(abs(u-x), abs(v-y)) < 4*self.canvas.devicePixelRatioF():
            self.menu = Q.QMenu(self.canvas)
            self.menu.addAction("O₂ A band   750–775 nm", lambda: self.range(750, 775))
            self.menu.addAction("O₂ B band   682–695 nm", lambda: self.range(682, 695))
            self.menu.addSeparator()
            self.menu.addAction("Fit y to visible wavelengths", self.fit_y)
            self.menu.addAction("Restore full spectrum", self.reset)
            self.menu.aboutToHide.connect(self.menu.deleteLater)
            self.menu.popup(QtGui.QCursor.pos())
            return
        (x0,y0),(x1,y1) = ax.transData.inverted().transform([(x,y),(u,v)])
        if horizontal:
            self.range(x0,x1)
        else:
            self.toolbar.push_current()
            self.manual()
            ax.set_ylim(*sorted((y0,y1)))
            if self.after_y:
                self.after_y(ax)
            self.toolbar.push_current()
            self.canvas.draw_idle()

    def range(self, lo, hi):
        self.toolbar.push_current()
        self.manual()
        self.axes[0].set_xlim(*sorted((lo,hi)))
        self.fit_y()
        self.toolbar.push_current()
        self.canvas.draw_idle()
