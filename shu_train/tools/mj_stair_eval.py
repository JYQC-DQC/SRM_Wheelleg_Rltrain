"""Headless J001 T1–T10 evaluation. JSON goes to stdout. No training files are changed."""

import argparse
import json
from copy import deepcopy
from itertools import product
from pathlib import Path

import numpy as np
import torch
import yaml

from shu_train.tools.mj_scut_play import CoursePlayer
from shu_train.tools.mj_training_stairs import StairCourse

# Main rise, pitch (m), count. Only T9 has the raised lip. T10 is flat.
CASES = {
    "T1": (0.10, 0.60, 1),
    "T2": (0.15, 0.60, 1),
    "T3": (0.20, 0.60, 1),
    "T4": (0.10, 0.60, 3),
    "T5": (0.15, 0.45, 5),
    "T6": (0.20, 0.30, 3),
    "T7": (0.20, 0.30, 10),
    "T8": (0.21, 0.30, 10),
    "T9": (0.20, 0.30, 5),
    "T10": (0.0, 0.0, 0),
}
DIRECTIONS = ("up", "down", "reverse_down")


def fixed_course(meta: dict, case: str, direction: str) -> StairCourse:
    """Use the same geometry and saved route-height midpoint across legacy and directional checkpoints."""
    meta = deepcopy(meta)
    terrain = meta["stages"]["stairs"]["terrain"]
    height, width, count = CASES[case]
    terrain["rows"] = 1
    terrain["tile_size_m"] = [12.0, 12.0]
    terrain["stair_lip"] = {"height_m": 0.05, "width_m": 0.10}
    terrain["stair_levels"] = {}
    for key in ("up", "down"):
        terrain["stair_levels"][key] = [
            dict(
                step_height_m=height if count else CASES["T1"][0],
                step_width_m=width if count else CASES["T1"][1],
                step_count=count or 1,
                platform_width_m=4.0,
                first_edge_x_m=1.10,
                height_range_m=terrain["route"][f"{key}_height_range_m"],
            )
        ]
    course = StairCourse(meta)
    if count:
        profile = "pyramid_down" if direction == "up" else "pyramid_up"
        if case == "T9":
            profile += "_lip"
        _, _, z, bands = course.tiles[profile, 0]
    else:
        profile, z, bands = "flat", 0.0, [(6.0, 0.0, 0.0)]
        course.height_ranges[profile, 0] = meta["training"]["commands"]["height_range_m"]
    # Keep only the requested tile. Extend the outer flat beyond the 6 m grading radius.
    bands[0] = (7.0, *bands[0][1:])
    course.profiles = [profile]
    course.tiles = {(profile, 0): (0.0, 0.0, z, bands)}
    return course


def trial(args, meta, robot, case, direction, speed, seed, *, wait_s=1, drive_s=None) -> dict:
    if case == "down7lip":
        course = StairCourse(meta)
        profile, row = "pyramid_up_lip", 7
        _, _, z, bands = course.tiles[profile, row]
        bands[0] = (7.0, *bands[0][1:])
        course.tiles = {(profile, row): (0.0, 0.0, z, bands)}
        course.profiles = [profile]
        level = meta["stages"]["stairs"]["terrain"]["stair_levels"]["down"][row]
        height, width, count = level["step_height_m"], level["step_width_m"], level["step_count"]
        lip = True
    else:
        course = fixed_course(meta, case, direction)
        profile, row = course.profiles[0], 0
        height, width, count = CASES[case]
        lip = case == "T9"
    reverse = direction == "reverse_down"
    player = CoursePlayer(
        args.checkpoint, args.params, args.xml, profile, row, reverse, "course", 0.0, seed, stair_course=course
    )
    if args.jitter:
        rng = np.random.default_rng(seed)
        q = player.data.qpos.copy()
        q[player.root_q : player.root_q + 2] = rng.uniform(-1, 1, 2)
        player.plant.reset(qpos=q)
    bands = course.tiles[profile, row][3]
    first, outer = bands[-1][0], bands[0][1]
    clearance = meta["stages"]["stairs"]["terrain"]["route"]["clearance_m"]
    vx = -speed if reverse else speed
    hz = player.robot.policy_hz
    reached = False if count else None
    supported = distance_passed = False
    max_distance = 0.0
    duration = meta["training"]["episode_length_s"] if drive_s is None else wait_s + drive_s
    for tick in range(round(duration * hz)):
        if tick == round(wait_s * hz):
            player.cmd[0, 0] = vx
        player.step()
        xy = np.abs(player.data.qpos[player.root_q : player.root_q + 2])
        max_distance = max(max_distance, float(np.linalg.norm(xy)))
        distance_passed = max_distance > course.size[0] / 2
        if count:
            wheels = np.abs(player.data.xpos[player.wheels, :2])
            reached |= bool(wheels.max() + robot["wheel_radius_m"] >= first)
            gap = np.linalg.norm(np.maximum(xy - outer, 0))
            supported |= bool(
                not player.failed
                and gap >= clearance
                and xy.max() <= course.size[0] / 2 - clearance
                and player.wheel_fz.max() > robot["airborne"]["contact_force_n"]
            )
        if player.failed or distance_passed:
            break
    return dict(
        case=case,
        direction=direction,
        seed=seed,
        vx_m_s=vx,
        height_cmd_m=player.height,
        step_height_m=height,
        step_width_m=width if count > 1 else None,
        step_count=count,
        lip=lip,
        reached_first=reached,
        route_completed=supported if count else distance_passed and not player.failed,
        distance_passed=distance_passed,
        failed=player.failed,
        timeout=not (distance_passed or player.failed),
        max_distance_m=max_distance,
        duration_s=(tick + 1) / hz,
        wait_s=wait_s,
        action_delay_steps=player.plant.action_delay_steps,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path)
    parser.add_argument("--params", type=Path)
    parser.add_argument("--xml", type=Path)
    parser.add_argument("--tests", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--directions", nargs="+", choices=DIRECTIONS, default=DIRECTIONS)
    parser.add_argument("--speeds", type=float, nargs="+", default=[1.0, 1.5, 2.0])
    parser.add_argument("--seeds", type=int, nargs="+", default=[42])
    parser.add_argument("--jitter", action="store_true", help="Seeded XY start offset of up to 1 m per axis")
    args = parser.parse_args()
    if any(not 0 < speed <= 2.5 for speed in args.speeds) or min(args.seeds) < 0:
        parser.error("speeds must be in (0, 2.5] m/s and seeds must be non-negative")
    torch.set_num_threads(1)
    args.params = args.params or args.checkpoint.parent / "params"
    meta = yaml.safe_load((args.params / "policy_meta.yaml").read_text(encoding="utf-8"))
    robot = yaml.safe_load((args.params / "robot.yaml").read_text(encoding="utf-8"))["training"]
    rows, summary = [], []
    for case in args.tests:
        directions = ["flat"] if case == "T10" else args.directions
        for direction, speed in product(directions, args.speeds):
            runs = [trial(args, meta, robot, case, direction, speed, seed) for seed in args.seeds]
            rows.extend(runs)
            group = dict(case=case, direction=direction, vx_m_s=runs[0]["vx_m_s"], trials=len(runs))
            for metric in ("reached_first", "route_completed", "distance_passed", "failed", "timeout"):
                if runs[0][metric] is not None:
                    group[metric + "_rate"] = sum(r[metric] for r in runs) / len(runs)
            summary.append(group)
    print(json.dumps(dict(checkpoint=str(args.checkpoint), jitter=args.jitter, summary=summary, trials=rows), indent=2))


if __name__ == "__main__":
    main()
