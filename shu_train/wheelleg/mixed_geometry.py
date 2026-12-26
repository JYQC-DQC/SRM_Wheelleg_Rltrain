"""Shared Isaac Lab and MuJoCo tile geometry. All distances in metres."""

import numpy as np

FLAT_REPLAY_Z = -32.0


def row_fraction(profile: str, row: int, rows: int, rng: np.random.Generator) -> float:
    """Endpoint rows still consume a draw so later columns reproduce the same sequence."""
    fraction = (row + rng.uniform()) / rows
    if profile == "slope" or profile.endswith(("_up", "_down")):
        if row == rows - 1:
            return 1.0
        if row == 0:
            return 0.0
    return fraction


def slope_vertices(
    difficulty: float, size: tuple, angle_range: tuple, platform_width_m: float, inverted: bool
) -> tuple:
    sx, sy = size
    cx, cy = sx / 2, sy / 2
    if not 0 < platform_width_m < min(sx, sy):
        raise ValueError("slope: platform_width_m must be positive and leave room for four faces")
    half_platform_m = platform_width_m / 2
    run_m = min(cx, cy) - half_platform_m
    angle = angle_range[0] + difficulty * (angle_range[1] - angle_range[0])
    # Use the shorter run so even on a rectangular tile no face exceeds the selected angle.
    center_z = (-1 if inverted else 1) * run_m * np.tan(angle)
    vertices = [(0, 0, 0), (sx, 0, 0), (sx, sy, 0), (0, sy, 0)]
    vertices.extend(
        (cx + dx * half_platform_m, cy + dy * half_platform_m, center_z)
        for dx, dy in ((-1, -1), (1, -1), (1, 1), (-1, 1))
    )
    return vertices, center_z


def grid_bars(difficulty: float, size: tuple, p: dict, rng) -> tuple:
    """Get bar extents (xmin, xmax, ymin, ymax) from the southwest corner and the spawn height."""
    sx, sy = size
    bars = []
    # SCUT agent_world/terrains/height_field.py: mesh_grid_bars_terrain (frozen tiny_step_rot).
    # Count and width use separate random draws, not the row difficulty used for height.
    horizontal_draw, vertical_draw, width_draw = map(float, rng.uniform(0.0, 1.0, size=3))
    count_min, count_max = p["grid_bar_count_range"]
    width_min, width_max = p["grid_width_range_m"]
    width = width_min + width_draw * (width_max - width_min)
    height_min, height_max = p["grid_height_range_m"]
    height = height_min + difficulty * (height_max - height_min)

    def bar_spans(axis_size, draw):
        count = int(np.rint(count_min + draw * (count_max - count_min)))
        # Prefer the larger valid even count: in [2, 4], 3 becomes 4, not 2.
        if count % 2:
            count += 1 if count < count_max else -1
        gap = (axis_size - count * width) / (count + 1)
        centers = gap + width / 2 + np.arange(count, dtype=np.float32) * (width + gap)
        return [(float(center) - width / 2, float(center) + width / 2) for center in centers]

    horizontal = bar_spans(sy, horizontal_draw)
    vertical = bar_spans(sx, vertical_draw)
    margin = (1.0 - p["grid_bar_length_ratio"]) / 2
    x0, x1 = sx * margin, sx - sx * margin
    y0, y1 = sy * margin, sy - sy * margin
    # Only the full-length vertical bar owns each intersection; split horizontal boxes around it.
    cuts = [(max(x0, left), min(x1, right)) for left, right in vertical if right > x0 and left < x1]
    starts = [x0, *(right for _, right in cuts)]
    ends = [*(left for left, _ in cuts), x1]
    for low, high in horizontal:
        for left, right in zip(starts, ends, strict=True):
            if right - left > 1.0e-6:
                bars.append((left, right, low, high))
    for left, right in vertical:
        bars.append((left, right, y0, y1))
    return bars, height
