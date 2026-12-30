"""J001 stair traversal from rest. Zero jump commands by default, one online press with --button."""

import argparse
import json
import math
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import numpy as np
import torch

from . import j001, reference, stairs

STEPS = 500
TICKS_PER_S = 500
PRESS = 55


def _cases(holdout: bool, button: bool) -> list[dict]:
    approach, speed = (1.05, 1.5) if holdout else (1.3, 1.8)
    cases = []
    for mode in ("up",) if button else ("up", "down", "reverse"):
        for i, course in enumerate(stairs.COURSES):
            up = mode == "up"
            yaw = math.pi if mode == "down" else 0.0
            if holdout:
                yaw += math.radians(7 if i % 2 else -7)
            first = -0.1 if course.lip else 0.0
            cases.append(
                dict(
                    course=course.name,
                    direction=mode,
                    count=course.count,
                    rise_m=course.rise,
                    tread_m=course.tread,
                    lip=course.lip,
                    spawn=(first - approach if up else course.end + approach, course.y, yaw),
                    exit_x_m=course.end if up else first,
                    vx_m_s=-speed if mode == "reverse" else speed,
                    height_m=0.30 if up else 0.24,
                )
            )
    return cases


def _commands(cases: list[dict], frames: int, jump: dict, button: bool) -> j001.OnlineCommands:
    clips = torch.zeros(len(cases), STEPS + frames + 1, 5)
    for case, clip in zip(cases, clips, strict=True):
        clip[:, 0] = case["vx_m_s"]
        clip[:, 3] = case["height_m"]
    if button:
        pulse = torch.zeros(60, 5)
        n = reference.command.inject_jump_pulse(
            pulse, 0, 0.30, 0.71, h_crouch=jump["h_crouch"], h_land=jump["h_land"], air_steps=jump["air_steps"]
        )
        # Goal at frame f starts with f+1, matching the 100 Hz online controller.
        clips[:, PRESS + 1 : PRESS + 1 + 2 * n, 3:] = pulse[:n, 3:].repeat_interleave(2, dim=0)
    return j001.OnlineCommands(clips.flatten(0, 1), [clips.shape[1]] * len(cases))


class StairCPU(j001.J001CPU):
    def _init_per_env_models(self) -> None:
        super()._init_per_env_models()
        self.tick = 0
        self.samples = np.empty((self.N, STEPS * self.decim, 8))
        self.wheels = set(self.topo.wheel_body_ids)

    def _step_physics_substep(self, policy_ctrl, spring_ctrl) -> None:
        super()._step_physics_substep(policy_ctrl, spring_ctrl)
        root = self.topo.root_body_id
        left, right = self.topo.wheel_body_ids
        bodies = self.base_m.geom_bodyid
        for i, d in enumerate(self.datas):
            # MuJoCo contact and geometry buffers describe the start of this 2 ms tick.
            ground = set()
            for contact in d.contact:
                if contact.dist <= 0:
                    a, b = bodies[contact.geom]
                    if a == 0 or b == 0:
                        ground.add(a + b)
            self.samples[i, self.tick] = (
                d.xpos[left, 0],
                d.xpos[right, 0],
                d.xpos[left, 1],
                d.xpos[right, 1],
                d.xmat[root, 6],
                d.xmat[root, 8],
                d.qvel[2],
                ground == self.wheels,
            )
        self.tick += 1


def _score(case: dict, trace: np.ndarray, fell: bool, radius: float) -> dict:
    sign = 1 if case["direction"] == "up" else -1
    # Use the trailing wheel in the direction of progress, including negative body vx on descent.
    rear = (sign * trace[:, :2]).min(axis=1) - radius
    side = abs(trace[:, 2:4] - case["spawn"][1]).max(axis=1)
    invalid = (side > 1.8) | ~np.isfinite(trace).all(axis=1)
    valid = ~np.maximum.accumulate(invalid)
    end = sign * case["exit_x_m"]
    edges = end - np.arange(case["count"]) * case["tread_m"]
    crossed = int((edges < rear[valid].max(initial=-np.inf)).sum())
    stable = valid & (rear > end) & (trace[:, 5] >= math.cos(math.radians(15)))
    stable &= (abs(trace[:, 6]) < 0.25) & (trace[:, 7] == 1)
    hold = round(0.15 * TICKS_PER_S)
    periods = np.flatnonzero(np.convolve(stable, np.ones(hold), "full") >= hold)
    settled = (int(periods[0]) + 1) / TICKS_PER_S if len(periods) else None
    left_lane = bool(invalid.any())
    passed = settled is not None and not (fell or left_lane) and rear[-1] > end
    stalled = not (fell or left_lane or passed) and rear[-1] <= end and rear[-1] - rear[-TICKS_PER_S] < 0.05
    peak = np.degrees(np.arcsin(np.clip(abs(trace[valid, 4]).max(initial=0), 0, 1)))
    return dict(
        **case,
        steps_crossed=crossed,
        progress=crossed / case["count"],
        peak_pitch_deg=float(peak),
        fell=fell,
        off_lane=left_lane,
        stalled=bool(stalled),
        settled_s=settled,
        passed=bool(passed),
    )


def _summary(rows: list[dict]) -> dict:
    result = {}
    for mode in ("", "up", "down", "reverse"):
        sub = [r for r in rows if not mode or r["direction"] == mode]
        prefix = mode + "_" if mode else ""
        result[prefix + "cases"] = len(sub)
        for key, name in (("passed", "passed"), ("fell", "falls"), ("stalled", "stalls"), ("off_lane", "off_lane")):
            result[prefix + name] = sum(r[key] for r in sub)
        result[prefix + "progress" if mode else "progress_mean"] = (
            sum(r["progress"] for r in sub) / len(sub) if sub else None
        )
    return result


@torch.inference_mode()
def evaluate(ckpt: Path, holdout: bool = False, button: bool = False, physical: bool = False) -> dict:
    ev = import_module(f"{reference.PACKAGE}.eval")
    ev.POLICY_ARCHS["h7"] = reference.SETTINGS["h7"]
    j001.install(import_module(f"{reference.PACKAGE}.train"), ev)
    pi, cfg, saved = ev.load_policy_bundle(str(ckpt))
    if cfg.id != "shu_j001_1129" or cfg.sim.control_dt != 0.01 or cfg.sim.decimation != 5:
        raise ValueError("Expected 1129 fixed-gimbal J001 checkpoint at 500/100 Hz")
    frames = saved["policy_meta"]["goal_frames"]
    cases = _cases(holdout, button)
    flat = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(flat, cfg)
    table = ev.calibrate_reset_table(flat, cfg, topo)
    terrain, path = stairs.arena(cfg, topo, table, device="cpu")
    cmd = _commands(cases, frames, cfg.resolved_jump(table.z_stand, topo.chassis_bottom_offset), button)
    fk = ev.DiffFK.from_mj_model(flat, topo, device="cpu")
    task = reference.reference_task("all_in_one_blind")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand, terrain=terrain)
    with TemporaryDirectory() as temp:
        # Avoid copying ~350 MB of visual meshes per case. Retain all contact geometry and body inertias.
        tree = ET.parse(path)
        tree.find("compiler").set("discardvisual", "true")
        xml = Path(temp) / "stairs.xml"
        tree.write(xml, encoding="utf-8")
        env = StairCPU(
            len(cases),
            cfg,
            str(xml),
            topo,
            table,
            cmd,
            mdp,
            eval_mode=True,
            randomize=False,
            terrain=terrain,
            eval_spawns=[c["spawn"] for c in cases],
        )
    history = env.observe().unsqueeze(1).repeat(1, pi.hist, 1)
    end = np.full(len(cases), -1, dtype=np.int64)
    for _ in range(STEPS):
        history = torch.cat((history[:, 1:], env.observe().unsqueeze(1)), 1)
        a = pi(history, cmd.goal(env.f, frames))
        out = env.step_core(a)
        finite = torch.isfinite(out["s1"]).all(1) & torch.isfinite(a).all(1)
        stop = out["term"]
        if physical:
            # Independent check without relative height or chassis clearance predictors.
            p, rotation, v, *_ = env.state()
            stop = out["contact_hit"] | (p[:, 2] < -0.20) | (rotation[:, 2, 2] < mdp.term_tilt_cos)
            stop |= v.norm(dim=1) > mdp.term_speed
        for i in np.flatnonzero((end < 0) & (stop | ~finite).numpy()):
            end[i] = env.tick
            cases[i]["failure_s"] = env.tick / TICKS_PER_S
            cases[i]["failure_x_m"] = float(out["s1"][i, 0]) if finite[i] else None
            cases[i]["failure_type"] = (
                "nonfinite" if not finite[i] else "chassis_contact" if out["contact_hit"][i] else "state_limit"
            )
    rows = [
        _score(case, samples if tick < 0 else samples[:tick], bool(tick >= 0), cfg.wheel_radius)
        for case, samples, tick in zip(cases, env.samples, end, strict=True)
    ]
    return dict(
        ckpt=str(ckpt),
        iteration=saved["iteration"],
        robot=cfg.id,
        holdout=holdout,
        physical=physical,
        duration_s=STEPS / 100,
        press_s=PRESS / 100 if button else None,
        jump_target_m=0.71 if button else None,
        rule="Both wheels beyond exit, wheels-only contact, tilt <=15 deg and |vz| <0.25 m/s for 0.15 s. "
        "No termination, retreat behind exit at finish, or wheel centers outside lane over the trial.",
        summary=_summary(rows),
        scenarios=rows,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    parser.add_argument("--holdout", action="store_true", help="1.05 m approach, +/-7 degrees, 1.5 m/s")
    parser.add_argument("--button", action="store_true", help="Ascent only, one 0.71 m jump request at 0.55 s")
    parser.add_argument("--physical", action="store_true", help="Ignore predictive height and clearance stops only")
    args = parser.parse_args()
    torch.set_num_threads(1)
    result = evaluate(args.ckpt, args.holdout, args.button, args.physical)
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(result, allow_nan=False, indent=2), encoding="utf-8")
    print(json.dumps(result["summary"]))


if __name__ == "__main__":
    main()
