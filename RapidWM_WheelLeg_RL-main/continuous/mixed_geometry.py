"""P1 rough and grid tiles for the isolated 1129 training arena. Coordinates are in metres."""

import json
from dataclasses import dataclass
from importlib import import_module
from operator import index
from pathlib import Path

import numpy as np
from scipy.interpolate import RectBivariateSpline

geo = import_module("RapidWM_WheelLeg_RL-main.rapidwm_wheelleg.terrain")
SPEC = json.loads(Path(__file__).with_name("mixed_spec.json").read_text(encoding="utf-8"))
SIZE = tuple(SPEC["tile_size_m"])
ROWS = SPEC["rows"]
COLLISION = 'contype="2" conaffinity="1" friction="1 0.01 0.001"'


@dataclass(frozen=True)
class Atlas:
    rows: tuple[int, ...]
    rough: np.ndarray  # [tile, x, y], absolute node height on the 0.10 m lattice
    rough_xy: np.ndarray
    rough_z: np.ndarray  # P1 spawn clearance over the central two metres
    grid_xy: np.ndarray
    grid_boxes: tuple[geo.StepPlateau, ...]
    asset_xml: str
    world_xml: str  # hfield geoms only
    grid_xml: str


def _rough(seed: int, rows: tuple[int, ...]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    # Mirror shu_train.tools.mj_training_stairs._rough_field. Draw all rows before
    # grid widths so selecting a subset of P1's rows does not change their shapes.
    cfg = SPEC["rough"]
    dx, dz = cfg["horizontal_scale"], cfg["vertical_scale"]
    edge = int(cfg["border_width"] / dx) + 1
    inner = tuple(int(side / dx) + 1 - 2 * edge for side in SIZE)
    lengths = tuple(n * dx for n in inner)
    coarse = tuple(int(side / cfg["downsampled_scale"]) for side in lengths)
    lo, hi = (int(v / dz) for v in cfg["noise_range"])
    step = int(cfg["noise_step"] / dz)
    levels = np.arange(lo, hi + step, step)
    rng = np.random.RandomState(seed)
    samples = rng.choice(levels, size=(ROWS, *coarse))
    grid_draws = rng.uniform(size=(ROWS, 3))
    x, y = (np.linspace(0, s * dx, n) for s, n in zip(lengths, coarse, strict=True))
    u, v = np.linspace(0, x[-1], inner[0]), np.linspace(0, y[-1], inner[1])

    # P1 rejects the rare spline cliff a MuJoCo heightfield cannot represent.
    # Resample just that row independently, preserving all other P1 draws.
    def tile(row):
        redraw = np.random.default_rng([seed, row])
        sample = samples[row]
        for _ in range(8):
            z = np.pad(np.rint(RectBivariateSpline(x, y, sample)(u, v)), edge) * dz
            diffs = np.diff(z, axis=0), np.diff(z, axis=1), z[1:, 1:] - z[:-1, :-1]
            if max(np.abs(d).max() for d in diffs) <= cfg["slope_threshold"] * dx + 1e-9:
                return z
            sample = redraw.choice(levels, size=coarse)
        raise ValueError(f"P1 rough tile requires displaced cliff vertices for seed={seed}, row={row}")

    h = np.stack([tile(i) for i in rows])
    # Preserve negative spline overshoot above RapidWM's infinite z=0 floor.
    # One shared offset keeps adjacent level aprons flush.
    h += max(0.020, dz - h.min())
    center = tuple(slice(int((s / 2 - 1) / dx), int((s / 2 + 1) / dx)) for s in SIZE)
    return h, h[:, center[0], center[1]].max(axis=(1, 2)), grid_draws


def _grid(x: float, y: float, row: int, difficulty: float, draws: np.ndarray) -> list[geo.StepPlateau]:
    # Same independent count/width draws and split intersections as
    # shu_train.wheelleg.mixed_geometry.grid_bars. Only height follows row difficulty.
    cfg = SPEC["grid"]
    sx, sy = SIZE
    a, b = cfg["grid_width_range_m"]
    width = a + float(draws[2]) * (b - a)
    low, high = cfg["grid_height_range_m"]
    height = low + difficulty * (high - low)
    margin = (1 - cfg["grid_bar_length_ratio"]) / 2

    def spans(side, draw):
        minimum, maximum = cfg["grid_bar_count_range"]
        n = int(np.rint(minimum + float(draw) * (maximum - minimum)))
        if n % 2:
            n += 1 if n < maximum else -1
        gap = (side - n * width) / (n + 1)
        centers = gap + width / 2 + np.arange(n, dtype=np.float32) * (width + gap)
        return [(float(c) - width / 2, float(c) + width / 2) for c in centers]

    horizontal, vertical = spans(sy, draws[0]), spans(sx, draws[1])
    starts = [sx * margin, *(right for _, right in vertical)]
    ends = [*(left for left, _ in vertical), sx * (1 - margin)]
    bars = [(a, b, c, d) for c, d in horizontal for a, b in zip(starts, ends, strict=True)]
    bars.extend((a, b, sy * margin, sy * (1 - margin)) for a, b in vertical)
    return [
        geo.StepPlateau(
            f"p1_grid_{row}_{i}",
            x + (a + b - sx) / 2,
            y + (c + d - sy) / 2,
            (b - a) / 2,
            (d - c) / 2,
            height,
            "0.78 0.52 0.22 1",
        )
        for i, (a, b, c, d) in enumerate(bars)
    ]


def build(seed: int, rows: tuple[int, ...] = (0, 8, 16)) -> Atlas:
    """Sample P1 rows on two strips south of the original arena and the stair lanes."""
    rows = tuple(map(index, rows))
    if not rows or len(set(rows)) != len(rows) or not all(i in range(ROWS) for i in rows):
        raise ValueError("Choose unique P1 rows from 0 through 16")
    rough, rough_z, draws = _rough(seed, rows)
    # P1 draws row fractions in flat, rough, grid column order on a separate RNG.
    difficulty = (np.arange(ROWS) + np.random.default_rng(seed).uniform(size=(3, ROWS))[2]) / ROWS
    sx, sy = SIZE
    xs = 32.0 + np.arange(len(rows)) * sx
    rough_xy = np.column_stack((xs, np.full_like(xs, -66.0)))
    grid_xy = rough_xy - (0.0, sy)
    assets, geoms, boxes = [], [], []
    depth = SPEC["grid"]["ground_thickness_m"]
    for i, row in enumerate(rows):
        x, y = rough_xy[i]
        heights = rough[i]
        z, span = heights.min(), np.ptp(heights)
        # MJCF reads elevation from +Y to -Y, normalizes it and stores +X contiguous.
        levels = np.rint((heights.T[::-1] - z) / SPEC["rough"]["vertical_scale"]).astype(np.int16)
        elevation = " ".join(map(str, levels.ravel()))
        name = f"p1_rough_{row}"
        assets.append(
            f'<hfield name="{name}" nrow="{levels.shape[0]}" ncol="{levels.shape[1]}" '
            f'size="{sx / 2} {sy / 2} {span:.12g} {depth}" elevation="{elevation}"/>'
        )
        geoms.append(
            f'<geom name="{name}" type="hfield" hfield="{name}" pos="{x} {y} {z:.12g}" '
            f'rgba="0.62 0.57 0.48 1" {COLLISION}/>'
        )
        boxes.extend(_grid(*grid_xy[i], row, difficulty[row], draws[row]))
    bars = [
        f'<geom name="{b.name}" type="box" pos="{b.x_center:.12g} {b.y_center:.12g} {b.height / 2:.12g}" '
        f'size="{b.half_x:.12g} {b.half_y:.12g} {b.height / 2:.12g}" rgba="{b.rgba}" {COLLISION}/>'
        for b in boxes
    ]
    return Atlas(
        rows, rough, rough_xy, rough_z, grid_xy, tuple(boxes), "\n".join(assets), "\n".join(geoms), "\n".join(bars)
    )
