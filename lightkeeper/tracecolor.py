"""Display-only wavelength colors for the live and combined spectra."""
import numpy as np
from matplotlib.collections import LineCollection
from matplotlib.colors import to_rgb
from matplotlib.legend_handler import HandlerBase
from PySide6 import QtGui, QtWidgets as Q


# CzernyScope's visible trace palette, fixed in nm regardless of zoom or detector.
_NM = (380, 440, 478, 500, 535, 568, 592, 620, 680, 780)
_RGB = np.array([to_rgb(c) for c in (
    "#b19be3", "#8899ed", "#69bafd", "#6bdddc", "#85df99",
    "#c7e283", "#f9c975", "#f69a73", "#ef858e", "#c88296",
)]).T
NEUTRAL = "#c4cbd2"


def wavelength_colors(nm):
    return np.column_stack([np.interp(nm, _NM, channel) for channel in _RGB])


def visible_segments(x, y):
    """Clip only the colored overdraw. Preserve native order, breaks and duplicate x."""
    points = np.column_stack((x, y)).astype(float, copy=False)
    valid = np.isfinite(points).all(axis=1)
    left, right = points[:-1, 0], points[1:, 0]
    keep = (valid[:-1] & valid[1:] & (np.maximum(left, right) >= _NM[0])
            & (np.minimum(left, right) <= _NM[-1]))
    segments = np.stack((points[:-1][keep], points[1:][keep]), axis=1)
    # Interpolate just the boundary vertices for segments crossing 380 or 780 nm.
    for i in (0, 1):
        a, b = segments[:, i], segments[:, 1-i]
        outside = (a[:, 0] < _NM[0]) | (a[:, 0] > _NM[-1])
        start, end = a[outside], b[outside]
        edge = start[:, 0].clip(_NM[0], _NM[-1])
        fraction = (edge - start[:, 0]) / (end[:, 0] - start[:, 0])
        a[outside, 1] = start[:, 1] + fraction * (end[:, 1] - start[:, 1])
        a[outside, 0] = edge
    return segments


class _RainbowKey(HandlerBase):
    def create_artists(self, legend, orig_handle, xdescent, ydescent, width, height, fontsize, trans):
        x = np.linspace(-xdescent, width - xdescent, 25)
        points = np.column_stack((x, np.full_like(x, height / 2 - ydescent)))
        return [LineCollection(np.stack((points[:-1], points[1:]), axis=1),
                               colors=wavelength_colors(np.linspace(380, 780, 24)),
                               linewidths=orig_handle.get_linewidth() * 1.6, capstyle="round", transform=trans)]


def trace_legend(axis, styles, **kwargs):
    handlers = {style.line: _RainbowKey() for style in styles if style.rainbow}
    return axis.legend(loc="upper right", handler_map=handlers, **kwargs)


class TraceColor:
    """Keep a regular line for UV/NIR, cursor reads and axis fitting in either mode."""

    def __init__(self, line, menu, settings, prefix, default, rainbow, changed, gaps=None):
        self.line, self.menu, self.gaps = line, menu, gaps
        self.settings, self.prefix, self.changed = settings, prefix, changed
        self.default, self.default_rainbow = default, rainbow
        color = QtGui.QColor(settings.value(prefix + "_color", default))
        self.color = color.name() if color.isValid() else default
        self.rainbow = settings.value(prefix + "_wavelength", rainbow, type=bool)
        self.band = LineCollection([], linewidths=1.5, capstyle="round", zorder=line.get_zorder() + 0.1)
        line.axes.add_collection(self.band, autolim=False)
        self.by_nm = menu.addAction("Color by wavelength")
        self.uniform = menu.addAction("Uniform color")
        group = QtGui.QActionGroup(menu)
        for action in (self.by_nm, self.uniform):
            action.setCheckable(True)
            group.addAction(action)
        self.by_nm.triggered.connect(lambda: self.set_style(True))
        self.uniform.triggered.connect(lambda: self.set_style(False))
        self.choose = menu.addAction("Choose uniform color…", self.pick_color)
        menu.addAction("Reset trace color", self.reset)
        self._apply()

    def pick_color(self):
        choice = Q.QColorDialog.getColor(QtGui.QColor(self.color), self.line.figure.canvas,
                                         f"{self.line.get_label()} color")
        if choice.isValid():
            self.set_style(False, choice.name())

    def reset(self):
        self.set_style(self.default_rainbow, self.default)

    def set_style(self, rainbow, color=None):
        self.rainbow = rainbow
        if color is not None:
            self.color = color
        self.settings.setValue(self.prefix + "_color", self.color)
        self.settings.setValue(self.prefix + "_wavelength", rainbow)
        self._apply()
        self.changed()
        self.line.figure.canvas.draw_idle()

    def _apply(self):
        (self.by_nm if self.rainbow else self.uniform).setChecked(True)
        swatch = QtGui.QPixmap(14, 14)
        swatch.fill(QtGui.QColor(self.color))
        self.choose.setIcon(QtGui.QIcon(swatch))
        self.line.set_color(NEUTRAL if self.rainbow else self.color)
        if self.gaps is not None:
            self.gaps.set_color(self.line.get_color())
        self.refresh()

    def refresh(self):
        enabled = self.rainbow and self.line.get_visible()
        self.band.set_visible(enabled)
        if not enabled:
            self.band.set_segments([])
            return
        segments = visible_segments(*self.line.get_data())
        if self.gaps is not None and self.gaps.get_paths():
            bridges = [visible_segments(*gap.T) for gap in self.gaps.get_segments()]
            segments = np.concatenate([segments, *bridges])
        self.band.set_segments(segments)
        self.band.set_colors(wavelength_colors(segments[:, :, 0].mean(axis=1)))
