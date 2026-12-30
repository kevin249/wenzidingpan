"""通过 gupiao_ztfx MCP 读取 TDX 深度，并在千档失败时自动降级。"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from PySide6.QtCore import QThread, Signal

from .config import Config
from .market_hours import (
    AFTERNOON_END, SHANGHAI_TZ, OFF_HOURS_WAKE_SECONDS, is_a_share_active_time, active_updates_allowed,
)
from .mcp_bs import record_volatility_bs
from .mcp_notifications import (
    REQUEST_TIMEOUT_SECONDS, SSE_TIMEOUT, _api_key, _bounded, _describe_error, _tool_payload,
    negotiate_protocol,
)
from .mcp_runtime import McpConnection
from .mcp_endpoint import realtime_url
from .symbols import classify

DEPTH_POLL_SECONDS = 5.0
DEPTH_RETRY_SECONDS = 5.0
# 多股票严格串行：上一只深度链完成后至少留这个间隔，再请求下一只。
DEPTH_INTER_SYMBOL_GAP_SECONDS = 0.75
BS_POLL_SECONDS = 60.0
# The volatility tool returns a large strategy payload even for one marker.
# Keep its deadline separate from the fast depth request deadline.
BS_REQUEST_TIMEOUT_SECONDS = 45.0
BS_RETRY_SECONDS = 30.0
MIN_THOUSAND_LEVELS = 11
DEPTH_ERROR_FAILURES = 3
DEPTH_MAX_AGE_SECONDS = 30.0

DEPTH_FULL = "FULL_DEPTH"
DEPTH_TEN = "TEN_LEVEL"
DEPTH_FIVE = "FIVE_LEVEL"
DEPTH_NONE = "NONE"


@dataclass(frozen=True)
class DepthLevel:
    side: str
    price: float
    volume: float


@dataclass(frozen=True)
class DepthSnapshot:
    symbol: str
    levels: tuple[DepthLevel, ...] = ()
    fetched_at: str = ""
    received_at: float = 0.0
    full_depth: bool = False
    available: bool = False
    bid_count: int = 0
    ask_count: int = 0
    reason: str = ""
    depth_mode: str = DEPTH_NONE
    requested_depth: int = 0
    full_depth_failures: int = 0
    using_cached_full_depth: bool = False
    latest_depth_mode: str = DEPTH_NONE
    source_at: str = ""


def depth_sample_time(snapshot: DepthSnapshot, *, use_received: bool = True) -> float:
    """Use the upstream data clock, never replace it with the response clock."""
    for value in (snapshot.source_at, snapshot.fetched_at):
        if not value:
            continue
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=SHANGHAI_TZ)
            return stamp.timestamp()
        except (ValueError, TypeError, OverflowError):
            continue
    return snapshot.received_at if use_received else 0.0


def depth_is_stale(snapshot: DepthSnapshot, now: float | None = None, *,
                   active_only: bool = True) -> bool:
    current = time.time() if now is None else now
    if active_only and not is_a_share_active_time(datetime.fromtimestamp(current, SHANGHAI_TZ)):
        return False
    sampled = depth_sample_time(snapshot)
    return bool(sampled and current - sampled > DEPTH_MAX_AGE_SECONDS)


def prefer_closing_book(previous: DepthSnapshot | None, incoming: DepthSnapshot) -> bool:
    """Keep a same-session closing book when a late push or a weaker query arrives."""
    if not (previous and previous.available and previous.full_depth and previous.levels):
        return False
    now = datetime.fromtimestamp(time.time(), SHANGHAI_TZ)
    if now.time() <= AFTERNOON_END:
        return False
    sampled = depth_sample_time(previous)
    closing = datetime.combine(now.date(), AFTERNOON_END, SHANGHAI_TZ).timestamp()
    if not closing - DEPTH_MAX_AGE_SECONDS <= sampled <= now.timestamp():
        return False
    return (not incoming.available or not incoming.full_depth or not incoming.levels
            or depth_sample_time(incoming) < sampled)


def depth_time_label(snapshot: DepthSnapshot) -> str:
    sampled = depth_sample_time(snapshot)
    if not sampled:
        return "时间未知"
    stamp = datetime.fromtimestamp(sampled, SHANGHAI_TZ)
    prefix = "采样" if depth_sample_time(snapshot, use_received=False) else "接收"
    return f"{prefix} {stamp:%H:%M:%S}"


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def _positive_int(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _raw_levels(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows = payload.get("levels")
    if isinstance(rows, list):
        return [row for row in rows if isinstance(row, dict)]

    thousand = payload.get("thousand")
    nested = thousand.get("levels") if isinstance(thousand, dict) else None
    if not isinstance(nested, dict):
        return []

    flattened: list[dict[str, Any]] = []
    for side in ("bid", "ask"):
        values = nested.get(side)
        if not isinstance(values, list):
            continue
        for row in values:
            if isinstance(row, dict):
                flattened.append({**row, "side": str(row.get("side") or side)})
    return flattened


def _depth_mode(
    payload: dict[str, Any],
    *,
    requested_depth: int,
    bid_count: int,
    ask_count: int,
    level_count: int,
) -> str:
    upstream_available = (
        bool(payload.get("available")) and level_count > 0
        and payload.get("verified") is not False
        and payload.get("service_ready") is not False
    )
    # FULL_DEPTH 是本地千档分布显示模式，不再要求 0559 与 054E 总量相等。
    # 新服务明确声明分布可用；交易所全簿覆盖状态仍保留在服务端。
    distribution = bool(
        upstream_available
        and payload.get("distribution_ready") is True
        and payload.get("verified") is True
        and payload.get("service_ready") is True
        and payload.get("method") in {"active_protocol_0559", "realtime_depth_snapshot"}
    )
    full = bool(
        upstream_available
        and payload.get("full_depth_verified") is True
        and payload.get("depth_limit_reached") is not True
    )
    if distribution or full:
        return DEPTH_FULL
    if not upstream_available:
        return DEPTH_NONE

    kind = str(payload.get("book_kind") or "").strip().lower()
    if requested_depth == 10 or kind in {"ten_level", "level10", "10"}:
        return DEPTH_TEN
    if requested_depth == 5 or kind in {"five_level", "level5", "5"}:
        return DEPTH_FIVE

    # 兼容旧 MCP 返回：没有 requested_depth 时只能按档数保守判断。
    if bid_count >= 10 and ask_count >= 10:
        return DEPTH_TEN
    if bid_count > 0 and ask_count > 0:
        return DEPTH_FIVE
    return DEPTH_NONE


def parse_depth_payload(
    symbol: str,
    payload: dict[str, Any],
    *,
    received_at: float | None = None,
    requested_depth: int | None = None,
) -> DepthSnapshot:
    """把 get_tdx_depth 返回收敛成 FULL_DEPTH / TEN_LEVEL / FIVE_LEVEL。"""
    normalized = classify(str(payload.get("symbol") or symbol))
    code = normalized.code if normalized else str(symbol or "").strip()[-6:]
    request = _positive_int(payload.get("requested_depth"))
    if not request and requested_depth is not None:
        request = _positive_int(requested_depth)

    levels: list[DepthLevel] = []
    for row in _raw_levels(payload):
        side = str(row.get("side") or "").lower()
        price = _number(row.get("price"))
        volume = _number(row.get("volume"))
        if side not in {"bid", "ask"} or price is None or volume is None:
            continue
        if price <= 0 or volume <= 0:
            continue
        levels.append(DepthLevel(side=side, price=price, volume=volume))

    bid_count = sum(level.side == "bid" for level in levels)
    ask_count = sum(level.side == "ask" for level in levels)
    mode = _depth_mode(
        payload,
        requested_depth=request,
        bid_count=bid_count,
        ask_count=ask_count,
        level_count=len(levels),
    )
    return DepthSnapshot(
        symbol=code,
        levels=tuple(levels),
        fetched_at=str(payload.get("fetched_at") or payload.get("source_at") or ""),
        source_at=str(payload.get("source_at") or ""),
        received_at=time.time() if received_at is None else float(received_at),
        full_depth=mode == DEPTH_FULL,
        available=mode != DEPTH_NONE,
        bid_count=bid_count,
        ask_count=ask_count,
        reason=str(payload.get("reason") or payload.get("reason_code") or ""),
        depth_mode=mode,
        requested_depth=request,
    )


async def _fetch_volatility_bs(session: ClientSession, symbol: str, *, store=None) -> dict[str, Any]:
    """主动读取该股票当天完整 B/S markers，并写入共享缓存。"""
    result = await _bounded(
        session.call_tool(
            "get_volatility_bs",
            arguments={"symbol": symbol, "trade_date": "", "limit": 1000,
                       "include_candidates": False},
        ), timeout_seconds=BS_REQUEST_TIMEOUT_SECONDS,
    )
    payload = _tool_payload(result)
    (store or record_volatility_bs)(payload)
    return payload


async def _fetch_requested_depth(
    session: ClientSession,
    symbol: str,
    requested_depth: int,
    *,
    force: bool = True,
) -> DepthSnapshot:
    result = await _bounded(
        session.call_tool(
            "get_tdx_depth",
            arguments={
                "symbol": symbol,
                "force": force,
                "requested_depth": requested_depth,
            },
        )
    )
    snapshot = parse_depth_payload(
        symbol, _tool_payload(result), requested_depth=requested_depth,
    )
    if snapshot.available and depth_is_stale(snapshot, snapshot.received_at):
        return replace(snapshot, available=False, full_depth=False, depth_mode=DEPTH_NONE,
                       reason=f"source_stale: {depth_time_label(snapshot)}")
    return snapshot


async def _fetch_depth_with_fallback(
    session: ClientSession,
    symbol: str,
) -> DepthSnapshot:
    """严格按 千档 → 十档 → 五档 获取，任何降级都保持可显示。"""
    reasons = []
    last = DepthSnapshot(symbol=symbol, reason="depth_unavailable", received_at=time.time())
    for requested in (1000, 10, 5):
        try:
            last = await _fetch_requested_depth(session, symbol, requested)
            if last.full_depth or (requested != 1000 and last.available):
                return replace(last, reason="; ".join(reasons + ([last.reason] if last.reason else [])))
            reasons.append(f"{requested}:{last.reason or 'depth_unavailable'}")
        except Exception as exc:
            reasons.append(f"{requested}:{_describe_error(exc)}")
            last = DepthSnapshot(symbol=symbol, received_at=time.time())
    return replace(last, available=False, full_depth=False, depth_mode=DEPTH_NONE,
                   reason="; ".join(reasons))


def _merge_depth_state(
    snapshot: DepthSnapshot,
    cached_full_depth: DepthSnapshot | None,
    consecutive_failures: int,
) -> tuple[DepthSnapshot, DepthSnapshot | None, int]:
    """Prefer fresh fallback data; retain a full book only if every source failed."""
    if snapshot.full_depth:
        fresh = replace(
            snapshot,
            full_depth_failures=0,
            using_cached_full_depth=False,
            latest_depth_mode=DEPTH_FULL,
        )
        return fresh, fresh, 0

    failures = max(0, int(consecutive_failures)) + 1
    if (not snapshot.available and cached_full_depth is not None and cached_full_depth.full_depth
            and not depth_is_stale(cached_full_depth, snapshot.received_at or time.time(), active_only=False)):
        display = replace(
            cached_full_depth,
            full_depth_failures=failures,
            using_cached_full_depth=True,
            latest_depth_mode=snapshot.depth_mode,
            reason=snapshot.reason,
        )
        return display, cached_full_depth, failures

    display = replace(
        snapshot,
        full_depth_failures=failures,
        using_cached_full_depth=False,
        latest_depth_mode=snapshot.depth_mode,
    )
    return display, None, failures


def _poll_seconds(all_full_depth: bool) -> float:
    return DEPTH_POLL_SECONDS if all_full_depth else DEPTH_RETRY_SECONDS


def _serial_depth_delay(previous_finished_at: float, now: float | None = None) -> float:
    """两只股票深度请求之间的最小空档；第一只直接执行。"""
    if previous_finished_at <= 0:
        return 0.0
    current = time.monotonic() if now is None else float(now)
    return max(0.0, DEPTH_INTER_SYMBOL_GAP_SECONDS - (current - previous_finished_at))


def _status_text(all_full_depth: bool) -> str:
    return (
        "已连接 · 千档串行 5s"
        if all_full_depth
        else "已连接 · 深度降级 · 千档串行 5s 重试"
    )


class McpDepthPoller(QThread):
    """Poll depth during market hours; synchronize pushed B/S independently."""

    depth_ready = Signal(object)
    bs_ready = Signal(str)
    status_changed = Signal(str)

    def __init__(self, config: Config, parent=None, *, sync_bs: bool = True) -> None:
        super().__init__(parent)
        self._sync_bs = sync_bs
        self._config = config
        self._wake = threading.Event()
        self._changed = threading.Event()
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self._connection = McpConnection()
        # Explicit requests also work outside market hours.
        self._explicit = True
        self._bs_explicit = False
        self._bs_sync_ok = True
        self._last_status = ""
        self._closing_date = None
        self._last_bs_fetch_at = 0.0
        self._bs_retry_at = 0.0
        self._bs_retry_pending = False
        self._bs_errors: dict[str, str] = {}
        self._depth_modes: dict[str, str] = {}
        self._next_depth_due: dict[str, float] = {}
        self._last_full_depth: dict[str, DepthSnapshot] = {}
        self._full_depth_failures: dict[str, int] = {}

    @staticmethod
    def _enabled(config: Config) -> bool:
        if realtime_url(config):
            return False
        return bool(config.symbols and _api_key(config))

    @staticmethod
    def _depth_enabled(config: Config) -> bool:
        return bool(
            config.display_theme in {"theme2", "theme3", "theme4"} or config.show_sparkline
        )

    def apply_config(self, config: Config) -> None:
        with self._lock:
            changed = (
                config.mcp_url,
                config.mcp_realtime_url,
                _api_key(config),
                tuple(config.symbols),
                config.show_sparkline,
                config.intraday_chart,
                config.display_theme,
                config.debug_mode,
            ) != (
                self._config.mcp_url,
                self._config.mcp_realtime_url,
                _api_key(self._config),
                tuple(self._config.symbols),
                self._config.show_sparkline,
                self._config.intraday_chart,
                self._config.display_theme,
                self._config.debug_mode,
            )
            self._config = config
            if changed:
                self._depth_modes.clear()
                self._next_depth_due.clear()
                self._last_full_depth.clear()
                self._full_depth_failures.clear()
                self._bs_retry_pending = False
                self._bs_retry_at = 0.0
                self._bs_errors.clear()
                self._explicit = True
                self._changed.set()
                self._wake.set()
        if changed:
            self._connection.cancel()

    def refresh_now(self) -> None:
        """Refresh both data channels, including outside market hours."""
        with self._lock:
            self._explicit = True
            self._wake.set()

    def refresh_bs_now(self) -> None:
        """Coalesce notification bursts without forcing another depth request."""
        with self._lock:
            self._bs_explicit = True
            self._wake.set()

    def stop(self) -> None:
        self._stopping.set()
        self._changed.set()
        self._wake.set()
        self._connection.cancel()

    def _emit_status(self, status: str) -> None:
        if status != self._last_status:
            self._last_status = status
            self.status_changed.emit(status)

    @staticmethod
    def _should_poll(config: Config, explicit: bool, now=None) -> bool:
        return bool(explicit) or active_updates_allowed(config.debug_mode, now)

    @staticmethod
    def _should_fetch_bs(
        config: Config, explicit: bool, elapsed: float, now=None,
    ) -> bool:
        """B/S 同步不依赖千档开关：盘中每 60s，显式操作随时刷新。"""
        allowed = bool(explicit or config.debug_mode or is_a_share_active_time(now))
        return bool(allowed and (explicit or elapsed >= BS_POLL_SECONDS))

    def _closing_query_due(self, config, explicit, now):
        """One Theme 4 snapshot after the close, also on startup or manual refresh."""
        if (config.display_theme != "theme4" or not self._depth_enabled(config)
                or not config.symbols or not _api_key(config) or not config.mcp_url
                or realtime_url(config) == config.mcp_url.strip()
                or now.time() <= AFTERNOON_END or (now.weekday() >= 5 and not explicit)):
            return False
        if not explicit and self._closing_date == now.date():
            return False
        self._closing_date = now.date()
        return True

    def run(self) -> None:  # noqa: D102
        while not self._stopping.is_set():
            with self._lock:
                self._wake.clear()
                self._changed.clear()
                config = self._config
                explicit = self._explicit
                self._explicit = False
                bs_explicit, self._bs_explicit = self._bs_explicit, False

            closing = self._closing_query_due(config, explicit, datetime.now(SHANGHAI_TZ))
            if not closing and not self._enabled(config):
                # In realtime mode wait locally for the close, without polling the query server.
                watch_close = config.display_theme == "theme4" and self._depth_enabled(config)
                self._emit_status("已关闭")
                self._wake.wait(OFF_HOURS_WAKE_SECONDS if watch_close else 3600)
                continue

            fetch_depth = self._depth_enabled(config) and self._should_poll(config, explicit or closing)
            started = time.monotonic()
            retry_due = self._bs_retry_pending and started >= self._bs_retry_at
            bs_allowed = bool(explicit or bs_explicit or self._bs_retry_pending
                              or active_updates_allowed(config.debug_mode))
            fetch_bs = self._sync_bs and not realtime_url(config) and self._should_fetch_bs(
                config, explicit or bs_explicit or retry_due, started - self._last_bs_fetch_at
            )
            if not fetch_depth and not fetch_bs:
                self._emit_status(
                    "已连接 · 等待下一次 B/S 同步" if bs_allowed and self._sync_bs
                    else "已休眠 · 等待交易时段或手动刷新"
                )
                wait = OFF_HOURS_WAKE_SECONDS if not bs_allowed else max(
                    0.5, BS_POLL_SECONDS - (started - self._last_bs_fetch_at)
                )
                if self._bs_retry_pending:
                    wait = min(wait, max(0.5, self._bs_retry_at - started))
                self._wake.wait(wait)
                continue

            all_full_depth = False
            try:
                self._bs_sync_ok = True
                all_full_depth = asyncio.run(self._connection.run(
                    lambda: self._fetch_cycle(
                        config, fetch_bs=fetch_bs, fetch_depth=fetch_depth,
                        force_depth=explicit or closing,
                    ), self._stopping, self._changed,
                ))
                if fetch_bs:
                    finished = time.monotonic()
                    self._last_bs_fetch_at = finished
                    self._bs_retry_pending = not self._bs_sync_ok
                    self._bs_retry_at = finished + BS_RETRY_SECONDS if not self._bs_sync_ok else 0.0
                if not self._stopping.is_set():
                    self._emit_status(
                        f"B/S 同步失败 · {BS_RETRY_SECONDS:g} 秒后重试" if not self._bs_sync_ok
                        else "收盘盘口查询完成" if closing
                        else _status_text(all_full_depth) if fetch_depth
                        else "已连接 · B/S 同步"
                    )
            except BaseException as exc:  # noqa: BLE001
                if self._stopping.is_set():
                    break
                if isinstance(exc, asyncio.CancelledError) and self._changed.is_set():
                    continue
                if closing:
                    self._emit_status(f"收盘盘口查询失败：{_describe_error(exc)}")
                    continue
                self._emit_status(f"MCP 读取失败：{_describe_error(exc)} · 5 秒后重试")
                # Finish the interrupted explicit request even outside trading hours.
                with self._lock:
                    self._explicit = self._explicit or fetch_depth
                    self._bs_explicit = self._bs_explicit or fetch_bs
                self._wake.wait(DEPTH_RETRY_SECONDS)
                continue

            remaining = (
                self._next_wake_seconds(config) if active_updates_allowed(config.debug_mode)
                else OFF_HOURS_WAKE_SECONDS if not is_a_share_active_time()
                else max(0.5, BS_POLL_SECONDS - (time.monotonic() - self._last_bs_fetch_at))
            )
            if not self._bs_sync_ok:
                remaining = min(remaining, BS_RETRY_SECONDS)
            if not self._stopping.is_set():
                self._wake.wait(remaining)

    def _next_wake_seconds(self, config: Config, now: float | None = None) -> float:
        """Wake at the earliest due symbol without adding a second batch delay."""
        current = time.monotonic() if now is None else float(now)
        codes = [
            item.code
            for raw in config.symbols
            if (item := classify(raw)) is not None
        ]
        if not codes:
            return DEPTH_RETRY_SECONDS

        due_values = [self._next_depth_due.get(code) for code in codes]
        if any(value is None for value in due_values):
            depth_wait = DEPTH_RETRY_SECONDS
        else:
            depth_wait = max(0.0, min(float(value) for value in due_values) - current)
        if not self._depth_enabled(config):
            depth_wait = BS_POLL_SECONDS

        if not self._sync_bs:
            bs_wait = float("inf")
        elif self._last_bs_fetch_at <= 0:
            bs_wait = DEPTH_RETRY_SECONDS
        else:
            bs_wait = max(0.0, self._last_bs_fetch_at + BS_POLL_SECONDS - current)

        # Avoid a busy loop while still honoring the earliest due request.
        return min(DEPTH_POLL_SECONDS, max(0.1, min(depth_wait, bs_wait)))

    async def _fetch_cycle(
        self, config: Config, *, fetch_bs: bool,
        fetch_depth: bool = True, force_depth: bool = False,
    ) -> bool:
        key = _api_key(config)
        if not key:
            return False
        headers = {"Authorization": f"Bearer {key}"}
        last_depth_finished_at = 0.0
        valid_codes = [
            item.code
            for raw in config.symbols
            if (item := classify(raw)) is not None
        ]
        async with httpx2.AsyncClient(headers=headers, timeout=SSE_TIMEOUT, trust_env=False) as client:
            async with streamable_http_client(
                config.mcp_url,
                http_client=client,
                terminate_on_close=False,
            ) as (read_stream, write_stream):
                async with ClientSession(
                    read_stream, write_stream,
                    read_timeout_seconds=(BS_REQUEST_TIMEOUT_SECONDS if self._sync_bs
                                          else REQUEST_TIMEOUT_SECONDS),
                ) as session:
                    await negotiate_protocol(session)
                    for raw_symbol in config.symbols:
                        if self._stopping.is_set() or self._changed.is_set():
                            return False
                        symbol = classify(raw_symbol)
                        if symbol is None:
                            continue

                        due = self._next_depth_due.get(symbol.code, 0.0)
                        depth_due = fetch_depth and (force_depth or time.monotonic() >= due)
                        if not depth_due and not fetch_bs:
                            continue

                        if fetch_bs:
                            try:
                                payload = await _fetch_volatility_bs(session, symbol.code, store=self._store_legacy_bs)
                                if realtime_url(self._config):
                                    return False
                                if isinstance(payload, dict) and payload.get('available') is False:
                                    raise RuntimeError(payload.get('message') or 'B/S结果尚未就绪')
                                self._bs_errors.pop(symbol.code, None)
                                # 独立通知 UI：不能等待下一次行情快照才出现标记。
                                self.bs_ready.emit(symbol.code)
                            except Exception as exc:
                                self._bs_sync_ok = False
                                detail = (f"TimeoutError: get_volatility_bs 超过 "
                                          f"{BS_REQUEST_TIMEOUT_SECONDS:g} 秒"
                                          if isinstance(exc, TimeoutError) else _describe_error(exc))
                                # Keep one diagnostic per unchanged failure; success clears it.
                                if self._bs_errors.get(symbol.code) != detail:
                                    self._bs_errors[symbol.code] = detail
                                    self.status_changed.emit(
                                        f"B/S {symbol.code} 读取失败：{detail} · "
                                        f"{BS_RETRY_SECONDS:g} 秒后重试"
                                    )

                        if depth_due:
                            # 绝不并发，也不背靠背挤服务器：上一只完整结束后留空档。
                            delay = _serial_depth_delay(last_depth_finished_at)
                            if delay > 0:
                                await asyncio.sleep(delay)
                            snapshot = await _fetch_depth_with_fallback(session, symbol.code)
                            last_depth_finished_at = time.monotonic()
                            self._publish_depth(symbol.code, snapshot, last_depth_finished_at,
                                                closing_query=bool(realtime_url(config)))

        # 未抓过的股票也视为未恢复；它们会在下一轮立刻到期。
        return bool(valid_codes) and all(
            self._depth_modes.get(code) == DEPTH_FULL for code in valid_codes
        )

    def _store_legacy_bs(self, payload):
        with self._lock:
            if not realtime_url(self._config):
                record_volatility_bs(payload)

    def _publish_depth(self, code, snapshot, finished_at, *, closing_query=False):
        with self._lock:
            if self._changed.is_set() or self._stopping.is_set():
                return
            if realtime_url(self._config):
                # Never replace a live subscription with a late legacy response.
                if (closing_query and self._config.display_theme == "theme4" and snapshot.full_depth
                        and datetime.now(SHANGHAI_TZ).time() > AFTERNOON_END):
                    self.depth_ready.emit(snapshot)
                return
            self._depth_modes[code] = snapshot.depth_mode
            display, cached_full, failures = _merge_depth_state(
                snapshot, self._last_full_depth.get(code), self._full_depth_failures.get(code, 0))
            if cached_full is not None:
                self._last_full_depth[code] = cached_full
            else:
                self._last_full_depth.pop(code, None)
            self._full_depth_failures[code] = failures
            self._next_depth_due[code] = finished_at + _poll_seconds(snapshot.full_depth)
            self.depth_ready.emit(display)


class McpBsPoller(McpDepthPoller):
    """Keep slow B/S queries and their retries off the depth connection/thread."""

    @staticmethod
    def _depth_enabled(config: Config) -> bool:
        return False
