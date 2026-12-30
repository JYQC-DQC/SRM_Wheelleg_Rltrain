"""Collect successful, unassisted P1 stair demonstrations on the identified 1129 plant."""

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

from shu_train.wheelleg.checkpoints import load_actor
from shu_train.wheelleg.config import load_policy, load_robot
from shu_train.wheelleg.history import HistoryBuffer
from shu_train.wheelleg.tensor_ops import observation_tensor

from . import j001, reference, stair_eval, stairs

STEPS = stairs.STEPS
GOALS = 5


class Teacher:
    """P1 v4 keeps its own five scaled SHU frames and raw previous output."""

    def __init__(self, path: Path, count: int) -> None:
        params = path.parent / "params"
        self.robot = load_robot(params / "robot.yaml")
        self.policy = load_policy(params / "policy_meta.yaml")
        cfg = j001.asset.GIMBAL
        if (
            list(self.robot.joint_order) != cfg["joint_order"]
            or list(self.robot.leg_indices) != cfg["leg_indices"]
            or list(self.robot.wheel_indices) != cfg["wheel_indices"]
            or list(self.robot.q_default_rad) != cfg["q_default_rad"]
            or list(self.policy.action_scales) != j001.asset.TRAINING["policy"]["action_scales"]
            or (self.robot.control_hz, self.robot.policy_hz) != (cfg["control_hz"], cfg["policy_hz"])
        ):
            raise ValueError("P1 and 1129 need matching joint order, defaults, output scales and rates")
        self.actor = load_actor(path, self.policy, source_task="p1-stairs")
        self.history = HistoryBuffer(count, "cpu")
        self.previous = torch.zeros(count, 6)
        self.q0 = torch.tensor(j001.asset.Q_DEFAULT_LEG)
        self.order = list(self.robot.leg_indices + self.robot.wheel_indices)
        self.inverse = [self.order.index(i) for i in range(6)]

    @torch.inference_mode()
    def __call__(self, obs: torch.Tensor, goal: torch.Tensor) -> torch.Tensor:
        if obs.shape != (len(self.previous), 22) or goal.shape != (len(obs), 25) or goal[:, 4].any():
            raise ValueError("Expected J001 observations and online drive commands without a jump")
        q = obs.new_zeros(len(obs), 6)
        q[:, list(self.robot.leg_indices)] = obs[:, :4] + self.q0
        fields = dict(
            command=goal[:, :3],
            height=goal[:, 3:4],
            angular_velocity=obs[:, 10:13],
            gravity=obs[:, 13:16],
            joint_position=q,
            joint_velocity=obs[:, 4:10][:, self.inverse],
            previous_action=self.previous,
        )
        frame = observation_tensor(self.robot, self.policy, fields)
        self.history.update(frame, True)
        self.previous = self.actor(torch.cat((frame, torch.zeros_like(goal[:, :1])), dim=-1), self.history.flat())
        if not torch.isfinite(self.previous).all():
            raise FloatingPointError("Non-finite P1 output")
        return self.previous[:, self.order]


def _cases(high: bool = False) -> list[dict]:
    # Exclude the exact screening and holdout combinations. No scripted button or future terrain hint.
    variants = (
        (0.85, 1.35, 0.29, 0),
        (0.95, 1.60, 0.30, 3),
        (1.10, 1.75, 0.30, -3),
        (1.20, 1.80, 0.30, 0),
        (1.35, 1.90, 0.31, -2),
        (1.50, 2.00, 0.295, 2),
    )
    cases = []
    for c in stairs.COURSES:
        rows = variants
        if high and c.rise >= 0.20:
            rows = variants + (
                (0.90, 1.40, 0.31, 0),
                (0.95, 1.65, 0.305, -4),
                (1.12, 1.7, 0.30, 4),
                (1.18, 1.90, 0.30, 0),
                (1.28, 2.0, 0.31, -3),
                (1.4, 1.95, 0.30, 3),
                (1.5, 1.85, 0.305, 0),
                (1.55, 1.5, 0.31, 0),
            )
        for distance, speed, height, yaw in rows:
            cases.append(
                dict(
                    course=c.name,
                    direction="up",
                    count=c.count,
                    rise_m=c.rise,
                    tread_m=c.tread,
                    lip=c.lip,
                    spawn=(-distance - (0.10 if c.lip else 0), c.y, math.radians(yaw)),
                    exit_x_m=c.end,
                    vx_m_s=speed,
                    height_m=height,
                )
            )
    return cases


class DemoCPU(stair_eval.StairCPU):
    stair_contact = True
    sample_steps = STEPS


def _environment(cases: list[dict], steps: int = STEPS) -> DemoCPU:
    ev = import_module(f"{reference.PACKAGE}.eval")
    j001.cpu.prepare_mj_model = j001.prepare
    cfg = j001.asset.load_robot("shu_j001_1129")
    model = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(model, cfg)
    table = j001.asset.make_reset_table(model, cfg, topo)
    terrain, path = stairs.arena(cfg, topo, table)
    clips = torch.zeros(len(cases), steps + 1 + GOALS, 5)
    clips[..., 0] = torch.tensor([c["vx_m_s"] for c in cases])[:, None]
    clips[..., 3] = torch.tensor([c["height_m"] for c in cases])[:, None]
    cmd = j001.OnlineCommands(clips.flatten(0, 1), [clips.shape[1]] * len(cases))
    fk = ev.DiffFK.from_mj_model(model, topo, device="cpu")
    task = reference.reference_task("all_in_one_blind")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand, terrain=terrain)
    with TemporaryDirectory() as temp:
        tree = ET.parse(path)
        tree.find("compiler").set("discardvisual", "true")
        xml = Path(temp) / "demonstrations.xml"
        tree.write(xml, encoding="utf-8")

        class SizedDemo(DemoCPU):
            sample_steps = steps

        return SizedDemo(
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
            eval_spawns=[case["spawn"] for case in cases],
        )


def _validate(data: dict[str, torch.Tensor]) -> None:
    if not all(torch.isfinite(v).all() for v in data.values()):
        raise FloatingPointError("Non-finite demonstration")
    if not torch.equal(data["s"][:, 1:], data["s1"][:, :-1]):
        raise ValueError("Discontinuous demonstration state")
    if not torch.equal(data["a"][:, :-1], data["a_prev"][:, 1:]) or not torch.equal(
        data["obs"][..., -6:], data["a_prev"]
    ):
        raise ValueError("Observation and applied actions disagree")


@torch.inference_mode()
def collect(teacher_path: Path, out: Path, high: bool = False) -> dict:
    cases = _cases(high)
    steps = 800 if high else STEPS
    teacher = Teacher(teacher_path, len(cases))
    env = _environment(cases, steps)
    env.max_episode_steps = steps + 1
    history = {key: [] for key in ("s", "s1", "a", "a_prev", "xi", "obs", "goal")}
    failed = torch.zeros(env.N, dtype=torch.bool)
    for _ in range(steps):
        obs = env.observe()
        goal = env.cmd.goal(env.f, GOALS)
        # Preserve the action actually passed to the identified drive, including RapidWM's clipping.
        step = env.step_core(teacher(obs, goal))
        step.update(obs=obs, goal=goal)
        failed |= step["done"] | ~torch.isfinite(step["s1"]).all(-1)
        for key, values in history.items():
            values.append(step[key])
    rows = []
    for i, (case, trace) in enumerate(zip(cases, env.samples, strict=True)):
        row = stair_eval._score(case, trace, bool(failed[i]), env.robot_cfg.wheel_radius)
        row["max_lateral_m"] = float(np.abs(trace[:, 2:4] - case["spawn"][1]).max())
        row["gimbal_ticks"] = int(env.contacts[i, :, stair_eval.CONTACTS.index("gimbal")].sum())
        row["passed"] &= (
            row["max_lateral_m"] <= 1.0 and not row["gimbal_ticks"] and not env.datas[i].warning.number.any()
        )
        rows.append(row)
    keep = [i for i, row in enumerate(rows) if row["passed"]]
    report = dict(
        teacher=str(teacher_path),
        robot=env.robot_cfg.id,
        steps=steps,
        scenarios=rows,
        retained=keep,
        summary=dict(cases=len(cases), passed=len(keep), transitions=len(keep) * steps),
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    if not keep:
        raise RuntimeError("No complete teacher ascents. Inspect the JSON before training.")
    data = {key: torch.stack(values, dim=1)[keep] for key, values in history.items()}
    _validate(data)
    torch.save(data, out)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--teacher", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--high", action="store_true", help="8 s with extra 20 and 21 cm attempts")
    args = parser.parse_args()
    torch.set_num_threads(1)
    print(json.dumps(collect(args.teacher, args.out, args.high)["summary"]))


if __name__ == "__main__":
    main()
