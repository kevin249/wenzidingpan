"""Place every received book level on an independent, ordered depth axis."""

import math
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from heapq import nlargest

from ..mcp_depth import DepthLevel


DEPTH_SCALE_TOOLTIP = "买卖双方共用同一比例，横线长度与该价位挂单量成正比。"


@dataclass(frozen=True)
class DepthVolumeScale:
    """One linear scale shared by both sides of the visible book."""

    maximum: float

    def fraction(self, volume: float) -> float:
        if self.maximum <= 0 or not math.isfinite(volume) or volume <= 0:
            return 0.0
        return volume / self.maximum


def depth_volume_scale(levels) -> DepthVolumeScale:
    maximum = max((level.volume for level in levels
                   if math.isfinite(level.volume) and level.volume > 0), default=0.0)
    return DepthVolumeScale(maximum)


def intraday_depth_scale(levels) -> DepthVolumeScale:
    """Keep a single outsized order from setting the width of a deep chart."""
    volumes = [level.volume for level in levels
               if math.isfinite(level.volume) and level.volume > 0]
    if len(volumes) < 20:
        return DepthVolumeScale(max(volumes, default=0.0))

    largest, second = nlargest(2, volumes)
    # Leave 20% of the span between the runner-up and an overflowing line.
    # All other levels share one linear unit, even if the outlier grows.
    if largest >= 3 * second:
        return DepthVolumeScale(second * 1.25)
    return DepthVolumeScale(largest)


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
