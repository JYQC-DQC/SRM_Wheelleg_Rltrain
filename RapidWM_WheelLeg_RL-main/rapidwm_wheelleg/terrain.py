"""按机器人尺度参数化缩放的多地形训练场（落差台阶、坡道、楼梯、飞坡、两级高地与横板；XML 与 GPU 共享单一数据源）。"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import torch

from .assets import DEFAULT_CACHE_DIR, compile_robot_xml
from .config import RobotConfig


@dataclass(frozen=True)
class StepPlateau:
    name: str
    x_center: float
    y_center: float
    half_x: float
    half_y: float
    height: float
    rgba: str

    @property
    def x_min(self) -> float:
        return self.x_center - self.half_x

    @property
    def x_max(self) -> float:
        return self.x_center + self.half_x

    @property
    def y_min(self) -> float:
        return self.y_center - self.half_y

    @property
    def y_max(self) -> float:
        return self.y_center + self.half_y


@dataclass(frozen=True)
class RampSlope:
    """倾斜坡道板，x 覆盖 [x_start, x_end]，顶面高度由 z_start 线性过渡至 z_end。"""

    name: str
    x_start: float
    x_end: float
    y_center: float
    half_y: float
    z_start: float
    z_end: float
    rgba: str
    thickness: float = 0.06

    @property
    def y_min(self) -> float:
        return self.y_center - self.half_y

    @property
    def y_max(self) -> float:
        return self.y_center + self.half_y


@dataclass(frozen=True)
class SpawnZone:
    """地形特征上的训练出生矩形区域（x_lo..x_hi, y_lo..y_hi, yaw_lo..yaw_hi）。"""

    name: str
    x_lo: float
    x_hi: float
    y_lo: float
    y_hi: float
    yaw_lo: float = -0.25
    yaw_hi: float = 0.25


_DEFAULT_Y_CENTERS = (4.5, 9.5, -4.5, -9.5)
_DEFAULT_COLORS = (
    "0.22 0.48 0.34 1",
    "0.24 0.42 0.62 1",
    "0.68 0.46 0.20 1",
    "0.65 0.24 0.24 1",
)

_STEP_PROBES_2: tuple[tuple[float, float], ...] = ((0.22, 0.0), (-0.22, 0.0))
_ALL_PROBES_9: tuple[tuple[float, float], ...] = (
    (-0.25, -0.22), (-0.25, 0.0), (-0.25, 0.22),
    (0.25, -0.22), (0.25, 0.0), (0.25, 0.22),
    (0.55, -0.22), (0.55, 0.0), (0.55, 0.22),
)


def make_plateaus(step_heights: tuple[float, ...]) -> tuple[StepPlateau, ...]:
    out = []
    for i, h in enumerate(step_heights):
        yc = _DEFAULT_Y_CENTERS[i] if i < len(_DEFAULT_Y_CENTERS) else (4.5 + 5.0 * i)
        rgba = _DEFAULT_COLORS[i % len(_DEFAULT_COLORS)]
        out.append(
            StepPlateau(
                name=f"step_{int(round(h * 100)):02d}cm",
                x_center=-0.70,
                y_center=yc,
                half_x=1.50,
                half_y=1.60,
                height=float(h),
                rgba=rgba,
            )
        )
    return tuple(out)


def _make_ramps_and_bridges(z_stand: float) -> tuple[list[StepPlateau], list[RampSlope], list[SpawnZone]]:
    """两条宽幅双向坡道通道（y=+14.5 处 10° 缓坡、y=-14.5 处 24° 陡坡），含全向坡面出生区。"""
    boxes: list[StepPlateau] = []
    ramps: list[RampSlope] = []
    zones: list[SpawnZone] = []
    specs = (
        ("gentle", 14.5, 10.0, round(1.5 * z_stand, 3), "0.30 0.56 0.60 1"),
        ("steep", -14.5, 24.0, round(2.0 * z_stand, 3), "0.58 0.36 0.58 1"),
    )
    half_y = 2.20
    for tag, yc, deg, h_top, rgba in specs:
        run = round(h_top / math.tan(math.radians(deg)), 3)
        x0 = 0.0
        x1 = x0 + run
        x2 = x1 + 1.40
        x3 = x2 + run
        ramps.append(RampSlope(f"ramp_{tag}_up", x0, x1, yc, half_y, 0.0, h_top, rgba))
        boxes.append(StepPlateau(f"ramp_{tag}_top", 0.5 * (x1 + x2), yc, 0.5 * (x2 - x1), half_y, h_top, rgba))
        ramps.append(RampSlope(f"ramp_{tag}_dn", x2, x3, yc, half_y, h_top, 0.0, rgba))
        zones.append(SpawnZone(f"ramp_{tag}_approach", x0 - 1.25, x0 + 0.35 * run, yc - 1.2, yc + 1.2, -1.05, 1.05))
        zones.append(SpawnZone(f"ramp_{tag}_omni_up", x0 + 0.20 * run, x1 - 0.15 * run, yc - 1.1, yc + 1.1, -math.pi, math.pi))
        zones.append(SpawnZone(f"ramp_{tag}_down", x1 + 0.25, x2 + 0.40 * run, yc - 1.2, yc + 1.2, -0.85, 0.85))
    return boxes, ramps, zones


def _make_staircases(wheel_radius: float = 0.06) -> tuple[list[StepPlateau], list[SpawnZone]]:
    """两条可滚动多级楼梯（上行 8 级 + 平台 + 下行 7 级，级高 2.5 cm 与 4.0 cm 均不超过轮半径）。"""
    boxes: list[StepPlateau] = []
    zones: list[SpawnZone] = []
    specs = (
        ("gentle", 19.5, round(min(0.025, 0.42 * wheel_radius), 4), 0.18, "0.42 0.52 0.36 1"),
        ("steep", -19.5, round(min(0.040, 0.67 * wheel_radius), 4), 0.16, "0.62 0.42 0.28 1"),
    )
    n_steps = 8
    for tag, yc, rise, tread, rgba in specs:
        x_cur = 0.0
        for k in range(n_steps):
            h_k = round((k + 1) * rise, 4)
            boxes.append(StepPlateau(f"stair_{tag}_u{k}", x_cur + 0.5 * tread, yc, 0.5 * tread, 1.40, h_k, rgba))
            x_cur += tread
        top_h = round(n_steps * rise, 4)
        land_len = 1.20
        boxes.append(StepPlateau(f"stair_{tag}_top", x_cur + 0.5 * land_len, yc, 0.5 * land_len, 1.40, top_h, rgba))
        x_cur += land_len
        for k in range(n_steps - 1, 0, -1):
            h_k = round(k * rise, 4)
            boxes.append(StepPlateau(f"stair_{tag}_d{k}", x_cur + 0.5 * tread, yc, 0.5 * tread, 1.40, h_k, rgba))
            x_cur += tread
        zones.append(SpawnZone(f"stair_{tag}_approach", -1.10, 0.80, yc - 0.8, yc + 0.8))
    return boxes, zones


def _make_speed_bumps(wheel_radius: float = 0.06) -> tuple[list[StepPlateau], list[SpawnZone]]:
    """位于 y=+24.5 的横向减速带通道（高度 2.5–5.5 cm，宽度 8–18 cm）。"""
    specs = (
        (0.60, 0.10, 0.42),
        (1.60, 0.14, 0.58),
        (2.70, 0.12, 0.75),
        (3.80, 0.16, 0.92),
        (5.00, 0.08, 0.50),
        (6.00, 0.18, 0.83),
        (7.20, 0.12, 0.67),
        (8.30, 0.16, 0.92),
    )
    yc = 24.5
    boxes = [
        StepPlateau(
            name=f"bump_{i}",
            x_center=xc,
            y_center=yc,
            half_x=0.5 * width,
            half_y=1.40,
            height=round(min(0.06, h_frac * wheel_radius), 4),
            rgba="0.76 0.62 0.22 1",
        )
        for i, (xc, width, h_frac) in enumerate(specs)
    ]
    return boxes, [SpawnZone("bumps_approach", -1.20, 4.50, yc - 0.8, yc + 0.8)]


def _make_rough_bumps(wheel_radius: float = 0.06) -> tuple[list[StepPlateau], list[SpawnZone]]:
    """位于 x ∈ [4.0, 10.4]、y ∈ [-1.6, +1.6] 的确定性低矮崎岖方砖带。"""
    boxes: list[StepPlateau] = []
    tile = 0.64
    nx, ny = 10, 5
    x0, y0 = 4.0, -0.5 * ny * tile
    for ix in range(nx):
        for iy in range(ny):
            h_frac = ((ix * 7 + iy * 13 + 3) % 5) / 4.0
            h_tile = round((0.25 + 0.65 * h_frac) * wheel_radius, 4)
            if h_tile < 0.012:
                continue
            xc = x0 + (ix + 0.5) * tile
            yc = y0 + (iy + 0.5) * tile
            boxes.append(StepPlateau(f"rough_{ix}_{iy}", xc, yc, 0.5 * tile, 0.5 * tile, h_tile, "0.46 0.46 0.50 1"))
    return boxes, [SpawnZone("rough_strip", 3.0, 6.5, -1.0, 1.0)]


def _make_climb_highlands() -> tuple[list[StepPlateau], list[RampSlope], list[SpawnZone]]:
    """多组可攀爬高地、六边形 20° 岛屿（y=+34.5）及带凸缘两级高地（y=-34.5）。"""
    h_hex = 0.15
    run_hex = round(h_hex / math.tan(math.radians(20.0)), 3)
    boxes = [
        # 标准两级高地（y=-24.5）：20 cm 中间台阶（1.0 m 踏面）-> 40 cm 高地
        StepPlateau("climb_2step_a_s1", 0.50, -24.5, 0.50, 1.60, 0.20, "0.26 0.54 0.72 1"),
        StepPlateau("climb_2step_a_s2", 2.40, -24.5, 1.40, 1.60, 0.40, "0.20 0.40 0.66 1"),
        # 紧凑两级高地（y=-29.5）：18 cm 中间台阶（0.68 m 踏面）-> 36 cm 高地
        StepPlateau("climb_2step_b_s1", 0.34, -29.5, 0.34, 1.60, 0.18, "0.32 0.60 0.50 1"),
        StepPlateau("climb_2step_b_s2", 2.08, -29.5, 1.40, 1.60, 0.36, "0.22 0.48 0.38 1"),
        # 带凸缘两级高地（y=-34.5）：0 -> 20 cm（80 cm 踏面）-> 35 cm 凸缘（20 cm）-> 30 cm 平台
        StepPlateau("lip_step_s1", 0.40, -34.5, 0.40, 1.60, 0.20, "0.40 0.48 0.68 1"),
        StepPlateau("lip_step_curb", 0.90, -34.5, 0.10, 1.60, 0.35, "0.72 0.52 0.24 1"),
        StepPlateau("lip_step_deck", 2.30, -34.5, 1.30, 1.60, 0.30, "0.32 0.40 0.58 1"),
        # 六边形 0.15 m 多坡岛顶（y=+34.5）
        StepPlateau("hex_island_top", 0.50, 34.5, 0.50, 0.95, h_hex, "0.46 0.58 0.66 1"),
        # 不可跨越的 70 cm 墙体（y=+29.5）
        StepPlateau("wall_70cm", 0.20, 29.5, 0.20, 1.60, 0.70, "0.66 0.24 0.24 1"),
    ]
    ramps = [
        RampSlope("hex_ramp_up", -run_hex, 0.0, 34.5, 0.95, 0.0, h_hex, "0.46 0.58 0.66 1"),
        RampSlope("hex_ramp_dn", 1.00, 1.00 + run_hex, 34.5, 0.95, h_hex, 0.0, "0.46 0.58 0.66 1"),
    ]
    zones = [
        SpawnZone("climb_2step_a_base", -1.40, -0.55, -25.3, -23.7, -0.45, 0.45),
        SpawnZone("climb_2step_a_mid", 0.15, 0.55, -25.3, -23.7, -0.35, 0.35),
        SpawnZone("climb_2step_b_base", -1.35, -0.55, -30.3, -28.7, -0.45, 0.45),
        SpawnZone("lip_step_base", -1.45, -0.55, -35.3, -33.7, -0.45, 0.45),
        SpawnZone("lip_step_mid", 0.12, 0.48, -35.3, -33.7, -0.35, 0.35),
        SpawnZone("hex_corner_approach", -1.65, -0.60, 33.1, 35.9, -0.75, 0.75),
        SpawnZone("hex_side_oblique", -0.30, 1.30, 32.8, 33.4, 0.45, 1.35),
        SpawnZone("wall_discrim", -1.40, -0.60, 28.7, 30.3, -0.30, 0.30),
    ]
    return boxes, ramps, zones


def _make_fly_ramps(z_stand: float = 0.30) -> tuple[list[StepPlateau], list[RampSlope], list[SpawnZone]]:
    """跨凹坑飞坡（小型机器人按站高平滑缩放，z_stand >= 0.27 m 时采用全尺寸）。"""
    sc = 1.0 if z_stand >= 0.27 else float(np.clip(z_stand / 0.27, 0.52, 1.0))
    deck_h = round(0.20 * sc, 3)
    ramp_rise = round(0.35 * sc, 3)
    ramp_l = round(1.15 * sc, 3)
    rail_h = round(deck_h + ramp_rise + 0.01, 3)
    boxes: list[StepPlateau] = []
    ramps: list[RampSlope] = []
    zones: list[SpawnZone] = []
    for tag, yc, pit_w_base, rgba in (
        ("a", 40.0, 0.60, "0.28 0.52 0.74 1"),
        ("b", -40.0, 0.75, "0.24 0.58 0.52 1"),
    ):
        pit_w = round(pit_w_base * sc * sc, 3)
        x_land0 = ramp_l + pit_w
        boxes.append(StepPlateau(f"fly_{tag}_approach", -1.50 * sc, yc, 1.50 * sc, 1.20, deck_h, rgba))
        boxes.append(StepPlateau(f"fly_{tag}_land", x_land0 + 2.00 * sc, yc, 2.00 * sc, 1.20, deck_h, rgba))
        boxes.append(StepPlateau(f"fly_{tag}_rail_L", 0.5 * ramp_l, yc + 0.49, 0.5 * ramp_l, 0.06, rail_h, "0.52 0.56 0.62 1"))
        boxes.append(StepPlateau(f"fly_{tag}_rail_R", 0.5 * ramp_l, yc - 0.49, 0.5 * ramp_l, 0.06, rail_h, "0.52 0.56 0.62 1"))
        ramps.append(RampSlope(f"fly_{tag}_ramp", 0.00, ramp_l, yc, 0.43, deck_h, deck_h + ramp_rise, "0.78 0.48 0.20 1"))
        zones.append(SpawnZone(f"fly_{tag}_runup", -2.70 * sc, -0.60 * sc, yc - 0.14, yc + 0.14, -0.10, 0.10))
        zones.append(SpawnZone(f"fly_{tag}_launch", -0.35 * sc, 0.55 * sc, yc - 0.12, yc + 0.12, -0.08, 0.08))
    return boxes, ramps, zones


def _make_two_step_and_beam_gap(z_stand: float = 0.30) -> tuple[list[StepPlateau], list[SpawnZone]]:
    """纯基本体程序化障碍通道（z_stand >= 0.27 m 时全尺寸，小型机器人按站高缩放）：
    - y=+45.5：等高两级台阶（20 cm + 20 cm，80 cm 踏面间距）
    - y=-45.5：横板通道（16 cm 护沿夹道中横跨 35 cm 宽 × 27 cm 高横板）
    """
    sc = 1.0 if z_stand >= 0.27 else float(np.clip(z_stand / 0.27, 0.36, 1.0))
    s2_h = round(0.20 * sc, 3)
    s2_t = 0.80
    bm_h = round(0.27 * sc, 3)
    bm_w = round(max(0.14, 0.35 * sc), 3)
    cb_h = round(0.16 * sc, 3)
    boxes = [
        StepPlateau("two_step_80_s1", 0.5 * s2_t, 45.5, 0.5 * s2_t, 1.60, s2_h, "0.28 0.56 0.78 1"),
        StepPlateau("two_step_80_s2", s2_t + 1.20, 45.5, 1.20, 1.60, 2.0 * s2_h, "0.20 0.42 0.68 1"),
        StepPlateau("beam_bar", 0.5 * bm_w, -45.5, 0.5 * bm_w, 0.605, bm_h, "0.52 0.56 0.62 1"),
        StepPlateau("beam_curb_L", 0.075, -45.5 + 0.52, 1.475, 0.08, cb_h, "0.66 0.60 0.44 1"),
        StepPlateau("beam_curb_R", 0.075, -45.5 - 0.52, 1.475, 0.08, cb_h, "0.66 0.60 0.44 1"),
    ]
    zones = [
        SpawnZone("two_step_80_base", -1.25, -0.45, 44.7, 46.3, -0.35, 0.35),
        SpawnZone("two_step_80_mid", 0.22, 0.58, 44.7, 46.3, -0.25, 0.25),
        SpawnZone("beam_runup", -2.20, -0.55, -45.75, -45.25, -0.12, 0.12),
    ]
    return boxes, zones


def build_terrain_layout(
    step_heights: tuple[float, ...],
    terrain_mode: str = "step",
    z_stand: float = 0.25,
    wheel_radius: float = 0.06,
) -> tuple[tuple[StepPlateau, ...], tuple[RampSlope, ...], tuple[SpawnZone, ...]]:
    """程序化方体障碍、坡道与出生区的单一真值构建函数。"""
    base_plats = list(make_plateaus(step_heights))
    yaw_drop = 1.20 if terrain_mode == "all" else 0.25
    zones = [
        SpawnZone(f"drop_{p.name}", p.x_max - 1.35, p.x_max - 0.45, p.y_center - 1.0, p.y_center + 1.0, -yaw_drop, yaw_drop)
        for p in base_plats
    ]
    if terrain_mode != "all":
        return tuple(base_plats), (), tuple(zones)

    for p in base_plats[:2]:
        zones.append(SpawnZone(f"stepup_{p.name}", p.x_max + 0.55, p.x_max + 1.45, p.y_center - 1.0, p.y_center + 1.0, math.pi - 0.35, math.pi + 0.35))

    ramp_boxes, ramps, ramp_zones = _make_ramps_and_bridges(z_stand)
    stair_boxes, stair_zones = _make_staircases(wheel_radius)
    bump_boxes, bump_zones = _make_speed_bumps(wheel_radius)
    rough_boxes, rough_zones = _make_rough_bumps(wheel_radius)
    climb_boxes, climb_ramps, climb_zones = _make_climb_highlands()
    fly_boxes, fly_ramps, fly_zones = _make_fly_ramps(z_stand)
    step_gap_boxes, step_gap_zones = _make_two_step_and_beam_gap(z_stand)

    all_boxes = base_plats + ramp_boxes + stair_boxes + bump_boxes + rough_boxes + climb_boxes + fly_boxes + step_gap_boxes
    all_ramps = ramps + climb_ramps + fly_ramps
    all_zones = (
        zones + ramp_zones + stair_zones + bump_zones + rough_zones + climb_zones
        + fly_zones * 2 + step_gap_zones * 2
    )
    return tuple(all_boxes), tuple(all_ramps), tuple(all_zones)


def plateaus_to_xml_snippet(plateaus: tuple[StepPlateau, ...], ramps: tuple[RampSlope, ...] = ()) -> str:
    lines = []
    for p in plateaus:
        hz = 0.5 * p.height
        lines.append(
            f'<geom name="{p.name}" type="box" '
            f'pos="{p.x_center:.4f} {p.y_center:.4f} {hz:.4f}" '
            f'size="{p.half_x:.4f} {p.half_y:.4f} {hz:.4f}" '
            f'contype="1" conaffinity="3" friction="1.15 0.02 0.001" rgba="{p.rgba}"/>'
        )
    for r in ramps:
        dx = r.x_end - r.x_start
        dz = r.z_end - r.z_start
        length = math.hypot(dx, dz)
        ang = math.atan2(dz, dx)
        hz = 0.5 * r.thickness
        cx = 0.5 * (r.x_start + r.x_end) + hz * math.sin(ang)
        cz = 0.5 * (r.z_start + r.z_end) - hz * math.cos(ang)
        qw = math.cos(0.5 * ang)
        qy = -math.sin(0.5 * ang)
        lines.append(
            f'<geom name="{r.name}" type="box" '
            f'pos="{cx:.4f} {r.y_center:.4f} {cz:.4f}" '
            f'quat="{qw:.6f} 0 {qy:.6f} 0" '
            f'size="{0.5 * length:.4f} {r.half_y:.4f} {hz:.4f}" '
            f'contype="1" conaffinity="3" friction="1.15 0.02 0.001" rgba="{r.rgba}"/>'
        )
    return "\n".join(lines)


def build_arena_xml_for_robot(
    cfg: RobotConfig,
    step_heights: tuple[float, ...],
    cache_dir: str = DEFAULT_CACHE_DIR,
    terrain_mode: str = "step",
    z_stand: float = 0.25,
) -> str:
    """编译机器人 XML，并将按机器人尺度缩放的程序化越障地形注入 worldbody。"""
    wr = float(cfg.wheel_radius)
    plateaus, ramps, _ = build_terrain_layout(
        step_heights, terrain_mode=terrain_mode, z_stand=z_stand, wheel_radius=wr
    )
    snippet = plateaus_to_xml_snippet(plateaus, ramps)
    h_tag = "_".join(f"{int(round(h * 1000))}" for h in step_heights)
    if terrain_mode == "all":
        tag = f"arena_v263_{terrain_mode}_{int(round(z_stand * 1000))}_r{int(round(wr * 1000))}_{h_tag}"
    else:
        tag = f"arena_{h_tag}"
    return compile_robot_xml(cfg, cache_dir=cache_dir, extra_worldbody_xml=snippet, extra_tag=tag)


class ArenaTerrain:
    """与生成 MJCF 一致的 GPU 可微高度查询与多点地形探针。"""

    def __init__(
        self,
        plateaus: tuple[StepPlateau, ...],
        device: str | torch.device = "cpu",
        ramps: tuple[RampSlope, ...] = (),
        spawn_zones: tuple[SpawnZone, ...] = (),
        probe_offsets: tuple[tuple[float, float], ...] = _STEP_PROBES_2,
        terrain_mode: str = "step",
    ):
        self.plateaus = plateaus
        self.ramps = ramps
        self.spawn_zones = spawn_zones
        self.terrain_mode = terrain_mode
        self.probe_offsets = probe_offsets
        self.device = torch.device(device)

        self.x_min = torch.tensor([p.x_min for p in plateaus], dtype=torch.float32, device=self.device)
        self.x_max = torch.tensor([p.x_max for p in plateaus], dtype=torch.float32, device=self.device)
        self.y_min = torch.tensor([p.y_min for p in plateaus], dtype=torch.float32, device=self.device)
        self.y_max = torch.tensor([p.y_max for p in plateaus], dtype=torch.float32, device=self.device)
        self.heights = torch.tensor([p.height for p in plateaus], dtype=torch.float32, device=self.device)

        if ramps:
            self.r_x0 = torch.tensor([r.x_start for r in ramps], dtype=torch.float32, device=self.device)
            self.r_x1 = torch.tensor([r.x_end for r in ramps], dtype=torch.float32, device=self.device)
            self.r_y0 = torch.tensor([r.y_min for r in ramps], dtype=torch.float32, device=self.device)
            self.r_y1 = torch.tensor([r.y_max for r in ramps], dtype=torch.float32, device=self.device)
            self.r_z0 = torch.tensor([r.z_start for r in ramps], dtype=torch.float32, device=self.device)
            self.r_z1 = torch.tensor([r.z_end for r in ramps], dtype=torch.float32, device=self.device)
        else:
            self.r_x0 = self.r_x1 = self.r_y0 = self.r_y1 = self.r_z0 = self.r_z1 = None

        self._probe_dx = torch.tensor([o[0] for o in probe_offsets], dtype=torch.float32, device=self.device)
        self._probe_dy = torch.tensor([o[1] for o in probe_offsets], dtype=torch.float32, device=self.device)

    @property
    def feat_dim(self) -> int:
        return len(self.probe_offsets)

    @classmethod
    def from_step_heights(
        cls,
        step_heights: tuple[float, ...],
        device: str | torch.device = "cpu",
        terrain_mode: str = "step",
        z_stand: float = 0.25,
        wheel_radius: float = 0.06,
    ) -> "ArenaTerrain":
        plateaus, ramps, zones = build_terrain_layout(
            step_heights, terrain_mode=terrain_mode, z_stand=z_stand, wheel_radius=wheel_radius
        )
        probes = _ALL_PROBES_9 if terrain_mode == "all" else _STEP_PROBES_2
        return cls(
            plateaus,
            device=device,
            ramps=ramps,
            spawn_zones=zones,
            probe_offsets=probes,
            terrain_mode=terrain_mode,
        )

    @torch.no_grad()
    def ground_height(self, x: torch.Tensor, y: torch.Tensor) -> torch.Tensor:
        if not self.plateaus:
            return torch.zeros_like(x)
        xu = x.unsqueeze(-1)
        yu = y.unsqueeze(-1)
        inside_b = (xu >= self.x_min) & (xu <= self.x_max) & (yu >= self.y_min) & (yu <= self.y_max)
        h_box = torch.where(inside_b, self.heights, torch.zeros_like(self.heights)).max(dim=-1).values
        if self.r_x0 is None:
            return h_box
        inside_r = (xu >= self.r_x0) & (xu <= self.r_x1) & (yu >= self.r_y0) & (yu <= self.r_y1)
        frac = ((xu - self.r_x0) / (self.r_x1 - self.r_x0).clamp(min=1e-6)).clamp(0.0, 1.0)
        z_lin = self.r_z0 + (self.r_z1 - self.r_z0) * frac
        h_ramp = torch.where(inside_r, z_lin, torch.zeros_like(z_lin)).max(dim=-1).values
        return torch.maximum(h_box, h_ramp)

    def smooth_ground_height(
        self,
        x: torch.Tensor,
        y: torch.Tensor,
        sigma_m: float = 0.06,
    ) -> torch.Tensor:
        """高斯平滑高度 VJP：前向保持逐位一致，反向提供相对 (x, y) 的平滑台阶/凹坑边缘梯度。"""
        h_exact = self.ground_height(x.detach(), y.detach())
        if not (x.requires_grad or y.requires_grad) or sigma_m <= 0.0:
            return h_exact
        with torch.no_grad():
            d = float(sigma_m)
            xd, yd = x.detach(), y.detach()
            h_px_my = self.ground_height(xd + d, yd - d)
            h_px_0 = self.ground_height(xd + d, yd)
            h_px_py = self.ground_height(xd + d, yd + d)
            h_mx_my = self.ground_height(xd - d, yd - d)
            h_mx_0 = self.ground_height(xd - d, yd)
            h_mx_py = self.ground_height(xd - d, yd + d)
            h_0_py = self.ground_height(xd, yd + d)
            h_0_my = self.ground_height(xd, yd - d)
            inv_2d = 1.0 / (2.0 * d)
            gx = (0.25 * (h_px_my - h_mx_my) + 0.50 * (h_px_0 - h_mx_0) + 0.25 * (h_px_py - h_mx_py)) * inv_2d
            gy = (0.25 * (h_mx_py - h_mx_my) + 0.50 * (h_0_py - h_0_my) + 0.25 * (h_px_py - h_px_my)) * inv_2d
        return h_exact + (x - x.detach()) * gx + (y - y.detach()) * gy

    def local_terrain_features(
        self,
        p: torch.Tensor,
        R: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """在航向对齐系下返回 (h_ground(..., 1), dh_probes(..., feat_dim))，供 WorldModel 与 Critic 使用。"""
        hg = self.ground_height(p[..., 0], p[..., 1])
        fwd = R[..., :2, 0]
        fwd_u = fwd / fwd.norm(dim=-1, keepdim=True).clamp(min=1e-6)
        ux, uy = fwd_u[..., 0:1], fwd_u[..., 1:2]
        px = p[..., 0:1] + ux * self._probe_dx - uy * self._probe_dy
        py = p[..., 1:2] + uy * self._probe_dx + ux * self._probe_dy
        hp = self.ground_height(px, py)
        return hg.unsqueeze(-1), hp - hg.unsqueeze(-1)
