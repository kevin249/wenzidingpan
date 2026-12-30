"""Adaptive L2 display: keep original book data and geometry, improve tail visibility."""
import math
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from stockwidget.config import Config
from stockwidget.mcp_depth import DepthLevel, DepthSnapshot
from stockwidget.ui.depth_layout import depth_volume_scale
from stockwidget.ui.depth_ladder import DepthLadder
from stockwidget.ui.docked_book import DockedBook
from stockwidget.ui.sparkline import Sparkline


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def book(volumes):
    return tuple(DepthLevel("bid" if i < 2 else "ask", 10 + i * .01, v)
                 for i, v in enumerate(volumes))


def test_scale_is_linear_for_ordinary_books_and_empty_safe():
    scale = depth_volume_scale(book([10, 20, 30, 100]))
    assert scale.strength == 0
    assert [scale.fraction(v) for v in (10, 20, 30, 100)] == pytest.approx([.1, .2, .3, 1])
    assert depth_volume_scale([]).fraction(1) == 0
    assert depth_volume_scale(book([0, float("nan"), -1])).fraction(1) == 0
    assert depth_volume_scale(book([5])).fraction(5) == 1


def test_tail_compression_preserves_order_and_varies_continuously():
    for max_volume in (1000, 1001, 2000, 3999, 4000, 4001, 100000):
        levels = book([1, 100, 500, max_volume])
        scale = depth_volume_scale(levels)
        fractions = [scale.fraction(level.volume) for level in levels]
        assert 0 < fractions[0] < fractions[1] < fractions[2] < fractions[3] == 1
    assert abs(depth_volume_scale(book([100, 1000])).fraction(100) -
               depth_volume_scale(book([100, 1000.01])).fraction(100)) < .001
    assert abs(depth_volume_scale(book([100, 4000])).fraction(100) -
               depth_volume_scale(book([100, 4000.01])).fraction(100)) < .001
    # Lower median works for a single outlier even with only two levels.
    extreme = depth_volume_scale(book([4, 3000]))
    assert extreme.strength == 1
    assert extreme.fraction(4) > .15


@pytest.mark.parametrize("theme", ["theme1", "theme2-left", "theme2-right", "theme3", "theme4-left", "theme4-right"])
def test_extreme_order_does_not_hide_other_levels(app, monkeypatch, theme):
    levels = book([1, 100, 1000, 100000])
    snapshot = DepthSnapshot("600000", levels, available=True)
    image = QImage(600, 240, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    strokes = []
    original = QPainter.drawLine
    original_many = QPainter.drawLines

    def record(painter, *args):
        if len(args) == 2 and painter.pen().capStyle() == Qt.FlatCap and painter.pen().style() == Qt.SolidLine:
            start, end = args
            strokes.append((start.y(), abs(end.x() - start.x())))
        return original(painter, *args)

    def record_many(painter, lines):
        strokes.extend((line.y1(), line.length()) for line in lines)
        return original_many(painter, lines)

    monkeypatch.setattr(QPainter, "drawLine", record)
    monkeypatch.setattr(QPainter, "drawLines", record_many)
    with QPainter(image) as painter:
        if theme.startswith("theme2"):
            widget = DepthLadder()
            widget.apply_config(Config(display_theme="theme2", theme2_side=theme.split("-")[1]))
            widget.resize(600, 240)
            widget.set_depth(snapshot)
            layout = widget._layout()
            span = abs(layout.depth_edge - layout.axis_x)
            widget._draw_depth(painter, layout)
        elif theme.startswith("theme4"):
            # Theme 4 supports mirrored left/right book geometry.
            widget = DockedBook()
            widget.config = Config(display_theme=theme.split("-")[0])
            span = 180
            extent = span if theme.endswith("left") else -span
            widget._draw_book(painter, levels, lambda price: (price - 9.9) * 1000, 300, extent, False)
        else:
            widget = Sparkline()
            widget.set_card_style(theme == "theme3")
            widget.resize(600, 240)
            widget.set_depth(snapshot)
            span = 180
            widget._draw_depth(painter, 600, 240, lambda price: (price - 9.9) * 1000, span)
    widths = sorted(length for _, length in strokes)
    assert len(widths) == 4
    assert len({y for y, _ in strokes}) == 4
    expected = [span * math.log1p(v / 25) / math.log1p(100000 / 25) for v in (1, 100, 1000, 100000)]
    if theme.startswith("theme2"):
        expected = [max(1, v) for v in expected]
    assert widths == pytest.approx(expected)
    assert widths[1] > span * .15
    assert widths[2] > span * .4
    assert max(widths) == pytest.approx(span)
    assert tuple(level.volume for level in snapshot.levels) == (1, 100, 1000, 100000)
    widget.close()
