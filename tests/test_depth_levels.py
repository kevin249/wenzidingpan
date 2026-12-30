"""Price levels retain their own quantities; theme 3 follows the candle price window."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from stockwidget.config import Config
from stockwidget.mcp_depth import parse_depth_payload
from stockwidget.ui.depth_ladder import DepthLadder
from stockwidget.ui.sparkline import Sparkline


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def book():
    raw = [{"side": side, "price": base + index / 100, "volume": 1000 + offset + index}
           for side, base, offset in (("bid", 10, 0), ("ask", 200, 1000))
           for index in range(1000)]
    snapshot = parse_depth_payload("600000", {"symbol": "600000", "available": True, "levels": raw})
    assert len(snapshot.levels) == len(raw)
    return snapshot


@pytest.mark.parametrize("theme", ["theme1", "theme3", "left", "right"])
@pytest.mark.parametrize("height", [32, 320])
def test_every_level_is_drawn_with_its_original_volume(app, monkeypatch, book, theme, height):
    image = QImage(600, height, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    strokes = []
    original = QPainter.drawLine

    def record(self, *args):
        pen = self.pen()
        if len(args) == 2 and pen.style() == Qt.SolidLine and pen.capStyle() == Qt.FlatCap:
            start, end = args
            strokes.append((start.y(), abs(end.x() - start.x())))
        return original(self, *args)

    monkeypatch.setattr(QPainter, "drawLine", record)
    try:
        if theme in {"left", "right"}:
            widget = DepthLadder()
            widget.apply_config(Config(display_theme="theme2", theme2_side=theme))
            widget.setFixedSize(600, height)
            # Previously this quote removed all asks from the book.
            widget.set_quote(999, None, QColor("white"))
            widget.set_depth(book)
            layout = widget._layout()
            span = abs(layout.depth_edge - layout.axis_x)
            widget._draw_depth(painter, layout)
        else:
            widget = Sparkline()
            widget.set_card_style(theme == "theme3")
            widget.resize(600, height)
            widget.set_depth(book)
            span = 200
            # Every book price lies outside this hypothetical candle window.
            widget._draw_depth(painter, 600, height, lambda price: 10000 + price, span)
    finally:
        painter.end()
    if theme == "theme3":
        # Price-aligned levels outside the visible candle window must not be
        # squeezed onto an unrelated price tick. Other layouts use full-book axes.
        assert strokes == []
        widget.close()
        return
    assert len(strokes) == len(book.levels)
    assert len({y for y, _ in strokes}) == len(book.levels)
    assert all(0 <= y < height for y, _ in strokes)
    expected = sorted(span * level.volume / 2999 for level in book.levels)
    assert sorted(length for _, length in strokes) == pytest.approx(expected)
    widget.close()


@pytest.mark.parametrize("card", [False, True])
def test_depth_renders_before_candles_arrive(app, monkeypatch, book, card):
    widget = Sparkline()
    widget.resize(500, 240)
    widget.set_card_style(card)
    widget.set_depth(book)
    calls = []
    original = widget._draw_depth

    def record(*args):
        calls.append(True)
        return original(*args)

    monkeypatch.setattr(widget, "_draw_depth", record)
    assert not widget.points
    widget.grab()
    assert calls == [True]


def test_crowded_lines_keep_each_sides_peak_and_sparse_levels():
    from stockwidget.mcp_depth import DepthLevel
    from stockwidget.ui.depth_layout import depth_line_opacities

    rows = [(50.1, DepthLevel("bid", 10, 100)),
            (50.4, DepthLevel("bid", 9.99, 900)),
            (49.9, DepthLevel("ask", 10.01, 50)),
            (56.0, DepthLevel("bid", 9.98, 1))]
    strengths = depth_line_opacities(rows, .8, 1)
    assert 0 < strengths[0] <= .25
    assert strengths[1:] == [1, 1, 1]
    assert depth_line_opacities(rows[::-1], .8, 1) == strengths[::-1]


def test_dense_book_limits_overdraw_at_same_pixel():
    from stockwidget.mcp_depth import DepthLevel
    from stockwidget.ui.depth_layout import depth_line_opacities

    rows = [(10 + i / 100, DepthLevel("ask", 10 + i / 100, i + 1)) for i in range(80)]
    strengths = depth_line_opacities(rows, .8, 1)
    assert strengths[-1] == 1
    assert min(strengths) > 0
    assert sum(strengths[:-1]) <= .81
