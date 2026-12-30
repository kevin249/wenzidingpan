"""L2 line lengths preserve volume ratios across the entire visible book."""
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
    scale = depth_volume_scale(book([10, 20, 30, 90]))
    assert scale.maximum == 90
    assert [scale.fraction(v) for v in (10, 20, 30, 90)] == pytest.approx([1/9, 2/9, 3/9, 1])
    assert depth_volume_scale([]).fraction(1) == 0
    assert depth_volume_scale(book([0, float("nan"), -1])).fraction(1) == 0
    assert depth_volume_scale(book([5])).fraction(5) == 1


@pytest.mark.parametrize("maximum", [1500, 1501, 3000, 4999, 5000, 5001, 100000])
def test_outliers_never_change_relative_line_lengths(maximum):
    levels = book([1, 100, 500, maximum])
    scale = depth_volume_scale(levels)
    assert [scale.fraction(level.volume) for level in levels] == pytest.approx(
        [1 / maximum, 100 / maximum, 500 / maximum, 1]
    )


def test_dense_book_uses_one_ratio_even_for_the_largest_orders():
    levels = book([i + 1 for i in range(1599)] + [10000, 50000, 100000])
    scale = depth_volume_scale(levels)
    for level in levels:
        assert scale.fraction(level.volume) == pytest.approx(level.volume / 100000)


@pytest.mark.parametrize("theme", ["theme1", "theme2-left", "theme2-right", "theme3", "theme4-left", "theme4-right"])
def test_all_themes_draw_exact_ratios_without_compression_markers(app, monkeypatch, theme):
    levels = book([1, 100, 1000, 100000])
    snapshot = DepthSnapshot("600000", levels, available=True)
    image = QImage(600, 240, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    strokes = []
    original = QPainter.drawLine
    original_many = QPainter.drawLines
    original_point = QPainter.drawPoint
    original_points = QPainter.drawPoints
    marks = []

    def record(painter, *args):
        if len(args) == 2 and painter.pen().capStyle() == Qt.FlatCap and painter.pen().style() == Qt.SolidLine:
            start, end = args
            strokes.append((start.y(), abs(end.x() - start.x())))
        return original(painter, *args)

    def record_many(painter, lines):
        strokes.extend((line.y1(), line.length()) for line in lines)
        return original_many(painter, lines)

    def record_point(painter, point):
        marks.append((point.x(), point.y()))
        return original_point(painter, point)

    def record_points(painter, points):
        marks.extend((point.x(), point.y()) for point in points)
        return original_points(painter, points)

    monkeypatch.setattr(QPainter, "drawLine", record)
    monkeypatch.setattr(QPainter, "drawLines", record_many)
    monkeypatch.setattr(QPainter, "drawPoint", record_point)
    monkeypatch.setattr(QPainter, "drawPoints", record_points)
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
    assert widths == pytest.approx([span * f for f in (.00001, .001, .01, 1)])
    assert not marks
    assert max(widths) == pytest.approx(span)
    assert tuple(level.volume for level in snapshot.levels) == (1, 100, 1000, 100000)
    widget.close()
