"""Place every received book level on an independent, ordered depth axis."""

import math
from dataclasses import dataclass

from ..mcp_depth import DepthLevel


DEPTH_SCALE_TOOLTIP = "挂单宽度：普通线性；极端大单时自适应对数压缩（非线性），原始挂单量不变。"


@dataclass(frozen=True)
class DepthVolumeScale:
    """Common monotonic width scale across both sides of the displayed book."""

    maximum: float
    reference: float = 1.0
    strength: float = 0.0

    def fraction(self, volume: float) -> float:
        if self.maximum <= 0 or not math.isfinite(volume) or volume <= 0:
            return 0.0
        linear = min(1.0, volume / self.maximum)
        if self.strength == 0:
            return linear
        compressed = math.log1p(volume / self.reference) / math.log1p(self.maximum / self.reference)
        return min(1.0, (1.0 - self.strength) * linear + self.strength * compressed)


def depth_volume_scale(levels) -> DepthVolumeScale:
    """Keep ordinary books linear; smoothly compress the tail of skewed books.

    Use the lower median of positive quantities (not their mean) so a single
    giant order cannot increase the reference, even in a two-level book.
    Blend from linear at max/median <= 10 to fully log at >= 40, preserving
    ordering and the maximum width with no hard clipping or quantization.
    """
    volumes = sorted(level.volume for level in levels
                     if math.isfinite(level.volume) and level.volume > 0)
    if not volumes:
        return DepthVolumeScale(0.0)
    maximum = volumes[-1]
    median = volumes[(len(volumes) - 1) // 2]
    ratio = maximum / median
    strength = min(1.0, max(0.0, math.log2(ratio / 10.0) / 2.0)) if ratio > 10 else 0.0
    return DepthVolumeScale(maximum, median / 4.0, strength)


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
