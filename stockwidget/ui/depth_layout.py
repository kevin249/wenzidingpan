"""Place every received book level on an independent, ordered depth axis."""

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

from ..mcp_depth import DepthLevel


DEPTH_SCALE_TOOLTIP = "普通挂单严格按数量线性比例绘制；有圆点标记的超大挂单仅尾段压缩，原始数量不变。"


@dataclass(frozen=True)
class DepthVolumeScale:
    """Single or two-segment linear scale; proportional within the ordinary segment."""

    maximum: float
    knee: float = 0.0
    knee_fraction: float = 1.0

    def fraction(self, volume: float) -> float:
        if self.maximum <= 0 or not math.isfinite(volume) or volume <= 0:
            return 0.0
        if self.knee >= self.maximum or volume <= self.knee:
            return min(1.0, self.knee_fraction * volume / (self.knee or self.maximum))
        tail_fraction = (volume - self.knee) / (self.maximum - self.knee)
        return min(1.0, self.knee_fraction + (1.0 - self.knee_fraction) * tail_fraction)

    def is_compressed(self, volume: float) -> bool:
        return self.knee < self.maximum and volume > self.knee


def depth_volume_scale(levels) -> DepthVolumeScale:
    """Use the P99 knee excluding at most the largest 1% of orders
    (one extreme in a book with fewer than 100 levels).

    Below 3x the knee the entire book stays linear. From 3x to 10x,
    smoothly move the knee to 75% of the width. All quantities below it
    keep exact linear ratios; only the extreme upper tail has a new slope.
    Both sides share the same knee and maximum, and no bar is clipped.
    """
    volumes = sorted(level.volume for level in levels
                     if math.isfinite(level.volume) and level.volume > 0)
    if not volumes:
        return DepthVolumeScale(0.0)
    maximum = volumes[-1]
    tail_count = max(1, len(volumes) // 100)
    knee = volumes[max(0, len(volumes) - 1 - tail_count)]
    ratio = maximum / knee
    if ratio <= 3.0:
        return DepthVolumeScale(maximum, maximum)
    weight = min(1.0, (ratio - 3.0) / 7.0)
    pivot = (1.0 - weight) * (knee / maximum) + weight * .75
    return DepthVolumeScale(maximum, knee, pivot)


def depth_rows(levels, top: float, bottom: float, *, center_gap: float = 0.0):
    """Return one floating-point row per valid level, without pixel binning."""
    if bottom <= top:
        return []
    valid = [level for level in levels
             if level.side in {"bid", "ask"} and level.price > 0 and level.volume > 0]
    asks = sorted((level for level in valid if level.side == "ask"), key=lambda level: level.price)
    bids = sorted((level for level in valid if level.side == "bid"), key=lambda level: level.price,
                  reverse=True)
    center = (top + bottom) / 2
    gap = min(max(0.0, center_gap), (bottom - top) / 2)
    rows: list[tuple[float, DepthLevel]] = []
    for side, upper in ((asks, True), (bids, False)):
        near = center - gap if upper else center + gap
        far = top if upper else bottom
        for index, level in enumerate(side):
            y = (near + far) / 2 if len(side) == 1 else near + (far - near) * index / (len(side) - 1)
            rows.append((y, level))
    return rows


def depth_line_opacities(rows, line_width: float, pixel_ratio: float):
    """Keep prominent strokes distinct without merging or moving price levels."""
    gap = line_width + 1.5 / pixel_ratio
    opacity = [1.0] * len(rows)
    # Treat the two sides independently so the best bid cannot mute the best ask.
    for side in ("bid", "ask"):
        indices = sorted((i for i, (_, level) in enumerate(rows) if level.side == side),
                         key=lambda i: rows[i][0])
        positions = [rows[i][0] for i in indices]
        for i in sorted(indices, key=lambda i: rows[i][1].volume, reverse=True):
            if opacity[i] < 1:
                continue
            y = rows[i][0]
            start = bisect_right(positions, y - gap)
            stop = bisect_left(positions, y + gap)
            # Limit accumulated ink even when dozens of prices share a pixel.
            faint = min(.25, .8 / max(1, stop - start - 1))
            for j in indices[start:stop]:
                if j != i:
                    opacity[j] = min(opacity[j], faint)
    return opacity
