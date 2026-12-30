"""Check L2 linear lengths and the overflow indicator for an isolated chart outlier."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QApplication

from stockwidget.config import Config
from stockwidget.mcp_depth import DepthLevel, DepthSnapshot
from stockwidget.ui.depth_layout import depth_volume_scale, intraday_depth_scale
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


@pytest.mark.parametrize("peak", [2639, 100000])
def test_single_outlier_cannot_shrink_the_other_chart_lines(peak):
    levels = book([peak, 417, 532, 131] + [5] * 16)
    scale = intraday_depth_scale(reversed(levels))
    assert scale.fraction(peak) > 1
    assert scale.fraction(532) == pytest.approx(.8)
    assert scale.fraction(417) / scale.fraction(131) == pytest.approx(417 / 131)
    assert depth_volume_scale(levels).maximum == peak  # independent ladders are unchanged


@pytest.mark.parametrize("volumes", [
    [2639, 532] + [1] * 17,  # shallow book
    [299, 100] + [1] * 18,  # no dominant level
    [2639, 2639] + [1] * 50,  # two genuinely large orders
    [2639, 532, float("nan"), 0, -1] + [1] * 17,
])
def test_ordinary_chart_books_keep_the_full_linear_scale(volumes):
    assert intraday_depth_scale(book(volumes)).maximum == volumes[0]


@pytest.mark.parametrize("ratio", [1, 1.5, 2])
def test_intraday_overflow_dashes_only_on_the_distant_order(app, ratio):
    chart = Sparkline()
    chart.set_card_style(True)
    chart.set_display_options(depth_line_width=1)
    levels = (DepthLevel("bid", 190, 2639), DepthLevel("bid", 192, 417),
              DepthLevel("ask", 196, 532), DepthLevel("ask", 210, 100000),
              *(DepthLevel("ask", 193 + i / 100, 5) for i in range(17)))
    chart.set_depth(DepthSnapshot("603986", levels, available=True))
    image = QImage(int(240 * ratio), int(200 * ratio), QImage.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(Qt.transparent)
    with QPainter(image) as painter:
        chart._draw_depth(painter, 240, 200, lambda price: 180.5 - (price - 190) * 25, 200)

    def visible(x, y):
        return image.pixelColor(int(x * ratio), int(y * ratio)).alpha() > 0

    # The clipped line retains its price, two gaps at the tip and a solid body.
    assert [visible(x, 180.5) for x in (40, 43, 46, 49, 52, 238)] == [True, False, True, False, True, True]
    assert not visible(37, 180.5)
    # 532 lots span 160 px, 417 lots span 125.4 px. The off-screen order has no effect.
    assert not visible(78, 30.5) and visible(79, 30.5)
    assert all(visible(x, 30.5) for x in range(80, 238))
    assert not visible(112, 130.5) and visible(114, 130.5)
    chart.close()


@pytest.mark.parametrize("extent", [200, -200])
@pytest.mark.parametrize("ratio", [1, 1.5, 2])
@pytest.mark.parametrize("grayscale", [True, False])
def test_theme4_clips_only_the_outlier_at_the_free_tip(app, extent, ratio, grayscale):
    panel = DockedBook()
    panel.config = Config(display_theme="theme4", grayscale=grayscale, depth_line_width=1)
    levels = (DepthLevel("bid", 190, 2496), DepthLevel("bid", 193.02, 540),
              DepthLevel("ask", 196, 504),
              *(DepthLevel("ask", 194 + i / 100, 5) for i in range(17)))
    image = QImage(int(240 * ratio), int(200 * ratio), QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    image.setDevicePixelRatio(ratio)
    edge = 20 if extent > 0 else 220
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.Antialiasing)
        panel._draw_book(painter, levels, lambda price: 180.5 - (price - 190) * 25,
                         edge, extent, False)

    def visible(distance, y):
        x = edge + (distance if extent > 0 else -distance)
        return image.pixelColor(int(x * ratio), int(y * ratio)).alpha() > 0

    assert [visible(d, 180.5) for d in (1, 187, 190, 193, 196, 199, 202)] == [
        True, True, False, True, False, True, False]
    # Both sides use the same scale: 540 lots span 160 px, 504 lots span 149.33 px.
    assert all(visible(d, 105) for d in range(1, 160))
    assert not visible(162, 105)
    assert visible(148, 30.5) and not visible(151, 30.5)
    panel.close()
