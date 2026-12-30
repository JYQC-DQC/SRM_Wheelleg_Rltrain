"""MuJoCo replay atlas for J001. World axes are metres, yaw is in radians."""

from importlib import import_module
from math import pi
from xml.etree import ElementTree

import mujoco as mj
import numpy as np
import yaml

from shu_train.tools.mj_training_stairs import StairCourse

from . import j001_asset, reference, stairs

terrain = import_module(f"{reference.PACKAGE}.terrain")
TUNNEL = "30 cm 隧道横梁"
TUNNEL_X, TUNNEL_Y = 127.0, -53.0
RISE = ("起身 · 双后", "起身 · 双前", "起身 · 左前右后", "起身 · 左后右前")
FLIGHTS = ("盲控 · 正向上楼", "盲控 · 正向下楼", "盲控 · 倒车下楼")
MIXED = {
    "上大 · 平地": "flat",
    "上大 · 粗糙地形": "rough",
    "上大 · 井字障碍": "grid",
    "上大 · 下坡": "slope",
    "上大 · 下楼": "pyramid_up",
    "上大 · 上楼": "pyramid_down",
    "上大 · 凸沿下楼": "pyramid_up_lip",
    "上大 · 凸沿上楼": "pyramid_down_lip",
    "上大 · 上坡": "slope_inverted",
    "独立平地 · 小陀螺": "flat_replay",
}


class PlayMap:
    def __init__(self, *, fixed_gimbal: bool = False) -> None:
        policies = j001_asset.ROOT / "config/policies"
        meta = yaml.safe_load((policies / "p1/policy_meta.yaml").read_text(encoding="utf-8"))
        self.tunnel = yaml.safe_load((policies / "p3/policy_meta.yaml").read_text(encoding="utf-8"))["stages"][
            "tunnel"
        ]["tunnel"]
        self.mixed = StairCourse(meta, mixed=True)
        robot = j001_asset.load_robot("shu_j001")
        z = sum(robot.commands.height_range) / 2
        heights = robot.resolved_jump(z)["step_heights"]
        self.boxes, self.ramps, _ = terrain.build_terrain_layout(
            heights, terrain_mode="all", z_stand=z, wheel_radius=robot.wheel_radius
        )
        boxes = {box.name: box for box in self.boxes}
        self.routes = {TUNNEL: (-3.0, TUNNEL_Y, 0.0, 0.0), "WM · 平地直道": (-16.0, 0.0, 0.0, 0.0)}
        for p in self.boxes[: len(heights)]:
            label = f"{p.height * 100:.1f} cm"
            self.routes[f"WM · 下台 {label}"] = (p.x_center, p.y_center, p.height, 0.0)
            self.routes[f"WM · 上台 {label}"] = (p.x_max + 2, p.y_center, 0.0, pi)
        for label, tag in (("10°", "gentle"), ("24°", "steep")):
            p = boxes[f"ramp_{tag}_top"]
            self.routes[f"WM · {label} 上坡"] = (-2.0, p.y_center, 0.0, 0.0)
            self.routes[f"WM · {label} 下坡"] = (p.x_center, p.y_center, p.height, 0.0)
            stair = boxes[f"stair_{tag}_u0"]
            self.routes[f"WM · {stair.height * 100:g} cm 连续楼梯"] = (-2.0, stair.y_center, 0.0, 0.0)
        for name, key in (
            ("减速带", "bump_0"),
            ("碎石方砖", "rough_0_2"),
            ("两级高地", "climb_2step_a_s1"),
            ("紧凑高地", "climb_2step_b_s1"),
            ("凸缘高地", "lip_step_s1"),
            ("20° 多坡岛", "hex_island_top"),
            ("70 cm 墙", "wall_70cm"),
            ("双跳台阶", "two_step_80_s1"),
            ("训练横板", "beam_bar"),
        ):
            p = boxes[key]
            self.routes[f"WM · {name}"] = (p.x_min - 2.0, p.y_center, 0.0, 0.0)
        for tag in ("a", "b"):
            p = boxes[f"fly_{tag}_approach"]
            self.routes[f"WM · 飞坡跨坑 {tag.upper()}"] = (p.x_min + 0.4, p.y_center, p.height, 0.0)
        self.profiles = [TUNNEL, *MIXED, *list(self.routes)[1:]]
        if fixed_gimbal:
            self.profiles[1:1] = [*RISE, *FLIGHTS]
            self.boxes += stairs.boxes()
            self.routes.update({name: (-10.0, 0.0, 0.0, 0.0) for name in RISE})

    def valid_rows(self, name: str) -> tuple[int, ...]:
        if name in FLIGHTS:
            return tuple(range(len(stairs.COURSES)))
        return self.mixed.valid_rows(MIXED[name]) if name in MIXED else (0,)

    def spawn(self, name: str, row: int) -> tuple[float, float, float, float]:
        if row not in self.valid_rows(name):
            raise ValueError(f"Invalid terrain row {row} for {name}")
        if name in FLIGHTS:
            course = stairs.COURSES[row]
            if name == FLIGHTS[0]:
                return TUNNEL_X - 1.3 - (0.1 if course.lip else 0), course.y, 0.0, 0.0
            return TUNNEL_X + course.end + 1.3, course.y, course.top, pi if name == FLIGHTS[1] else 0.0
        if name in MIXED:
            return (*self.mixed.spawn(MIXED[name], row), 0.0)
        x, y, z, yaw = self.routes[name]
        return x + TUNNEL_X, y, z, yaw

    def apply(self, spec: mj.MjSpec) -> None:
        self.mixed.apply(spec)
        spec.geom("ground").group = 0
        # The SHU replay plane is at -32 m. A separate solid pad at z=0 forms the floor of both flight gaps.
        world = spec.worldbody
        surface = dict(type=mj.mjtGeom.mjGEOM_BOX, group=0, contype=1, conaffinity=3)
        world.add_geom(
            name="wm_ground",
            pos=[129, 22, -0.05],
            size=[22, 81, 0.05],
            material="flat_surface",
            friction=[1, 0.01, 0.001],
            **surface,
        )
        snippet = terrain.plateaus_to_xml_snippet(self.boxes, self.ramps)
        for item in ElementTree.fromstring(f"<worldbody>{snippet}</worldbody>"):
            attrs = {
                k: np.fromstring(v, sep=" ")
                for k, v in item.attrib.items()
                if k in ("pos", "size", "quat", "rgba", "friction")
            }
            attrs["pos"][0] += TUNNEL_X
            world.add_geom(name=f"wm_{item.attrib['name']}", **attrs, **surface)

        # Preserve the P3 beam thickness, lane width and run-up geometry while raising the top to 30 cm.
        t = self.tunnel
        length, half_lane = t["beam_length_m"], t["lane_width_m"] / 2
        reach = t["beam_offset_from_entrance_m"] + length / 2
        half_depth = (t["beam_height_m"] - t["beam_bottom_m"]) / 2
        x, y = TUNNEL_X + length / 2, TUNNEL_Y
        surface["friction"] = [1.15, 0.02, 0.001]
        world.add_geom(
            name="tunnel_beam",
            pos=[x, y, 0.30 - half_depth],
            size=[length / 2, half_lane + 0.08, half_depth],
            rgba=[0.98, 0.43, 0.10, 1],
            **surface,
        )
        for sign in (-1, 1):
            rail_y = y + sign * (half_lane + 0.04)
            world.add_geom(
                name=f"tunnel_curb_{sign}",
                pos=[x, rail_y, 0.08],
                size=[reach, 0.04, 0.08],
                rgba=[0.17, 0.35, 0.47, 1],
                **surface,
            )
            world.add_geom(
                name=f"tunnel_post_{sign}",
                pos=[x, rail_y, 0.22 - half_depth],
                size=[length / 2, 0.04, 0.06 - half_depth],
                rgba=[0.96, 0.63, 0.17, 1],
                **surface,
            )
            # Non-contact paint makes the width and approach direction legible in the following camera.
            world.add_geom(
                name=f"tunnel_mark_{sign}",
                type=mj.mjtGeom.mjGEOM_BOX,
                pos=[x - reach - 2, rail_y, 0.0005],
                size=[2, 0.015, 0.0005],
                rgba=[0.98, 0.67, 0.10, 1],
                contype=0,
                conaffinity=0,
            )
