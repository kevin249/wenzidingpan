"""主题 4：透明千档盘口与按成交时间绘制的实时分时线。"""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP

from PySide6.QtCore import QLineF, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QWidget

from .. import tdw
from ..config import THEME4_MAX_WIDTH, THEME4_MIN_WIDTH, Config
from ..mcp_depth import depth_is_stale, depth_time_label
from ..providers.base import Quote
from ..symbols import classify
from . import tdw_overlay
from .depth_layout import depth_line_opacities, intraday_depth_scale
from .theme import (
    configured_text_color, direction_color, down_color, fmt_money, fmt_price,
    make_font, region_text_color, up_color, with_opacity,
)
from .time_axis import SESSION_MINUTES, average_points, trading_minute


PLOT_EDGE = 4
CHART_TO_BOOK_WIDTH = 2
PRICE_BAND_PERCENT = 2
RESIZE_EDGE = 10
MIN_ROW_HEIGHT = 46
HEADER_PADDING = 6
HEADER_GAP = 6
HEADER_HEIGHT_FRACTION = .23


def reference_prices(price: float) -> tuple[float, float]:
    value = Decimal(str(price))
    precision = Decimal("0.01") if price >= 1 else Decimal("0.0001")
    return tuple(float((value * factor).quantize(precision, rounding=ROUND_HALF_UP))
                 for factor in (Decimal("1.01"), Decimal("0.99")))


def price_ticks(low: float, high: float, count: int) -> tuple[float, ...]:
    midpoint = (low + high) / 2
    if count <= 1 or low == high:
        return (midpoint,)
    precision = .0001 if high < 1 else .01
    target = max(precision, (high - low) / count)
    unit = 10 ** math.floor(math.log10(target))
    step = next(unit * factor for factor in (1, 2, 5, 10) if unit * factor >= target * (1 - 1e-12))
    first = math.ceil(low / step - 1e-9)
    last = math.floor(high / step + 1e-9)
    return tuple(i * step for i in range(first, last + 1)) or (midpoint,)


def volume_gray(fraction: float, dark_desktop: bool) -> int:
    pale, deep = (245, 153) if dark_desktop else (135, 22)
    return round(pale + (deep - pale) * fraction)


def _depth_code(symbol):
    parsed = classify(symbol)
    return parsed.code if parsed else symbol


class DockedBook(QWidget):
    depth_painted = Signal(object, bool)
    layout_changed = Signal()
    resize_preview = Signal(dict)
    resize_requested = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.config = Config()
        self.setToolTip("买卖挂单共用线性比例。末端带短虚线的挂单量超出显示宽度。")
        self.quotes = {}
        self.depths = {}
        self.trends = {}
        self.expanded = set()
        self.first = 0
        self._base_size = None
        self._standalone_target = None
        self._label_space = 0
        self._receipts = {}
        self._pressed = None
        self._resize_axes = (False, False)
        self._resize_start = None
        self.setMouseTracking(True)
        self._stale_timer = QTimer(self, interval=1000)
        self._stale_timer.timeout.connect(self._expire)

    def configure(self, config, depths):
        self.config = config
        self.depths = depths
        self._receipts.clear()
        wanted = set(config.symbols)
        self.quotes = {key: value for key, value in self.quotes.items() if key in wanted}
        self.expanded.intersection_update(s for s in wanted if config.stock_component_visible(s, "chart"))
        self._measure_prices()
        self.first = min(self.first, self._last_first())
        self.update()

    def set_snapshot(self, snapshot):
        quotes = {q.symbol: q for q in snapshot.quotes}
        trends = snapshot.trends
        changed = []
        for symbol in self.visible_symbols():
            if quotes.get(symbol) != self.quotes.get(symbol):
                changed.append(symbol)
            elif (symbol in self.expanded and self.config.stock_component_visible(symbol, "chart")
                  and self._chart_changed(self.trends.get(symbol), trends.get(symbol))):
                changed.append(symbol)
        self.quotes, self.trends = quotes, trends
        old_space = self._label_space
        self._measure_prices()
        if self._label_space != old_space:
            self._relayout()
        else:
            self._update_rows(changed)

    @staticmethod
    def _chart_changed(previous, current):
        if previous is current:
            return False
        if previous is None or current is None:
            return True
        return (previous.realtime_bars is not current.realtime_bars
                or previous.tdw_points is not current.tdw_points
                or previous.average_prices != current.average_prices)

    def depth_changed(self, code):
        self._update_rows(symbol for symbol in self.visible_symbols() if _depth_code(symbol) == code)

    def _measure_prices(self):
        # Reserve a common column for all rows, independent of which ones are open.
        c = self.config
        metrics = QFontMetrics(self._font(max(c.stock_price_font_size, c.chart_label_font_size),
                                         c.stock_price_bold, c.theme4_price_italic), self)
        prices = [q.price for q in self.quotes.values() if q.price and math.isfinite(q.price)]
        self._label_space = 6 + max(metrics.horizontalAdvance(fmt_price(price))
                                    for price in (prices or [100.0]))

    def _price_width(self, width):
        return min(self._label_space, int((width - 2 * PLOT_EDGE) * .55))

    def _tdw_height(self, height):
        margin = self._plot_margin(height)
        plot = height - margin - self._plot_bottom_inset(margin)
        return max(28, round(plot / 2))

    def layout_size(self, base):
        """Compute temporary expansion from the collapsed viewport, never from the last expansion."""
        self._base_size = QSize(base)
        self.first = min(self.first, self._last_first())
        symbols = self.visible_symbols()
        count = len(self.expanded.intersection(symbols))
        if not count:
            return QSize(base)
        book = base.width() - 2 * PLOT_EDGE - self._price_width(base.width())
        height = self._base_row_height()
        needed = len(symbols) * height + count * self._tdw_height(height)
        return QSize(base.width() + (CHART_TO_BOOK_WIDTH - 1) * book, max(base.height(), round(needed)))

    def _relayout(self):
        if self.isWindow():
            # Standalone panel (the desktop window normally owns screen clamping).
            size = self.layout_size(self._base_size or self.size())
            self._standalone_target = size
            self.resize(size)
            if not self.expanded.intersection(self.visible_symbols()):
                self._base_size = None
        else:
            self.layout_changed.emit()
        self._receipts.clear()
        self.update()

    def _row_rects(self):
        symbols = self.visible_symbols()
        base = self._base_row_height()
        extra = self._tdw_height(base)
        total = len(symbols) * base + len(self.expanded.intersection(symbols)) * extra
        # If the work area is too small, fit the same page without losing the clicked row.
        scale = min(1., self.height() / max(1., total))
        top = 0.
        for symbol in symbols:
            height = (base + (extra if symbol in self.expanded else 0)) * scale
            yield symbol, QRectF(0, top, self.width(), height), base * scale
            top += height

    def _update_rows(self, symbols):
        changed = set(symbols)
        if changed and self.isVisible():
            for symbol, rect, _ in self._row_rects():
                if symbol in changed:
                    self.update(rect.toAlignedRect())

    def page_size(self):
        count = max(1, len(self.config.symbols))
        height = self._base_size.height() if self._base_size else self.height()
        compact_rows = min(2, max(1, height // MIN_ROW_HEIGHT))
        return min(count, max(compact_rows, height // self._preferred_row_height()))

    def _last_first(self):
        return max(0, len(self.config.symbols) - self.page_size())

    def percent_spacing(self):
        return (self.config.stock_price_font_size + self.config.chart_label_font_size) / 2 + 6

    def _plot_margin(self, height):
        return min(self._label_margin(), height * HEADER_HEIGHT_FRACTION)

    def _plot_bottom_inset(self, top):
        if len(self.config.symbols) <= 1:
            return top
        # Only reserve enough space to keep the last depth stroke inside the row.
        return math.ceil(self.config.depth_line_width / 2)

    def _preferred_row_height(self):
        margin = self._label_margin()
        return math.ceil(max(
            margin + self._plot_bottom_inset(margin) + 2 * PRICE_BAND_PERCENT * self.percent_spacing(),
            margin / HEADER_HEIGHT_FRACTION,
        ))

    def _base_row_height(self):
        height = (self._base_size.height() if self._base_size else self.height()) / self.page_size()
        # Extra manual height is spare space, not a gap between stocks.
        if len(self.config.symbols) > 1:
            return min(height, self._preferred_row_height())
        return height

    def _row_height(self):
        return next((height for _, _, height in self._row_rects()), self._base_row_height())

    def preferred_height(self):
        return self._preferred_row_height() * max(1, len(self.config.symbols))

    def minimum_height(self):
        return MIN_ROW_HEIGHT * min(2, max(1, len(self.config.symbols)))

    def _label_margin(self):
        config = self.config
        return max(config.stock_name_font_size, config.stock_price_font_size, config.stock_percent_font_size,
                   config.dark_trade_font_size) + 2

    def visible_symbols(self):
        first = min(self.first, self._last_first())
        return self.config.symbols[first:first + self.page_size()]

    def resizeEvent(self, event):
        if self.isWindow() and event.size() != self._standalone_target:
            self._base_size = None
            self._standalone_target = None
        self.first = min(self.first, self._last_first())
        self._receipts.clear()
        super().resizeEvent(event)

    def showEvent(self, event):
        self._stale_timer.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self._stale_timer.stop()
        self._receipts.clear()
        self._pressed = None
        self._resize_start = None
        super().hideEvent(event)

    def _expire(self):
        self._update_rows(symbol for symbol, (snapshot, drawn) in self._receipts.items()
                          if drawn and depth_is_stale(snapshot))

    def wheelEvent(self, event):
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if delta:
            last = self._last_first()
            first = min(last, self.first)
            self.first = min(last, max(0, first + (-1 if delta > 0 else 1)))
            self._relayout()
        event.accept()

    def resize_edges(self, point):
        inner = point.x() if self._resize_from_left() else self.width() - point.x()
        return inner <= RESIZE_EDGE, self.height() - point.y() <= RESIZE_EDGE

    def _resize_from_left(self):
        return self.config.theme4_snap and self.config.theme4_side == "right"

    def _resize_patch(self, point):
        offset = point - self._pressed
        start = self._resize_start
        width, height = self._resize_axes
        patch = {}
        if width and offset.x():
            dx = -offset.x() if self._resize_from_left() else offset.x()
            target = start.width() + round(dx / self._resize_factor[0])
            patch["theme4_width"] = min(THEME4_MAX_WIDTH, max(THEME4_MIN_WIDTH, target))
        if height and offset.y():
            patch["theme4_height"] = max(1, start.height() + round(offset.y() / self._resize_factor[1]))
        return patch

    def mouseMoveEvent(self, event):
        if self._resize_start is not None:
            self.resize_preview.emit(self._resize_patch(event.globalPosition().toPoint()))
            width, height = self._resize_axes
        else:
            width, height = self.resize_edges(event.position())
        if width and height:
            cursor = Qt.SizeBDiagCursor if self._resize_from_left() else Qt.SizeFDiagCursor
        else:
            cursor = Qt.SizeHorCursor if width else Qt.SizeVerCursor if height else Qt.PointingHandCursor
        self.setCursor(cursor)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed = event.globalPosition().toPoint()
            self._resize_axes = self.resize_edges(event.position())
            if any(self._resize_axes):
                base = self._base_size or self.size()
                self._resize_start = self.window().size() - self.size() + base
                self._resize_factor = (CHART_TO_BOOK_WIDTH if self.width() > base.width() else 1,
                                       self.height() / max(1, base.height()))
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self._pressed is None:
            return
        point = event.globalPosition().toPoint()
        offset = point - self._pressed
        patch = self._resize_patch(point) if self._resize_start is not None else None
        self._resize_start = None
        self._pressed = None
        if patch is not None:
            if patch:
                self.resize_requested.emit(patch)
            else:
                self.resize_preview.emit({})
        elif (offset.manhattanLength() < QApplication.startDragDistance()
              and self.rect().contains(event.position().toPoint())):
            for symbol, rect, _ in self._row_rects():
                if rect.contains(event.position()) and self.config.stock_component_visible(symbol, "chart"):
                    self.expanded.symmetric_difference_update({symbol})
                    self._relayout()
                    break
        event.accept()

    def cancel_click(self):
        self._pressed = None

    def _font(self, size, bold=False, italic=False):
        font = make_font(self.config, pixel_size=size, bold=bold)
        font.setItalic(italic)
        return font

    def _quote_ink(self, setting, change, ink, region):
        config = self.config
        if not config.grayscale:
            automatic = direction_color(config, change) if change else ink
            ink = configured_text_color(setting, automatic)
        return region_text_color(config, ink, region)

    @staticmethod
    def _fit_labels(p, labels, limit, measure):
        fonts = [QFont(font) for _, font in labels]
        base_sizes = [font.pixelSize() for font in fonts]
        scale = 1.0
        step = 1 / max(base_sizes)
        while True:
            widths = [QFontMetrics(font, p.device()).horizontalAdvance(text)
                      for (text, _), font in zip(labels, fonts)]
            extent = measure(widths)
            if extent <= limit or all(font.pixelSize() <= 7 for font in fonts):
                return fonts, widths
            scale = min(scale - step, scale * limit / extent)
            for font, size in zip(fonts, base_sizes):
                font.setPixelSize(max(7, round(size * scale)))

    def _draw_text(self, p, text, rect, align, ink, *, shadow=False, bottom_align=False):
        if ink.alpha() == 0:
            return
        metrics = p.fontMetrics()
        limit = max(1, int(rect.width()))
        if metrics.horizontalAdvance(text) > limit:
            text = metrics.elidedText(text, Qt.ElideRight, limit)
        width = metrics.horizontalAdvance(text)
        x = rect.left()
        if align == Qt.AlignRight:
            x = rect.right() - width
        elif align == Qt.AlignHCenter:
            x = rect.center().x() - width / 2
        if bottom_align:
            # Use the visible glyphs, excluding the empty descent below the name.
            clearance = math.ceil(self.config.depth_line_width / 2) + (2 if shadow else 0)
            y = rect.bottom() - clearance - (metrics.tightBoundingRect(text).bottom() + 1)
        else:
            y = rect.center().y() + (metrics.ascent() - metrics.descent()) / 2
        baseline = QPointF(x, y)
        if shadow:
            glyphs = QPainterPath()
            glyphs.addText(baseline + QPointF(1.7, 1.7), p.font(), text)
            p.fillPath(glyphs, with_opacity(QColor("#000000"), .7 * ink.alphaF()))
        p.setPen(ink)
        p.drawText(baseline, text)

    def _header_fields(self, symbol, quote, code, depth, ink, margin, price_font, price_ink):
        config = self.config
        max_size = max(7, int(margin - 2))
        fields = []
        if config.stock_component_visible(symbol, "name") and quote.name and quote.name not in (symbol, code):
            fields.append((quote.name, self._font(min(config.stock_name_font_size, max_size), config.stock_name_bold,
                                                 config.theme4_name_italic),
                           self._quote_ink(config.stock_name_color, quote.change_percent, ink, "name"),
                           config.theme4_name_shadow))
        stamp = depth_time_label(depth).partition(" ")[2] if depth and depth.available and depth.levels else ""
        fields.append((stamp or "—", price_font, price_ink, config.theme4_price_shadow))
        if config.stock_component_visible(symbol, "dark"):
            fields.append((fmt_money(quote.dark_fund) or "—",
                           self._font(min(config.dark_trade_font_size, max_size), config.dark_trade_bold,
                                      config.theme4_dark_italic),
                           self._quote_ink(config.dark_trade_color, quote.dark_fund, ink, "dark"),
                           config.theme4_dark_shadow))
        change = quote.change_percent
        if config.stock_component_visible(symbol, "percent") and change is not None and math.isfinite(change):
            sign = "+" if change > 0 else ""
            fields.append((f"{sign}{change:.2f}%",
                           self._font(min(config.stock_percent_font_size, max_size), config.stock_percent_bold),
                           self._quote_ink(config.stock_percent_color, change, ink, "percent"), False))
        return fields

    def _draw_header(self, p, fields, fonts, widths, left, margin, row_width):
        gaps = (len(fields) - 1) * HEADER_GAP
        available = max(1, row_width - 2 * HEADER_PADDING)
        extent = sum(widths) + gaps
        stretch = min(1, available / max(1, extent))
        p.save()
        p.translate(HEADER_PADDING if left else row_width - HEADER_PADDING - extent * stretch, 0)
        p.scale(stretch, 1)
        x = 0
        for (text, _, color, shadow), font, width in zip(fields, fonts, widths):
            p.setFont(font)
            self._draw_text(p, text, QRectF(x, 0, width, margin), Qt.AlignLeft, color,
                            shadow=shadow, bottom_align=True)
            x += width + HEADER_GAP
        p.restore()
        return stretch

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        dirty = event.region()
        for symbol, row, base_height in self._row_rects():
            if not dirty.intersects(row.toAlignedRect()):
                continue
            painter.save()
            painter.translate(0, row.top())
            painter.setClipRect(QRectF(0, 0, self.width(), row.height()))
            self._paint_stock(painter, symbol, base_height, row.height() - base_height)
            painter.restore()
        painter.end()

    def _paint_stock(self, p, symbol, height, tdw_height):
        config = self.config
        left = config.theme4_side == "left"
        visible_chart = symbol in self.expanded
        base_width = self._base_size.width() if self._base_size else self.width()
        price_width = self._price_width(base_width)
        units = CHART_TO_BOOK_WIDTH if visible_chart else 1
        book_width = min(base_width - 2 * PLOT_EDGE - price_width,
                         (self.width() - 2 * PLOT_EDGE - price_width) / units)
        plot_width = units * book_width
        width = plot_width + price_width + 2 * PLOT_EDGE
        if not left:
            p.translate(self.width() - width, 0)
        dark = config.theme4_tone == "dark"
        ink = QColor("#fafafa" if dark else "#171717")
        rule = with_opacity(QColor("#777777"), config.theme4_depth_opacity)
        label_ink = region_text_color(config, ink, "chart")
        margin = self._plot_margin(height)
        quote = self.quotes.get(symbol) or Quote(symbol, symbol)
        price_ink = self._quote_ink(config.stock_price_color, quote.change_percent, ink, "price")
        code = _depth_code(symbol)
        depth = self.depths.get(code)
        stale = depth is not None and depth_is_stale(depth)
        levels = depth.levels if depth and depth.available and not stale else ()

        price = quote.price
        have_price = bool(price and math.isfinite(price) and price > 0 and not quote.error)
        plot_bottom = height - self._plot_bottom_inset(margin)
        plot_height = plot_bottom - margin
        center = margin + plot_height / 2
        trend = self.trends.get(symbol) if visible_chart else None
        if trend is not None and (not trend.realtime_bars or len(trend.realtime_bars[-1].time) <= 16):
            trend = None
        if have_price:
            value = Decimal(str(price))
            radius = value * PRICE_BAND_PERCENT / 100
            low, high = float(value - radius), float(value + radius)
            levels = [level for level in levels if low <= level.price <= high and level.volume > 0]
            # Preserve the ±2% book filter, but keep a wider session on the same price axis.
            half_range = float(radius)
            if trend is not None:
                far = max(abs(bar.close - price) for bar in trend.realtime_bars)
                far = max(far, max((abs(v - price) for _, v in trend.average_prices), default=0))
                half_range = max(half_range, far * 1.04)
            scale = plot_height / (2 * half_range)
            spacing = price * scale / 100
        else:
            spacing = plot_height / (2 * PRICE_BAND_PERCENT)
        max_size = max(7, math.floor(spacing))
        price_font = self._font(min(config.stock_price_font_size, max_size, max(7, int(margin - 2))),
                                config.stock_price_bold, config.theme4_price_italic)
        header = self._header_fields(symbol, quote, code, depth, ink, margin, price_font, price_ink)
        count = len(header)
        labels = []
        if have_price:
            upper, lower = reference_prices(price)
            reference_font = self._font(min(config.chart_label_font_size, max_size),
                                        config.stock_price_bold, config.theme4_price_italic)
            labels = [(fmt_price(upper), reference_font), (fmt_price(price), price_font),
                      (fmt_price(lower), reference_font)]
        header_limit = max(1, width - 2 * HEADER_PADDING - (count - 1) * HEADER_GAP)

        def fit_extent(widths):
            return max(sum(widths[:count]) / header_limit,
                       max(widths[count:], default=0) / max(1, price_width - 6))

        fonts, widths = self._fit_labels(p, [(text, font) for text, font, _, _ in header] + labels, 1, fit_extent)
        stretch = self._draw_header(p, header, fonts[:count], widths[:count], left, margin, width)
        drawn = False
        if have_price:
            def y(value):
                return center - (value - price) * scale

            line_ys = (center - spacing, center, center + spacing)
            label_width = min(max(widths[count:]), math.floor((price_width - 6) / stretch))
            plot_start = PLOT_EDGE if left else PLOT_EDGE + price_width
            book_edge = plot_start if left else plot_start + plot_width
            book_end = book_edge + (book_width if left else -book_width)
            price_start = plot_start + plot_width if left else PLOT_EDGE + price_width - label_width * stretch - 6
            if levels and config.theme4_depth_opacity > 0:
                self._draw_book(p, levels, y, book_edge, book_end - book_edge, dark)
                drawn = True
            p.setPen(QPen(rule, .8, Qt.DashLine, Qt.FlatCap))
            for line_y in line_ys:
                p.drawLine(QPointF(plot_start, line_y), QPointF(plot_start + plot_width, line_y))
            if visible_chart:
                rect = QRectF(plot_start, margin, plot_width, plot_height)
                if trend is not None:
                    self._draw_chart(p, trend, rect, y, tdw_height, ink)
                else:
                    p.setFont(self._font(min(config.chart_label_font_size, max_size)))
                    self._draw_text(p, "等待实时分时", rect, Qt.AlignHCenter, label_ink)
            if config.stock_component_visible(symbol, "price"):
                self._draw_prices(p, labels, fonts[count:], line_ys, price_start + 3, label_width,
                                  stretch, price_ink, left)
        else:
            p.setFont(self._font(config.chart_label_font_size))
            self._draw_text(p, quote.error or "等待现价", QRectF(4, margin, width - 8, plot_height),
                            Qt.AlignHCenter, label_ink)
        if depth is not None:
            last = self._receipts.get(symbol)
            if last is None or last[0] is not depth or last[1] != drawn:
                self._receipts[symbol] = (depth, drawn)
                self.depth_painted.emit(depth, drawn)

    def _draw_prices(self, p, labels, fonts, line_ys, start, width, stretch, ink, left):
        align = Qt.AlignLeft if left else Qt.AlignRight
        p.save()
        p.translate(start, 0)
        p.scale(stretch, 1)
        for (label, _), font, cy in zip(labels, fonts, line_ys):
            size = font.pixelSize()
            p.setFont(font)
            rect = QRectF(0, cy - size, width, size * 2)
            self._draw_text(p, label, rect, align, ink, shadow=self.config.theme4_price_shadow)
        p.restore()

    def _draw_book(self, p, levels, y, edge, extent, dark):
        scale = intraday_depth_scale(levels)
        if scale.maximum <= 0:
            return
        hues = {} if self.config.grayscale else {
            "bid": up_color(self.config).hslHueF(), "ask": down_color(self.config).hslHueF(),
        }
        shades = {}
        rows = [(y(level.price), level) for level in levels]
        line_width = self.config.depth_line_width
        opacity = depth_line_opacities(rows, line_width, p.device().devicePixelRatioF())
        for (line_y, level), strength in zip(rows, opacity):
            fraction = min(1.0, scale.fraction(level.volume))
            gray = volume_gray(fraction, dark)
            overflow = level.volume > scale.maximum
            shade = strength, gray, hues.get(level.side, -1), overflow
            # Start at the free tip so the overflow gaps mirror with the dock.
            shades.setdefault(shade, []).append(QLineF(edge + extent * fraction, line_y, edge, line_y))
        for shade in sorted(shades, key=lambda key: (key[0], -key[1])):
            strength, gray, hue, overflow = shade
            if hue < 0:
                color = QColor(gray, gray, gray)
            else:
                color = QColor.fromHslF(hue, .82, .2 + .6 * gray / 255)
            color.setAlphaF(self.config.theme4_depth_opacity * strength)
            pen = QPen(color, line_width, Qt.SolidLine, Qt.FlatCap)
            if overflow:
                unit = min(3.0, abs(extent) / 8) / line_width
                pen.setDashPattern([unit, unit, unit, unit, abs(extent) / line_width, unit])
            p.setPen(pen)
            p.drawLines(shades[shade])

    def _draw_chart(self, p, trend, rect, y, tdw_height, ink):
        bars = trend.realtime_bars
        config = self.config
        plot_width = rect.width()
        p.save()
        p.translate(rect.left(), 0)
        p.setClipRect(QRectF(0, rect.top(), plot_width, rect.height() + tdw_height), Qt.IntersectClip)
        line_width = config.chart_line_width
        fractions = [(trading_minute(bar.time[11:]) or 0) / SESSION_MINUTES for bar in bars]
        averages = average_points(trend.average_prices)
        closes = [bar.close for bar in bars]

        def session_x(fraction):
            return plot_width * fraction

        def x(i):
            return session_x(fractions[i])

        opacity = config.theme4_depth_opacity

        def chart_ink(color, alpha=None):
            color = QColor(ink if config.grayscale else color)
            if alpha is not None:
                color.setAlpha(alpha)
            return with_opacity(color, opacity)

        color = chart_ink(config.chart_line_color)
        pen = QPen(color, line_width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        path = tdw_overlay.series_path(closes, x, y, spacing=1)
        if path.elementCount() > 1:
            p.strokePath(path, pen)
        else:
            p.setPen(pen)
            p.drawPoint(QPointF(x(len(closes) - 1), y(closes[-1])))
        if averages:
            average_color = QColor("#808080" if config.grayscale else config.average_line_color)
            average = tdw_overlay.series_path((price for _, price in averages),
                                               lambda i: session_x(averages[i][0]), y)
            p.strokePath(average, QPen(with_opacity(average_color, opacity), config.average_line_width))

        power, events = tdw.align(trend.tdw_points, (bar.time for bar in bars))
        p.save()
        p.translate(0, rect.bottom())
        guides = tdw_overlay.draw_power_panel(p, power, x, session_x(1), plot_width, tdw_height,
                                               chart_ink, ink, show_caption=False)
        p.restore()
        if config.show_bs_points and guides:
            markers = [(i, tag) for i, _, tag in tdw_overlay.connector_points(events, power, len(bars))]
            for i, tag in tdw_overlay.visible_events(markers, len(bars), x):
                tdw_overlay.draw_tdw_exit(p, x(i), y(bars[i].close), rect.bottom() + guides[tag], chart_ink)
        p.restore()
