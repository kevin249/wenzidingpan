"""桌面悬浮窗：无边框、半透明、可最前显示、可拖拽。"""

from __future__ import annotations

from dataclasses import replace
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPalette, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSlider,
    QApplication,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMenu,
    QPushButton,
    QGridLayout,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..config import THEME4_MAX_WIDTH, THEME4_MIN_WIDTH, Bounds, Config
from ..desktop import keep_visible_when_inactive
from ..mcp_depth import DepthSnapshot, prefer_closing_book
from ..poller import Snapshot
from ..symbols import classify
from .depth_ladder import DepthLadder
from .docked_book import DockedBook
from .marquee import Marquee
from .quote_row import QuoteRow
from .screen_click import ScreenClickWatcher
from .stealth import STEALTH_THEMES, StealthPanel
from .theme import BORDER, MUTED, TEXT, make_font

HANDLE_SIZE = 20


def _clamp(value: float, low: float, high: float) -> float:
    return min(high, max(low, value))

BUTTON_STYLE = """
QPushButton { border: none; border-radius: 6px; background: transparent; color: #8b93a7; }
QPushButton:hover { background: rgba(255,255,255,0.08); color: #e8eaf0; }
"""
QUIT_BUTTON_STYLE = BUTTON_STYLE + """
QPushButton:hover { background: rgba(240,79,90,0.18); color: #f04f5a; }
"""
BELL_ALERT_STYLE = """
QPushButton { border: 1px solid rgba(240,79,90,0.65); border-radius: 6px;
              background: rgba(240,79,90,0.18); color: #f04f5a; }
QPushButton:hover { background: rgba(240,79,90,0.28); color: #ff6b75; }
"""


class TitleBar(QWidget):
    """标题栏：显示状态，同时是窗口的拖拽把手。"""

    refresh_requested = Signal()
    settings_requested = Signal()
    quit_requested = Signal()
    grayscale_requested = Signal()
    # 未读清零：托盘图标的告警色要跟着一起消，两处指示不能各说各话。
    bell_cleared = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._drag_offset: QPoint | None = None
        self._bell_unread = 0
        self._config: Config | None = None

        self.refresh_button = self._button("⟳", "立即刷新", self.refresh_requested)
        self.bell_button = self._button("BELL", "暂无 MCP 提醒", None)
        self.bell_button.setAccessibleName("MCP 实时提醒")
        self.bell_button.clicked.connect(self._acknowledge_bell)
        self.settings_button = self._button("⚙", "在浏览器中打开设置", self.settings_requested)
        self.grayscale_button = self._button("灰", "切换彩色 / 灰度显示", self.grayscale_requested)
        self.quit_button = self._button("✕", "退出", self.quit_requested, QUIT_BUTTON_STYLE)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 5, 8, 5)
        layout.setSpacing(8)
        layout.addStretch(1)
        layout.addWidget(self.refresh_button)
        layout.addWidget(self.bell_button)
        layout.addWidget(self.settings_button)
        layout.addWidget(self.grayscale_button)
        layout.addWidget(self.quit_button)

    def _button(self, text: str, tip: str, signal: Signal | None, style: str = BUTTON_STYLE) -> QPushButton:
        button = QPushButton(text)
        button.setToolTip(tip)
        button.setCursor(Qt.PointingHandCursor)
        button.setStyleSheet(style)
        if signal is not None:
            button.clicked.connect(signal.emit)
        return button

    def push_bell(self, title: str, body: str) -> None:
        self._bell_unread += 1
        self.bell_button.setText(f"BELL·{min(self._bell_unread, 99)}")
        summary = " ".join(str(body or "").split())[:240]
        self.bell_button.setToolTip(f"{title}\n{summary}".strip())
        self.bell_button.setStyleSheet(BELL_ALERT_STYLE)

    def _acknowledge_bell(self) -> None:
        """用户亲手点掉 BELL：清零并广播出去，托盘图标那一路跟着一起消。"""
        had_unread = self._bell_unread > 0
        self.clear_bell()
        if had_unread:
            self.bell_cleared.emit()

    def clear_bell(self) -> None:
        """程序侧清零，不广播。

        关掉「窗口 BELL」这一路的开关只是把这个按钮收起来，不代表用户看过了——
        广播出去会连带把独立开着的托盘未读数也抹掉，一个通道的设置不该动另一个
        通道的状态。想让两处一起消的是 :meth:`_acknowledge_bell`。
        """
        self._bell_unread = 0
        self.bell_button.setText("BELL")
        self.bell_button.setStyleSheet(BUTTON_STYLE)

    def apply_config(self, config: Config) -> None:
        self._config = config
        self.grayscale_button.setText("彩" if config.grayscale else "灰")
        # BELL 这一路单独可关；藏起来之前先清掉未读数，免得下次开回来还挂着过期计数。
        show_bell = config.mcp_notifications_enabled and config.mcp_bell_window
        if not show_bell:
            self.clear_bell()
        self.bell_button.setVisible(show_bell)
        self._size_buttons(config)

    def _size_buttons(self, config: Config) -> None:
        layout = self.layout()
        left, right, spacing = 12, 8, 8
        size = float(config.font_size)
        if config.display_theme in ("theme3", "theme4"):
            show_bell = not self.bell_button.isHidden()
            left = min(left, self.width() // 12)
            right = min(right, self.width() // 16)
            spacing = min(spacing, self.width() // 20)
            available = self.width() - left - right - (3 + show_bell) * spacing
            # Leave room for the pixel rounding of each fixed-width button.
            size = max(1, min(size, (available - 3) / (4 * 1.7 + show_bell * 4.5)))
        layout.setContentsMargins(left, 5, right, 5)
        layout.setSpacing(spacing)
        extent = round(size * 1.7)
        font = make_font(config, pixel_size=round(size * 0.95))
        for button in (self.refresh_button, self.settings_button, self.grayscale_button, self.quit_button):
            button.setFont(font)
            button.setFixedSize(extent, extent)
        self.bell_button.setFont(font)
        self.bell_button.setFixedSize(round(size * 4.5), extent)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        if self._config is not None and self._config.display_theme in ("theme3", "theme4"):
            self._size_buttons(self._config)

    # 无边框窗口没有系统标题栏，拖拽要自己实现。
    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.window().frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            self.window().move(event.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._drag_offset = None


class ResizeGrip(QWidget):
    """右下角的缩放把手。

    刻意不用 ``QSizeGrip``：缩放要联动字号，而字号变大又会把控件的最小宽度顶大、
    反过来撑宽窗口，挂在 ``resizeEvent`` 上就成了正反馈，一路顶到上限。
    自己接管拖拽，就能只在「用户真的在拖」的时候改缩放。
    """

    drag_started = Signal(QSize)
    dragged = Signal(QSize)  # 拖出来的新窗口尺寸
    drag_finished = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 20x20 只是鼠标热区，不参与任何布局；视觉斜线默认不画。
        self.setFixedSize(20, 20)
        self.setCursor(Qt.SizeFDiagCursor)
        self.setToolTip("拖动调整宽高，主题2内容会自动适配")
        self._origin: QPoint | None = None
        self._start_size = QSize()
        self._hovered = False
        self._always_visible = False

    def set_always_visible(self, visible: bool) -> None:
        self._always_visible = bool(visible)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # 平时完全透明；只有鼠标进入右下角热区（或正在拖）才显示缩放纹理。
        if not (self._always_visible or self._hovered or self._origin is not None):
            return
        painter = QPainter(self)
        painter.setPen(QPen(MUTED, 1.1))
        edge = self.width() - 3
        for offset in (5, 9, 13):
            painter.drawLine(QPointF(edge - offset, edge), QPointF(edge, edge - offset))

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._hovered = True
        self.update()

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._origin is None:
            self._hovered = False
            self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.button() == Qt.LeftButton:
            self._origin = event.globalPosition().toPoint()
            self._start_size = self.window().size()
            self.drag_started.emit(self._start_size)
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._origin is None or not event.buttons() & Qt.LeftButton:
            return
        delta = event.globalPosition().toPoint() - self._origin
        self.dragged.emit(
            QSize(
                self._start_size.width() + delta.x(),
                self._start_size.height() + delta.y(),
            )
        )
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._origin = None
        self._hovered = self.underMouse()
        self.update()
        self.drag_finished.emit()
        event.accept()


class DragHandle(QWidget):
    """鼠标穿透时唯一还接收鼠标的东西：左上角一个可拖动的小把手。

    主窗口开了 ``WindowTransparentForInput`` 之后连自己都点不到了，
    所以把手必须是另一个独立窗口，跟着主窗口走。
    """

    moved = Signal(QPoint)
    # 穿透时整窗不吃鼠标，把手是唯一还能右键的地方，菜单要从这里也能叫出来。
    context_menu_requested = Signal(QPoint)

    def __init__(self) -> None:
        super().__init__(None, Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint)
        keep_visible_when_inactive(self)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedSize(HANDLE_SIZE, HANDLE_SIZE)
        self.setCursor(Qt.SizeAllCursor)
        self.setToolTip("拖动移动组件（鼠标穿透已开启）")
        self._offset: QPoint | None = None
        self._opacity = 1.0

    def set_opacity(self, opacity: float) -> None:
        """独立窗口不在主窗口的合成树里，需要单独同步透明度。"""
        self._opacity = opacity
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setOpacity(self._opacity)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(17, 20, 28, 200))
        painter.drawRoundedRect(QRectF(0, 0, HANDLE_SIZE, HANDLE_SIZE), 6, 6)

        # 四向箭头，示意这里可以拖
        pen = QPen(TEXT, 1.2)
        pen.setCapStyle(Qt.RoundCap)
        painter.setPen(pen)
        mid = HANDLE_SIZE / 2
        arm = HANDLE_SIZE * 0.28
        painter.drawLine(QPointF(mid, mid - arm), QPointF(mid, mid + arm))
        painter.drawLine(QPointF(mid - arm, mid), QPointF(mid + arm, mid))
        for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
            tip = QPointF(mid + dx * arm, mid + dy * arm)
            wing = HANDLE_SIZE * 0.12
            if dx:
                painter.drawLine(tip, QPointF(tip.x() - dx * wing, tip.y() - wing))
                painter.drawLine(tip, QPointF(tip.x() - dx * wing, tip.y() + wing))
            else:
                painter.drawLine(tip, QPointF(tip.x() - wing, tip.y() - dy * wing))
                painter.drawLine(tip, QPointF(tip.x() + wing, tip.y() - dy * wing))

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if event.button() == Qt.LeftButton:
            self._offset = event.globalPosition().toPoint() - self.pos()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._offset is not None and event.buttons() & Qt.LeftButton:
            self.moved.emit(event.globalPosition().toPoint() - self._offset)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._offset = None

    def contextMenuEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self.context_menu_requested.emit(event.globalPos())
        event.accept()


class TickerWindow(QWidget):
    """组件主窗口。"""

    refresh_requested = Signal()
    settings_requested = Signal()
    quit_requested = Signal()
    bounds_changed = Signal(object)
    layout_metrics_changed = Signal(object)
    grayscale_requested = Signal()
    title_buttons_requested = Signal()
    bell_cleared = Signal()
    depth_painted = Signal(object, bool)
    dock_settings_requested = Signal(dict)

    def __init__(self, config: Config) -> None:
        super().__init__()
        self._config = config
        self._rows: dict[str, QuoteRow] = {}
        self._focus_symbol: str | None = None
        self._focus_quotes: list = []
        self._depths: dict[str, DepthSnapshot] = {}
        self._latest_snapshot = None
        self._dock_origin: QPoint | None = None
        self._dock_timer = QTimer(self, singleShot=True, interval=0)
        self._dock_timer.timeout.connect(self._position_dock)
        for screen in QApplication.screens():
            self._watch_dock_screen(screen)
        QApplication.instance().screenAdded.connect(self._watch_dock_screen)
        self._depth_repaint_timer = QTimer(self)
        self._depth_repaint_timer.setSingleShot(True)
        self._depth_repaint_timer.timeout.connect(self._recompose_depth_surface)
        # 主题2 的展开是**全列表级**的：点任意一行价格＝把所有行隐藏的内容一起
        # 显示出来（用户口径 2026-09-23），而不是只展开被点的那一只。
        self._theme2_all_expanded = False
        # 展开期间监听全屏幕点击（win32 低级钩子）——「点任意位置收起」的入口。
        self._screen_click_watcher = ScreenClickWatcher(self)
        # 钩子回调要快进快出，收起动作放回事件循环里做。
        self._screen_click_watcher.clicked.connect(
            self._on_screen_click, Qt.QueuedConnection
        )
        self._transient_geometry_change = False
        self._scale = 1.0
        self._manual_size = False
        self._drag_start_size = QSize()
        self._drag_start_scale = 1.0
        self._pending_card_scale: float | None = None
        # 手动外框下藏起标题栏时真正减掉的高度，开回来时原样加回去；同时记下
        # 当时的 sizeHint（藏着期间改了字号按它等比换算）和减完后的外框高度
        # （外框被任何路径改过，这份记账即作废）。
        self._hidden_title_height = 0
        self._hidden_title_hint = 0
        self._hidden_title_frame = 0
        self._move_drag_offset: QPoint | None = None
        self._move_drag_origin: QPoint | None = None
        self._move_drag_active = False

        self.setAttribute(Qt.WA_TranslucentBackground)
        # 主窗口用的也是 Qt.Tool（不进任务栏），macOS 上同样要盯住这条。
        keep_visible_when_inactive(self)
        self.setWindowTitle("股票行情组件")

        self.handle = DragHandle()
        self.handle.moved.connect(self._on_handle_moved)
        self.handle.installEventFilter(self)
        self.handle.context_menu_requested.connect(self.popup_menu)

        self.title_bar = TitleBar(self)
        self.title_bar.refresh_requested.connect(self.refresh_requested.emit)
        self.title_bar.settings_requested.connect(self.settings_requested.emit)
        self.title_bar.quit_requested.connect(self.quit_requested.emit)
        self.title_bar.grayscale_requested.connect(self.grayscale_requested.emit)
        self.title_bar.bell_cleared.connect(self.bell_cleared.emit)

        # 自选按「设置里的行数」铺成网格：1 行就全部横向排开，2 行就铺两行。
        self.rows_host = QWidget()
        self.rows_layout = QGridLayout(self.rows_host)
        self.rows_layout.setContentsMargins(0, 3, 0, 3)
        self.rows_layout.setSpacing(0)
        self._grid_shape: tuple[int, int] = (0, 0)

        self.scroll = QScrollArea()
        self.scroll.setWidget(self.rows_host)
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QScrollArea.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet(
            "QScrollArea, QScrollArea QWidget { background: transparent; border: none; }"
        )
        # QScrollArea.setWidget() 会把内容控件的 autoFillBackground 自动打开，
        # 从系统调色板刷出一块不透明灰底。挂载后必须对三层表面全部清掉。
        for surface in (self.scroll, self.scroll.viewport(), self.rows_host):
            surface.setAutoFillBackground(False)
            palette = surface.palette()
            palette.setColor(QPalette.Window, QColor(0, 0, 0, 0))
            palette.setColor(QPalette.Base, QColor(0, 0, 0, 0))
            surface.setPalette(palette)

        self.focus_host = QWidget()
        focus_layout = QHBoxLayout(self.focus_host)
        focus_layout.setContentsMargins(0, 0, 0, 0)
        focus_layout.setSpacing(0)
        focus_layout.addWidget(self.scroll, 1)

        self.marquee = Marquee()
        self.stealth = StealthPanel(self)
        self.docked_book = DockedBook(self)
        self.docked_book.depth_painted.connect(self.depth_painted, Qt.QueuedConnection)
        self.docked_book.layout_changed.connect(self._position_dock)
        self.docked_book.resize_preview.connect(self._position_dock)
        self.docked_book.resize_requested.connect(self._commit_dock_resize)
        self.empty_label = QLabel("自选列表为空\n点击 ⚙ 在浏览器里添加代码")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setStyleSheet("color: #8b93a7;")

        # 缩放柄直接悬浮在主窗口右下角，不再用 footer 占据整条底部高度。
        # 视觉上默认透明，鼠标进入 20x20 热区才出现三条斜线。
        self.grip = ResizeGrip(self)
        # Resizing also moves this grip and rebuilds its opacity-effect surface.
        # Finish the grip's native mouse callback before changing that surface.
        self.grip.drag_started.connect(self._on_grip_drag_started, Qt.QueuedConnection)
        self.grip.dragged.connect(self._on_grip_dragged, Qt.QueuedConnection)
        self.grip.drag_finished.connect(self._on_grip_drag_finished, Qt.QueuedConnection)
        self.grip.hide()

        layout = QVBoxLayout(self)
        # 顶层布局不能用默认的 sizeConstraint 自动撑大窗口，否则启动恢复保存高度后，
        # 首批行情控件加入布局时会再次改写外框尺寸。
        layout.setSizeConstraint(QLayout.SetNoConstraint)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)
        layout.addWidget(self.title_bar)
        layout.addWidget(self.empty_label, 1)
        layout.addWidget(self.focus_host, 1)
        layout.addWidget(self.marquee)
        layout.addWidget(self.stealth)
        layout.addWidget(self.docked_book, 1)

        # 顶层透明特效在 Windows 上可能漏掉使用系统调色板的 QLabel。
        # 按主要内容层分别合成，既完整覆盖子控件，又不会重复叠加透明度。
        self._opacity_effects: list[QGraphicsOpacityEffect] = []
        for surface in (self.title_bar, self.empty_label, self.rows_host, self.marquee, self.grip, self.stealth, self.docked_book):
            effect = QGraphicsOpacityEffect(surface)
            surface.setGraphicsEffect(effect)
            self._opacity_effects.append(effect)

        # 未开启鼠标穿透时，窗口里的行情文字、走势图、空白区和按钮都可按住拖动。
        # 滚动条及右下角缩放柄保留各自原本的交互。
        self._install_move_filters(self)

        # 移动和缩放都很频繁，攒一下再写盘。
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self._emit_bounds)

        # 拖动过程中每一像素都重排字体太重，等手停下来再统一缩放。
        self._scale_timer = QTimer(self)
        self._scale_timer.setSingleShot(True)
        self._scale_timer.setInterval(80)
        self._scale_timer.timeout.connect(self._apply_scale)

        self._metrics_timer = QTimer(self)
        self._metrics_timer.setSingleShot(True)
        self._metrics_timer.setInterval(100)
        self._metrics_timer.timeout.connect(
            lambda: self.layout_metrics_changed.emit(self.layout_metrics())
        )

        self.apply_config(config)

    # ------------------------------------------------------------ 外观

    def scaled_config(self) -> Config:
        """主题1按窗口缩放字体；主题2只调整几何尺寸，字体始终保持配置值。"""
        if self._config.display_theme in ("theme2", "theme4", *STEALTH_THEMES):
            return self._config
        if abs(self._scale - 1.0) < 0.01:
            return self._config

        def scaled(value: int, low: int = 7, high: int = 96) -> int:
            return int(round(_clamp(value * self._scale, low, high)))

        return replace(
            self._config,
            font_size=scaled(self._config.font_size, 7, 48),
            stock_name_font_size=scaled(self._config.stock_name_font_size),
            stock_price_font_size=scaled(self._config.stock_price_font_size),
            stock_percent_font_size=scaled(self._config.stock_percent_font_size),
            dark_trade_font_size=scaled(self._config.dark_trade_font_size),
            chart_label_font_size=scaled(self._config.chart_label_font_size),
            theme2_depth_width=scaled(self._config.theme2_depth_width, 24, 1800),
            # 0 表示走势图高度自动，不参与缩放；设了固定高度才跟着窗口一起放大。
            # 区间比配置里的 8–400 宽：那是存盘时的取值范围，缩放后的显示值
            # 不该被它卡住，否则边界上的高度会和周围文字缩得不一样。
            chart_height=(
                scaled(self._config.chart_height, 4, 1200) if self._config.chart_height else 0
            ),
            component_sizes={
                region: {axis: scaled(value, 1, 24576) if value else 0 for axis, value in size.items()}
                for region, size in self._config.component_sizes.items()
            },
        )

    def _focus_config(self, config: Config) -> Config:
        """隐蔽主题复用分时与 B/S 数据缓存，不显示旧工作台绘图区域。"""
        if config.display_theme not in ("depth", "radar"):
            return config
        return replace(config, display_theme="theme1", layout="multi", row_style="top_bottom",
                       visible_rows=1, chart_height=48, theme3_show_tdw=False, show_chart_depth=False)

    def _select_focus(self, symbol: str) -> None:
        if self._config.display_theme in STEALTH_THEMES:
            self.stealth.show_peek(symbol)

    def _render_focus_navigation(self) -> None:
        if self._config.display_theme in STEALTH_THEMES:
            self.stealth.set_quotes(self._focus_quotes, self._rows)
            self._resize_to_grid()

    def apply_config(self, config: Config) -> None:
        previous = self._config
        theme_changed = previous.display_theme != config.display_theme
        if not theme_changed and config.display_theme == "theme4" and previous.theme4_snap and not config.theme4_snap:
            self._dock_origin = self.pos()
        if theme_changed:
            self._cancel_window_drag()
            self._pending_card_scale = None
            self._scale_timer.stop()
            # 几何 profile 虽然由 app 最后 restore，但布局重算发生在它之前。
            # 先切换到目标主题自己的缩放/手动尺寸状态，避免拿旧主题 scale 算一遍字体。
            if config.bounds is None:
                self._scale = 1.0
                self._manual_size = False
            else:
                self._scale = _clamp(config.bounds.scale, 0.6, 3.0)
                self._manual_size = config.bounds.manual_size
            # 标题栏显隐的补偿记账只能属于原主题；跨主题复用会把新主题高度加减错。
            self._hidden_title_height = 0
            self._hidden_title_hint = 0
            self._hidden_title_frame = 0

        self._config = config
        docked = config.display_theme == "theme4"
        self.docked_book.setVisible(docked)
        if docked:
            self.docked_book.configure(config, self._depths)
            if self._latest_snapshot is not None:
                self.docked_book.set_snapshot(self._latest_snapshot)
        self.stealth.apply_config(config)
        chart_height_changed = previous.chart_height != config.chart_height
        component_sizes_changed = previous.component_sizes != config.component_sizes

        flags = Qt.FramelessWindowHint | Qt.Tool
        if config.always_on_top:
            flags |= Qt.WindowStaysOnTopHint
        if config.click_through:
            # 让整窗不吃鼠标事件，点击直接落到下面的程序上。
            flags |= Qt.WindowTransparentForInput
            self._cancel_window_drag()
        if flags != self.windowFlags():
            visible = self.isVisible()
            self.setWindowFlags(flags)
            if visible:
                self.show()  # 改 flag 会隐藏窗口，需要重新显示

        scaled = self.scaled_config()
        # 标题栏高度跟着字号走，而一次配置更新可以同时改字号和藏标题栏
        # （WebUI 一次 POST 就能做到），所以在按新配置重排之前，先记下它此刻
        # 占的高度和与之对应的 sizeHint——藏起来时要减的是这一条。
        title_before = (self.title_bar.height(), self.title_bar.sizeHint().height())
        # 标题栏里除了这四个按钮没有别的东西，关掉就整条收起，省下那一行高度；
        # 用显式 show/hide，避免主题切换后父布局恢复可见性时把旧状态带回来。
        if config.show_title_buttons:
            self.title_bar.show()
        else:
            self.title_bar.hide()
        self.empty_label.setText(
            "自选列表为空\n点击 ⚙ 在浏览器里添加代码"
            if config.show_title_buttons
            else "自选列表为空\n从托盘菜单打开设置添加代码"
        )
        self.setWindowOpacity(1.0)
        for effect in self._opacity_effects:
            effect.setOpacity(config.opacity)
        self.handle.set_opacity(config.opacity)
        self.title_bar.apply_config(scaled)
        self.marquee.apply_config(scaled)
        self.empty_label.setFont(make_font(scaled, 0.9))
        for row in self._rows.values():
            row.apply_config(self._focus_config(scaled))
            row.sparkline.set_split_depth(config.display_theme in ("depth", "radar"))
        if config.display_theme != "theme2":
            self._set_theme2_all_expanded(False)
        elif config.theme2_always_expanded:
            self._set_theme2_all_expanded(True)
        elif previous.theme2_always_expanded:
            # 关闭常驻后恢复点击展开，从收起状态开始。
            self._set_theme2_all_expanded(False)
        if (
            theme_changed
            or previous.row_style != config.row_style
            or previous.visible_rows != config.visible_rows
            or previous.layout != config.layout
        ):
            # Theme 2 固定一列，会改掉网格 shape；切回经典主题或改上中下时
            # 不允许 _lay_out_grid 因“shape 没变”提前返回。
            self._grid_shape = (-1, -1)
        if self._rows:
            if config.display_theme in ("depth", "radar") and self._focus_symbol not in self._rows:
                self._focus_symbol = next(iter(self._rows))
            # 字号会改变每个行情格的 minimumSizeHint，随配置一起刷新内容宽度。
            self._lay_out_grid([self._focus_symbol] if config.display_theme in ("depth", "radar") and self._focus_symbol in self._rows
                               else list(self._rows))

        stealth = config.display_theme in STEALTH_THEMES
        self.stealth.setVisible(stealth)
        self.focus_host.setVisible(not stealth and not docked)
        self._render_focus_navigation()
        single = config.layout == "single" and config.display_theme not in ("theme2", "depth", "radar")
        self.marquee.setVisible(single)
        self.scroll.setVisible(not stealth and not single and bool(self._rows))
        self.scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarAsNeeded if config.display_theme == "theme2" else Qt.ScrollBarAlwaysOff
        )
        self.empty_label.setVisible(not docked and not stealth and not single and not self._rows)
        # Keep the resize hit area available even when the title bar is hidden.
        self.grip.setVisible(not docked and not stealth and not config.click_through)
        self.grip.set_always_visible(config.show_title_buttons)
        self._position_grip()

        # 穿透时整窗不可交互，只留左上角把手能拖。
        self.handle.setVisible(config.click_through and self.isVisible())
        self._move_handle()

        if (
            previous.color_scheme,
            previous.opacity,
            previous.background_color,
            previous.background_alpha,
        ) != (
            config.color_scheme,
            config.opacity,
            config.background_color,
            config.background_alpha,
        ):
            self.update()
        if previous.show_title_buttons != config.show_title_buttons:
            self._compensate_title_bar_height(
                showing=config.show_title_buttons, title_before=title_before
            )
        self._resize_to_grid(
            ensure_chart_height=chart_height_changed,
            ensure_component_size=component_sizes_changed,
        )
        if previous.display_theme == "theme4" and not docked and self._latest_snapshot is not None:
            self.update_snapshot(replace(self._latest_snapshot, updated_symbols=None), "")
        self._schedule_layout_metrics()

    # ------------------------------------------------------------ 右键菜单

    def build_menu(self) -> QMenu:
        """右键菜单：和右上角按钮同一批动作，外加把按钮开回来的开关。

        系统托盘不是哪儿都有（``QSystemTrayIcon.isSystemTrayAvailable()`` 为假时
        整个托盘都不会创建），所以隐藏标题栏后不能只靠托盘找回设置和退出——
        否则重启之后配置还记着隐藏，窗口上就再没有任何入口了。
        """
        menu = QMenu(self)
        menu.addAction("立即刷新", self.refresh_requested.emit)
        if self._config.display_theme in STEALTH_THEMES:
            menu.addAction("隐藏窗口（Ctrl+F2 恢复）", self.hide)
        toggle = menu.addAction("显示标题栏按钮", self.title_buttons_requested.emit)
        toggle.setCheckable(True)
        toggle.setChecked(self._config.show_title_buttons)
        menu.addSeparator()
        menu.addAction("设置…", self.settings_requested.emit)
        menu.addAction("退出", self.quit_requested.emit)
        return menu

    def popup_menu(self, position: QPoint) -> None:
        self.stealth.dismiss()
        menu = self.build_menu()
        menu.exec(position)
        menu.deleteLater()  # 菜单挂在窗口下，不回收的话点一次多一个

    def contextMenuEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        # 子控件（行情文字、按钮）不处理右键，事件会冒泡到这里，整窗都能唤出菜单。
        self.popup_menu(event.globalPos())
        event.accept()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        # SourceOver with alpha zero cannot erase the previous background. Clear
        # the backing store explicitly, including corners exposed by resizing.
        painter.setCompositionMode(QPainter.CompositionMode_Source)
        painter.fillRect(self.rect(), Qt.transparent)
        painter.setCompositionMode(QPainter.CompositionMode_SourceOver)
        if self._config.display_theme == "theme4":
            # Windows 会把全透明像素当成穿透区；让空白边缘也能拖拽。
            painter.fillRect(self.rect(), QColor(128, 128, 128, 1))
        painter.setRenderHint(QPainter.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 12, 12)

        background = QColor(self._config.background_color)
        background.setAlphaF(self._config.background_alpha * self._config.opacity)
        painter.fillPath(path, background)
        if self._config.background_alpha > 0.02:  # 全透明时连边框也不该留
            border = QColor(BORDER)
            border.setAlphaF(BORDER.alphaF() * self._config.opacity)
            painter.setPen(QPen(border, 1))
            painter.drawPath(path)

    # ------------------------------------------------------------ 数据

    def update_snapshot(self, snapshot: Snapshot, _provider_label: str) -> None:
        self._latest_snapshot = snapshot
        if self._config.display_theme == "theme4":
            self.docked_book.set_snapshot(snapshot)
            return
        quotes = snapshot.quotes
        if self._config.layout == "single" and self._config.display_theme not in ("theme2", "depth", "radar"):
            self.marquee.set_quotes(quotes)
        elif snapshot.updated_symbols is not None:
            changed = set(snapshot.updated_symbols)
            scaled = self.scaled_config()
            for quote in quotes:
                if quote.symbol in changed and (row := self._rows.get(quote.symbol)) is not None:
                    row.update_quote(quote, self._focus_config(scaled), snapshot.trends.get(quote.symbol))
            if self._config.display_theme in ("depth", "radar"):
                self._focus_quotes = list(quotes)
                self._render_focus_navigation()
        else:
            self._sync_rows(quotes, snapshot.trends)

    def update_depth(self, snapshot: DepthSnapshot) -> None:
        if (self._config.display_theme == "theme4"
                and prefer_closing_book(self._depths.get(snapshot.symbol), snapshot)):
            return
        self._depths[snapshot.symbol] = snapshot
        if self._config.display_theme == "theme4":
            self.docked_book.depth_changed(snapshot.symbol)
            return
        for raw_symbol, row in self._rows.items():
            symbol = classify(raw_symbol)
            if symbol is not None and symbol.code == snapshot.symbol:
                row.update_depth(snapshot)
        if self._config.display_theme in STEALTH_THEMES:
            self._render_focus_navigation()

    def _schedule_depth_repaint(self) -> None:
        if self._config.display_theme == "theme3" and not self._depth_repaint_timer.isActive():
            self._depth_repaint_timer.start(0)

    def _recompose_depth_surface(self) -> None:
        # Drop the ancestor's cached opacity pixmap as well as the child's dirty
        # region. Defer until callbacks finish; never recreate/delete the effect
        # inside a paint or resize event. All stock updates in a turn coalesce.
        effect = self.rows_host.graphicsEffect()
        if effect is not None and effect.isEnabled():
            effect.setEnabled(False)
            effect.setEnabled(True)
        self.rows_host.update()
        self.scroll.viewport().update()
        self.update()

    def show_mcp_notification(self, title: str, body: str) -> None:
        self.title_bar.push_bell(title, body)

    def clear_mcp_notifications(self) -> None:
        """把窗口上的未读数清掉；用户从托盘那边确认时走这里。"""
        self.title_bar.clear_bell()

    def refresh_bs_signals(self, symbol: str = "") -> None:
        """B/S 工具数据更新时，仅刷新匹配股票的绘图标记。"""
        target = classify(symbol) if symbol else None
        if symbol and target is None:
            return
        for raw, row in self._rows.items():
            parsed = classify(raw)
            if target is None or (parsed is not None and parsed.code == target.code):
                row.refresh_bs_signals()
        if self._config.display_theme in STEALTH_THEMES:
            self._render_focus_navigation()

    def _sync_rows(self, quotes, trends: dict | None = None) -> None:
        trends = trends or {}
        scaled = self.scaled_config()
        row_config = self._focus_config(scaled)
        self._focus_quotes = list(quotes)
        for index, quote in enumerate(quotes):
            row = self._rows.get(quote.symbol)
            if row is None:
                row = QuoteRow(quote.symbol)
                row.apply_config(row_config)
                row.sparkline.set_split_depth(self._config.display_theme in ("depth", "radar"))
                row.sparkline.depth_invalidated.connect(self._schedule_depth_repaint)
                row.sparkline.depth_painted.connect(self.depth_painted, Qt.QueuedConnection)
                row.theme2_expand_requested.connect(self._on_theme2_expand_requested)
                if self._theme2_all_expanded:
                    # 全展开期间来了新行：跟上当前状态，别留一只折叠的。
                    row.set_theme2_expanded(True, notify=False)
                self._install_move_filters(row)
                self._rows[quote.symbol] = row
            row.update_quote(quote, row_config, trends.get(quote.symbol))
            symbol = classify(quote.symbol)
            if symbol is not None:
                row.update_depth(self._depths.get(symbol.code))

        wanted = {q.symbol for q in quotes}
        wanted_codes = {
            symbol.code for quote in quotes if (symbol := classify(quote.symbol)) is not None
        }
        self._depths = {
            code: snapshot for code, snapshot in self._depths.items() if code in wanted_codes
        }
        for symbol in list(self._rows):
            if symbol not in wanted:
                row = self._rows.pop(symbol)
                self.rows_layout.removeWidget(row)
                row.deleteLater()

        focused = self._config.display_theme in ("depth", "radar")
        if focused:
            if self._focus_symbol not in wanted:
                self._focus_symbol = quotes[0].symbol if quotes else None
            self._render_focus_navigation()
        self._lay_out_grid([self._focus_symbol] if focused and self._focus_symbol else
                           [q.symbol for q in quotes])

        single = self._config.layout == "single" and self._config.display_theme not in ("theme2", "depth", "radar")
        self.scroll.setVisible(not focused and not single and bool(self._rows))
        self.empty_label.setVisible(not focused and not single and not self._rows)
        self._resize_to_grid()

    def _grid_size(self, count: int) -> tuple[int, int]:
        """主题2固定一列；主题1仍按设置行数铺网格。"""
        if self._config.display_theme == "theme2":
            return max(count, 1), 1
        rows = max(1, min(self._config.visible_rows, max(count, 1)))
        columns = max(1, -(-count // rows))  # 向上取整
        return rows, columns

    def _lay_out_grid(self, order: list[str]) -> None:
        """按自选顺序从左到右填，填满一行再换下一行。"""
        if self._config.display_theme in STEALTH_THEMES:
            for row in self._rows.values():
                self.rows_layout.removeWidget(row)
                row.setParent(self.rows_host)
                row.hide()
            self._grid_shape = (-1, -1)
            return
        rows, columns = self._grid_size(len(order))
        # 禁止滚动条：内容宿主始终跟随视口宽度，每个 QuoteRow 再按实际格宽
        # 在横向版与窄卡片版之间自适应。
        self.rows_host.setMinimumWidth(0)
        if (rows, columns) == self._grid_shape and all(
            self.rows_layout.indexOf(self._rows[s]) >= 0 for s in order if s in self._rows
        ):
            return  # 形状没变，位置也都在，不必重排

        for row in self._rows.values():
            self.rows_layout.removeWidget(row)
            if row.symbol not in order:
                row.hide()
        for index, symbol in enumerate(order):
            row = self._rows.get(symbol)
            if row is not None:
                self.rows_layout.addWidget(row, index // columns, index % columns)
                row.show()
        old_columns = self._grid_shape[1]
        for column in range(columns, old_columns):
            self.rows_layout.setColumnStretch(column, 0)
        for column in range(columns):
            self.rows_layout.setColumnStretch(column, 1)
        old_rows = self._grid_shape[0]
        for row_index in range(rows, old_rows):
            self.rows_layout.setRowStretch(row_index, 0)
        for row_index in range(rows):
            self.rows_layout.setRowStretch(
                row_index, 1 if self._config.display_theme == "theme2" else 0
            )
        self._grid_shape = (rows, columns)

    def _theme2_target_width(self) -> int:
        """主题2的自然宽度：展开与否都不追加，避免启动尺寸随点击跳动。"""
        if not self._rows:
            return max(150, round(self.scaled_config().font_size * 13))
        width = max(row.theme2_natural_width() for row in self._rows.values()) + 4
        if self._config.show_title_buttons:
            width = max(width, self.title_bar.sizeHint().width() + 2)
        return width

    def _on_theme2_expand_requested(self, symbol: str) -> None:
        """点任意一行的价格 → 切换**全列表**展开态（用户口径 2026-09-23）。

        行内不再自行切换、也不再看鼠标移出（移开不消失）；已展开时再点一次
        价格同样算「点任意位置」，切回收起。
        """
        if self._config.display_theme != "theme2" or self._config.theme2_always_expanded:
            return
        self._set_theme2_all_expanded(not self._theme2_all_expanded)

    def _set_theme2_all_expanded(self, expanded: bool) -> None:
        """统一驱动所有行；临时展开监听外部点击，常驻展开不监听。"""
        expanded = bool(expanded)
        # 开启常驻时可能已经临时展开，状态相同也必须卸下旧监听。
        if expanded and not self._config.theme2_always_expanded:
            self._screen_click_watcher.start()
        else:
            self._screen_click_watcher.stop()
        if expanded == self._theme2_all_expanded:
            return
        self._theme2_all_expanded = expanded
        for row in self._rows.values():
            row.set_theme2_expanded(expanded, notify=False)

    def _on_screen_click(self, global_pos: QPoint) -> None:
        """屏幕任意位置的点击：落在价格热区上放过（交给行内切换），否则收起。"""
        if not self._theme2_all_expanded or self._config.theme2_always_expanded:
            return
        if self._press_on_theme2_price(global_pos):
            return
        self._set_theme2_all_expanded(False)

    def _press_on_theme2_price(self, global_pos: QPoint) -> bool:
        """点击是否落在某一行画布的「价格」热区（整列价格 + 居中文字块）。"""
        for row in self._rows.values():
            canvas = row.theme2_depth
            local = canvas.mapFromGlobal(global_pos)
            if 0 <= local.x() < canvas.width() and 0 <= local.y() < canvas.height():
                if canvas._price_click_target(QPointF(local)):
                    return True
        return False

    # ------------------------------------------------------------ 尺寸

    def _compensate_title_bar_height(
        self, *, showing: bool, title_before: tuple[int, int]
    ) -> None:
        """手动外框下，标题栏显隐要连着外框一起加减那一条高度。

        按标题栏在布局里真实占到的高度同步外框，保证切换按钮时内容区不变。
        自动尺寸由 ``_resize_to_grid`` 重算，不需要补偿。
        """
        if not self._manual_size or (
            self._config.layout == "single" and self._config.display_theme != "theme2"
        ):
            return
        hint = self.title_bar.sizeHint().height()
        if showing:
            # 记账只在「外框还是当初减完时那个高度」的前提下才算数。外框可能被
            # 各种路径改掉——拖右下角、K 线高度撑高（_resize_to_grid 的
            # ensure_chart_height）、屏幕夹取……逐个去清很容易漏，直接比高度就够：
            # 一旦有人动过外框，这份「撤销我刚才那次隐藏」的配对就不成立了。
            if self._hidden_title_hint and self._hidden_title_frame == self.height():
                # 加回来的必须正好是当初减掉的那一条，否则开开关关几次外框就会
                # 跑偏——窗口高度会改变布局分给标题栏的高度，两个方向量出来的并
                # 不相等。外框本来就贴着下限时减掉的是 0，这里加回来的也得是 0，
                # 所以拿 hint 当「有没有记过账」的标记，而不是高度本身。
                # 藏着的时候改过字号的话，标题栏本身会变高变矮，把这个差额
                # 加到当初减掉的高度上——不能按比例缩放：减掉的可能是被下限
                # 夹过的残值（80 的外框只减掉了 24），乘一个比例等于把「没减
                # 成的那部分」也一起放大，内容区就会被标题栏吃掉差额。
                delta = max(0, self._hidden_title_height + hint - self._hidden_title_hint)
            else:
                # 没有记账，或者外框已经被动过——例如重启后配置里就记着隐藏。
                # 这时无从知道当初减了多少，只能按标题栏该占的整条高度补，
                # 内容区维持现状不被挤。
                delta = hint
            self._hidden_title_height = 0
            self._hidden_title_hint = 0
            self._hidden_title_frame = 0
        else:
            # 用改配置之前布局里真实占到的高度，不是 sizeHint：窗口不够高时标题栏
            # 会被压扁，按 sizeHint 减就会多切内容区几个像素；而同一次更新如果连
            # 字号一起改了，此刻的 sizeHint 已经是新字号的，跟正在消失的这条无关。
            laid_out, laid_out_hint = title_before
            delta = laid_out or laid_out_hint or hint
        before = self.height()
        self.resize(self.width(), max(56, before + (delta if showing else -delta)))
        if not showing:
            # 记真正减掉的那点高度：贴着最小高度时 resize 会被夹住，减掉的比
            # delta 少，按 delta 加回来会把外框一次次撑大（80 → 56 → 88）。
            # 配的 hint 必须是与这条高度同时期的那个，否则之后按新旧 hint 比例
            # 换算就会失真。
            self._hidden_title_height = before - self.height()
            self._hidden_title_hint = laid_out_hint or hint
            self._hidden_title_frame = self.height()

    def _chrome_height(self) -> int:
        """标题栏之上的固定高度；标题栏藏起来时它不再占位，窗口跟着收紧。"""
        title = self.title_bar.sizeHint().height() if self._config.show_title_buttons else 0
        return title + 2

    def _resize_to_grid(
        self, *, ensure_chart_height: bool = False, ensure_component_size: bool = False
    ) -> None:
        """高度按网格行数算，宽度按列数摊开——1 行就是全部横向铺满。"""
        chrome = self._chrome_height()
        if self._config.display_theme == "theme4":
            self.setMinimumHeight(0)
            self.setMaximumHeight(16777215)
            self._position_dock()
            return
        if self._config.display_theme in ("depth", "radar"):
            self.setMinimumHeight(0)
            self.setMaximumHeight(16777215)
            size = self.stealth.sizeHint()
            self.resize(size.width() + 2, size.height() + chrome)
            self._keep_on_screen()
            return
        if self._config.display_theme == "theme2":
            self.setMinimumHeight(0)
            self.setMaximumHeight(16777215)
            if not self._rows:
                return
            total_height = chrome + sum(row.sizeHint().height() for row in self._rows.values()) + 8
            width = self._theme2_target_width()
            screen = self.screen()
            if screen is not None:
                geo = screen.availableGeometry()
                needs_scroll = total_height > geo.height()
                total_height = min(total_height, geo.height())
                width = min(
                    width + (
                        self.scroll.verticalScrollBar().sizeHint().width() if needs_scroll else 0
                    ),
                    geo.width(),
                )
            if not self._manual_size:
                self.resize(width, total_height)
            elif ensure_component_size:
                self.resize(max(self.width(), width), max(self.height(), total_height))
            # 用户拖过右下角后，行情刷新/配置重排只适配内容，不再把外框弹回自然尺寸。
            self._keep_on_screen()
            return

        if self._config.layout == "single":
            self.setFixedHeight(chrome + self.marquee.height() + 4)
            return

        self.setMinimumHeight(0)
        self.setMaximumHeight(16777215)
        if not self._rows:
            if not self._manual_size:
                self.resize(self.width(), chrome + 90)
                self._keep_on_screen()
            return

        rows, columns = self._grid_size(len(self._rows))
        # 每只股票的可见组件可能不同，逐网格行取最高卡片，再累加自然高度。
        row_heights = [0] * rows
        for card in self._rows.values():
            index = self.rows_layout.indexOf(card)
            if index >= 0:
                grid_row = self.rows_layout.getItemPosition(index)[0]
                row_heights[grid_row] = max(row_heights[grid_row], card.sizeHint().height())
        height = chrome + sum(row_heights) + 8

        # 宽度直接问网格要：自己按 sizeHint×列数 估会漏掉边距和滚动条，
        # 差那十几像素就会把最右一列的价格裁掉。
        self.rows_layout.activate()
        width = max(
            self.rows_host.sizeHint().width() + 10,
            columns * self._column_floor() + 2,
        )
        screen = self.screen()
        if screen is not None:  # 列太多时别撑出屏幕，剩下的交给横向滚动
            width = min(width, screen.availableGeometry().width())
        if not self._manual_size:
            self.resize(width, height)
        elif ensure_component_size:
            self.resize(max(self.width(), width), max(self.height(), height))
        elif ensure_chart_height and height > self.height():
            # 用户拖过右下角后，普通配置刷新应继续尊重手动外框；但 K 线高度
            # 是明确的像素目标。旧外框放不下时必须补足高度，否则布局只能把
            # 走势图压回原尺寸，看起来就像这个设置完全没有生效。
            self.resize(self.width(), height)
        self._keep_on_screen()

    def _column_floor(self) -> int:
        """自动排版时每列至少要多宽。

        选了左中右就得留够三列的宽度，否则格子一窄，QuoteRow 会自己退回上中下，
        而窗口宽度又是照着退回后的 sizeHint 算的——两边互相迁就就再也回不去了。
        """
        scaled = self.scaled_config()
        row_width = scaled.component_sizes.get("row", {}).get("width", 0)
        if row_width:
            return row_width
        if self._config.display_theme != "theme2" and any(
            size.get("width", 0) for region, size in scaled.component_sizes.items() if region != "canvas"
        ):
            return max((row.sizeHint().width() for row in self._rows.values()),
                       default=round(scaled.font_size * 13)) + 4
        if self._config.display_theme == "theme2":
            return max(148, round(scaled.font_size * 12.5))
        if self._config.display_theme == "theme3":
            return max(round(scaled.font_size * 33),
                       max((row.classic_header_width() for row in self._rows.values()), default=0)) + 4
        if self._config.row_style == "top_bottom":
            return max(
                (row.classic_header_width() for row in self._rows.values()),
                default=round(scaled.font_size * 22),
            ) + 4
        if self._config.row_style != "sides":
            return round(scaled.font_size * 13)
        side_font = max(scaled.stock_name_font_size, scaled.stock_price_font_size)
        # 与 QuoteRow 判定窄卡片的阈值保持一致，再多给几像素避免边界抖动。
        return max(120, round(side_font * 12)) + 4

    def restore_bounds(self, bounds: Bounds | None, available: list) -> None:
        """恢复上次位置前先确认它仍落在某块屏幕上（外接显示器可能已拔掉）。"""
        if self._config.display_theme == "theme4":
            self._dock_origin = None
            if bounds and available:
                saved = QRect(bounds.x, bounds.y, bounds.width, bounds.height)
                target = max(available, key=lambda r: _intersection_area(r, saved))
                if target.intersects(saved):
                    self._dock_origin = saved.topLeft()
                    self._position_dock(rect=target)
                    return
            self._position_dock()
            return
        if self._config.display_theme in STEALTH_THEMES:
            self._scale = 1.0
            self._manual_size = False
            if bounds is not None:
                self.move(bounds.x, bounds.y)
            self._resize_to_grid()
            return
        if bounds is None:
            self._scale = 1.0
            self._manual_size = False
            self.resize(300, 260)
            self._apply_scale()
            if self._config.display_theme in ("depth", "radar"):
                self._resize_to_grid()
            return
        self._scale = _clamp(bounds.scale, 0.6, 3.0)
        self._manual_size = bounds.manual_size
        # 高窗口可以配小字号或较高的股票卡片，不能从外框高度反推并覆盖保存的比例。
        if not available:
            self.resize(bounds.width, bounds.height)
            self.move(bounds.x, bounds.y)
            return

        saved = QRect(bounds.x, bounds.y, bounds.width, bounds.height)
        target = max(available, key=lambda geo: _intersection_area(saved, geo))
        if _intersection_area(saved, target) == 0:
            target = available[0]
        width = min(bounds.width, target.width())
        height = min(bounds.height, target.height())
        x = round(_clamp(bounds.x, target.left(), target.right() - width + 1))
        y = round(_clamp(bounds.y, target.top(), target.bottom() - height + 1))
        self.setGeometry(x, y, width, height)
        # restore_bounds 在构造后的 apply_config 之后调用，恢复比例后需立即刷新字体。
        self._apply_scale()

    def moveEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if hasattr(self, "stealth"):
            self.stealth.dismiss()
        if not self._transient_geometry_change and not (
            self._config.display_theme == "theme4" and self._move_drag_active
        ):
            self._save_timer.start()
        self._move_handle()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if not self._transient_geometry_change:
            self._save_timer.start()
        self._move_handle()
        self._position_grip()

    def _position_grip(self) -> None:
        """把透明缩放热区钉在右下角；它覆盖内容但不挤占任何布局高度。"""
        if not hasattr(self, "grip"):
            return
        self.grip.move(
            max(0, self.width() - self.grip.width() - 2),
            max(0, self.height() - self.grip.height() - 2),
        )
        self.grip.raise_()

    # ------------------------------------------------------------ 整窗拖动

    def _install_move_filters(self, widget: QWidget) -> None:
        """监听整棵控件树，让行情内容区也能发起窗口移动。"""
        widget.installEventFilter(self)
        for child in widget.findChildren(QWidget):
            child.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802 - Qt 命名
        event_type = event.type()
        if event_type in (QEvent.Resize, QEvent.LayoutRequest, QEvent.Show, QEvent.Hide):
            self._schedule_layout_metrics()
        mouse_event = event_type in (
            QEvent.MouseButtonPress,
            QEvent.MouseMove,
            QEvent.MouseButtonRelease,
        )
        if not mouse_event:
            return super().eventFilter(watched, event)
        docked = self._config.display_theme == "theme4"
        if docked and watched not in (self, self.docked_book, self.title_bar, self.handle):
            return False
        if not docked and watched is self.handle:
            return False

        # 标题栏已有等价的原生处理；滚动条、缩放柄和主题2盘口都不能被
        # 整窗移动手势抢占。DepthLadder 内部负责“点股价展开”，若允许这里
        # 把轻微鼠标移动判成拖窗，会导致 mouseRelease 收不到而经常点不开。
        if (not docked and watched is self.title_bar) or isinstance(
            watched, (QAbstractSlider, ResizeGrip, DepthLadder)
        ):
            return super().eventFilter(watched, event)

        if self._config.click_through and watched is not self.handle:
            self._cancel_window_drag()
            return False

        if event_type == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            if docked and watched is self.docked_book and any(self.docked_book.resize_edges(event.position())):
                self._cancel_window_drag()
                return False
            position = event.globalPosition().toPoint()
            self._move_drag_origin = position
            self._move_drag_offset = position - self.frameGeometry().topLeft()
            self._move_drag_active = False
            if docked and watched in (self.title_bar, self.handle):
                event.accept()
                return True
            return False  # 未达到拖动阈值时，按钮仍可正常单击。

        if (
            event_type == QEvent.MouseMove
            and self._move_drag_origin is not None
            and self._move_drag_offset is not None
            and event.buttons() & Qt.LeftButton
        ):
            position = event.globalPosition().toPoint()
            if not self._move_drag_active:
                distance = (position - self._move_drag_origin).manhattanLength()
                if distance < QApplication.startDragDistance():
                    return False
                self._move_drag_active = True
                if docked:
                    self._save_timer.stop()
                    self.docked_book.cancel_click()
                    watched.setCursor(Qt.SizeAllCursor)
                if isinstance(watched, QAbstractButton):
                    watched.setDown(False)
            self.move(position - self._move_drag_offset)
            event.accept()
            return True

        if event_type == QEvent.MouseButtonRelease and event.button() == Qt.LeftButton:
            was_dragging = self._move_drag_active
            offset = self._move_drag_offset
            if was_dragging and isinstance(watched, QAbstractButton):
                watched.setDown(False)
            self._cancel_window_drag()
            if was_dragging:
                if docked and offset is not None:
                    point = event.globalPosition().toPoint()
                    self._finish_dock_drag(point, point - offset)
                    if watched is not self.handle:
                        watched.unsetCursor()
                event.accept()
                return True

        return False

    def _cancel_window_drag(self) -> None:
        self._move_drag_offset = None
        self._move_drag_origin = None
        self._move_drag_active = False

    def _on_grip_drag_started(self, size: QSize) -> None:
        """记录本次手势的外框与比例，配置重排后的实际尺寸就是新基准。"""
        self._drag_start_size = QSize(size)
        self._drag_start_scale = self._scale
        self._pending_card_scale = None
        self._manual_size = True

    def _on_grip_dragged(self, size: QSize) -> None:
        """按外框的限制轴缩放内容，并阻止右、下边缘越出屏幕。"""
        if not self._drag_start_size.isValid():
            self._on_grip_drag_started(self.size())
        size = self._bounded_drag_size(size)
        self.resize(size)
        if self._config.display_theme == "theme2":
            # 主题2拖宽/拖高只改变版面与每行可用空间，绝不联动字号/字体缩放。
            return
        start_height = max(1, self._drag_start_size.height())
        # 只按本次高度变化缩放。自然高度随字号、组件宽高、换行变化，不能拿它
        # 反推比例，否则只改宽度也会放大文字，往返调整还会丢掉原来的字号。
        scale = _clamp(self._drag_start_scale * size.height() / start_height, 0.6, 3.0)
        if self._config.display_theme == "theme3":
            # Keep the active font/config stable while the large TDW card is
            # being resized and receiving quotes. Apply its final scale once
            # after release, outside the grip's native event handler.
            self._pending_card_scale = scale
            return
        if abs(scale - self._scale) > 1e-9:
            self._scale = scale
            self._scale_timer.start()

    def _on_grip_drag_finished(self) -> None:
        pending_scale = self._pending_card_scale
        self._pending_card_scale = None
        card_scale_changed = pending_scale is not None and abs(pending_scale - self._scale) > 1e-9
        if card_scale_changed:
            self._scale = pending_scale
        if self._scale_timer.isActive() or card_scale_changed:
            self._scale_timer.stop()
            self._apply_scale()
        self._drag_start_size = QSize()
        self._save_timer.start()
        self._schedule_layout_metrics()

    def resize_from_settings(self, dimensions: dict) -> None:
        """数字输入与右下角拖拽走同一条缩放路径，位置不变，0 保持当前轴。"""
        if self._config.display_theme == "theme4":
            patch = {f"theme4_{axis}": dimensions[axis] for axis in ("width", "height")
                     if dimensions.get(axis, 0) > 0}
            if patch:
                self._commit_dock_resize(patch)
            return
        if dimensions.get("reset_scale") is True:
            self._scale_timer.stop()
            self._scale = 1.0
            self._apply_scale()
            self.flush_bounds()
            self._schedule_layout_metrics()
        if not dimensions.get("width", 0) and not dimensions.get("height", 0):
            return
        self._on_grip_drag_started(self.size())
        self._on_grip_dragged(QSize(
            dimensions.get("width", 0) or self.width(),
            dimensions.get("height", 0) or self.height(),
        ))
        self._on_grip_drag_finished()
        self.flush_bounds()
        self._schedule_layout_metrics()

    def _schedule_layout_metrics(self) -> None:
        timer = getattr(self, "_metrics_timer", None)
        if timer is not None:
            timer.start()

    def layout_metrics(self) -> dict:
        """仅在 GUI 线程测量；设置服务读取发布后的纯数据快照。"""
        def measure(widget) -> dict:
            return {"width": widget.width(), "height": widget.height(), "visible": widget.isVisible()}

        regions = {"window": measure(self)}
        tdw = {}
        if self._config.display_theme == "theme4":
            regions["canvas"] = measure(self.docked_book)
            return {"theme": "theme4", "scale": 1, "regions": regions, "tdw": tdw}
        if self._rows:
            row = next(iter(self._rows.values()))
            trend = row._display_trend
            power = [value for value in row._minute_tdw_power if value is not None]
            tdw = dict(trade_date=trend.trade_date if trend else '', valid_points=len(power),
                first_time=next(iter(trend.tdw_points), '') if trend else '',
                last_time=next(reversed(trend.tdw_points), '') if trend else '',
                last_power=power[-1] if power else None)
            theme2 = self._config.display_theme == "theme2"
            for region, widget in (
                ("row", row),
                ("name", row.theme2_name_label if theme2 else row.name_label),
                ("dark", row.theme2_dark_label if theme2 else row.dark_box),
                ("chart", row.sparkline), ("canvas", row.theme2_depth),
            ):
                regions[region] = measure(widget)
            if theme2:
                price, percent = row.theme2_depth._price_blocks(row.theme2_depth._layout())
                for key, rect in (("price", price), ("percent", percent)):
                    regions[key] = {"width": round(rect.width()), "height": round(rect.height()), "visible": True}
            else:
                regions["price"] = measure(row.price_label)
                regions["percent"] = measure(row.percent_label)
        return {"theme": self._config.display_theme, "scale": self._scale, "regions": regions, "tdw": tdw}

    def _bounded_drag_size(self, size: QSize) -> QSize:
        # A width-only drag must also preserve a compact window already shorter than 80 px.
        start = self._drag_start_size if self._drag_start_size.isValid() else self.size()
        minimum_height = max(1, min(80, start.height()))
        screen = self.screen()
        if screen is None:
            return QSize(max(1, size.width()), max(minimum_height, size.height()))
        geo = screen.availableGeometry()
        max_width = max(1, geo.right() - max(self.x(), geo.left()) + 1)
        max_height = max(1, geo.bottom() - max(self.y(), geo.top()) + 1)
        min_height = min(minimum_height, max_height)
        return QSize(
            round(_clamp(size.width(), 1, max_width)),
            round(_clamp(size.height(), min_height, max_height)),
        )

    def _keep_on_screen(self) -> None:
        """自动布局可能改变窗口尺寸；完成后保证整个窗口仍在当前屏幕内。"""
        screen = self.screen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        width = min(self.width(), geo.width())
        height = min(self.height(), geo.height())
        x = round(_clamp(self.x(), geo.left(), geo.right() - width + 1))
        y = round(_clamp(self.y(), geo.top(), geo.bottom() - height + 1))
        if (x, y, width, height) != (self.x(), self.y(), self.width(), self.height()):
            self.setGeometry(x, y, width, height)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        if self._config.display_theme == "theme4":
            self._dock_timer.start()
        if self._config.display_theme == "theme2" and self._config.theme2_always_expanded:
            self._set_theme2_all_expanded(True)
        self.handle.setVisible(self._config.click_through)
        self._move_handle()

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._dock_timer.stop()
        if self._config.display_theme == "theme4":
            self._cancel_window_drag()
        self.handle.hide()
        self.stealth.dismiss()
        # 窗口藏起来就不再占着「全屏点击收起」的钩子（进程退出前 Windows 也会
        # 自行回收，这里主动卸载是为了不悬空回调）；顺带把展开态收干净，
        # 免得再显示时行内还留着展开的画布。
        self._set_theme2_all_expanded(False)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self.stealth.dismiss()
        self._screen_click_watcher.stop()
        super().closeEvent(event)

    def _apply_scale(self) -> None:
        """窗口拉大拉小之后，按新的比例把字号和图高重新推一遍。"""
        # apply_config 会按内容重算默认尺寸。拖拽是用户的明确选择，
        # 应在更新字号后恢复，否则鼠标一停窗口就会弹回去。
        dragged_size = self.size()
        self.apply_config(self._config)
        self.resize(dragged_size)

    def _move_handle(self) -> None:
        """把手贴在窗口左上角外沿，不挡住标题栏内容。"""
        if self.handle.isVisible():
            self.handle.move(self.x() + 2, self.y() + 2)

    def _on_handle_moved(self, position: QPoint) -> None:
        self.move(position.x() - 2, position.y() - 2)

    def _finish_dock_drag(self, point: QPoint, origin: QPoint) -> None:
        screen = QApplication.screenAt(point) or self.screen()
        if not screen:
            return
        patch = {}
        if self._config.theme4_snap:
            patch["theme4_side"] = "left" if point.x() < screen.geometry().center().x() else "right"
        self._dock_origin = origin
        self._position_dock(rect=screen.availableGeometry(), side=patch.get("theme4_side"))
        self._dock_origin = self.pos()
        patch["bounds"] = self.current_bounds(stop_pending=True)
        self.dock_settings_requested.emit(patch)

    def _watch_dock_screen(self, screen):
        screen.availableGeometryChanged.connect(self._dock_work_area_changed)

    def _dock_work_area_changed(self, _area):
        if self.isVisible() and self._config.display_theme == "theme4":
            self._dock_timer.start()

    def _commit_dock_resize(self, dimensions):
        self._position_dock(dimensions)
        self._dock_origin = self.pos()
        actual = {"theme4_width": self._dock_base_size.width(), "theme4_height": self._dock_base_size.height()}
        patch = {key: actual[key] for key in dimensions}
        patch["bounds"] = self.current_bounds(stop_pending=True)
        self.dock_settings_requested.emit(patch)
        self._schedule_layout_metrics()

    def _position_dock(self, dimensions=None, *, rect=None, side=None):
        if self._config.display_theme != "theme4" or self._move_drag_active:
            return
        if rect is None:
            screen = self.screen()
            if screen is None:
                return
            rect = screen.availableGeometry()
        sizes = dimensions or {}
        width = min(THEME4_MAX_WIDTH, rect.width(),
                    max(THEME4_MIN_WIDTH, sizes.get("theme4_width", self._config.theme4_width)))
        chrome = self._chrome_height()
        requested_height = sizes.get("theme4_height", self._config.theme4_height)
        height = requested_height or self.docked_book.preferred_height() + chrome
        minimum_height = self.docked_book.minimum_height() + chrome
        height = min(max(height, minimum_height), rect.height())
        side = side or self._config.theme4_side
        edge = rect.left() if side == "left" else rect.right() - width + 1
        origin = self._dock_origin if self._dock_origin is not None else QPoint(edge, rect.top())
        if "theme4_height" in sizes:
            height = min(height, max(minimum_height, rect.bottom() - max(origin.y(), rect.top()) + 1))
        x = edge if self._config.theme4_snap else origin.x()
        if not self._config.theme4_snap and "theme4_width" in sizes:
            width = min(width, max(THEME4_MIN_WIDTH, rect.right() - max(x, rect.left()) + 1))
        # Settings and drag-resizing refer to the collapsed window. Only the
        # visible rows contribute temporary chart width and TDW height.
        self._dock_base_size = QSize(width, height)
        frame = self.layout().contentsMargins()
        horizontal = frame.left() + frame.right()
        canvas = self.docked_book.layout_size(QSize(width - horizontal, height - chrome))
        width = min(rect.width(), canvas.width() + horizontal)
        height = min(rect.height(), canvas.height() + chrome)
        if self._config.theme4_snap and side == "right":
            x = rect.right() - width + 1
        x = round(_clamp(x, rect.left(), rect.right() - width + 1))
        y = round(_clamp(origin.y(), rect.top(), rect.bottom() - height + 1))
        self.setGeometry(x, y, width, height)

    def current_bounds(self, *, stop_pending: bool = False) -> dict:
        """返回当前真实窗口几何；切主题时可先截住旧主题尚未落盘的防抖保存。"""
        if stop_pending:
            self._save_timer.stop()
        geometry = self.geometry()
        return {
            "x": geometry.x(),
            "y": geometry.y(),
            "width": geometry.width(),
            "height": geometry.height(),
            "scale": round(self._scale, 3),
            "manual_size": self._manual_size,
        }

    def _emit_bounds(self) -> None:
        self.bounds_changed.emit(self.current_bounds())

    def flush_bounds(self) -> None:
        """退出前立即保存最后一次位置与比例，不等待防抖定时器。"""
        self._save_timer.stop()
        self._emit_bounds()


def _intersection_area(first: QRect, second: QRect) -> int:
    intersection = first.intersected(second)
    return max(0, intersection.width()) * max(0, intersection.height())
