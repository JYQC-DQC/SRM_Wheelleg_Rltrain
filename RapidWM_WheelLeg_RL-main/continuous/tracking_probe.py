"""Closed-loop audit on the identified CPU plant. Keep full trajectories in the L40 workspace."""

import argparse
import json
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import torch

from shu_train.world_model import j001, reference

from . import feedback, guide
from .bootstrap import ROOT, V5

PROBE = ROOT / "refine"
HEIGHTS = (0.16, 0.2225, 0.28, 0.17, 0.19, 0.21, 0.235, 0.25, 0.27)


def load(ckpt: Path, device="cpu"):
    feedback.install()
    ev = import_module(f"{reference.PACKAGE}.eval")
    ev.POLICY_ARCHS["h7"] = reference.SETTINGS["h7"]
    ev.robot_config_from_dict = j001.asset.checkpoint_robot
    j001.cpu.prepare_mj_model = j001.warp.prepare_mj_model = j001.prepare
    pi, cfg, saved = ev.load_policy_bundle(str(ckpt), device=device)
    if (cfg.id, cfg.sim.control_dt, cfg.sim.decimation, pi.hist, pi.obs_dim, pi.goal_dim) != (
        "shu_j001_1129",
        0.01,
        5,
        8,
        22,
        25,
    ):
        raise ValueError("Expected the J001 fixed-gimbal policy")
    return ev, pi, cfg, saved


def plant(ev, cfg, commands, *, device="cpu"):
    xml = ev.compile_robot_xml(cfg)
    model = mujoco.MjModel.from_xml_path(xml)
    topo = ev.RobotTopology.from_mj_model(model, cfg)
    table = j001.asset.make_reset_table(model, cfg, topo)
    n, frames, _ = commands.shape
    cmd = j001.OnlineCommands(commands.flatten(0, 1), [frames] * n, device=device)
    fk = ev.DiffFK.from_mj_model(model, topo, device=device)
    task = reference.reference_task("all_in_one_blind")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand, device=device)
    with TemporaryDirectory() as temp:
        tree = ET.parse(xml)
        tree.find("compiler").set("discardvisual", "true")
        path = Path(temp) / "audit.xml"
        tree.write(path, encoding="utf-8")
        cls = j001.J001CPU if str(device) == "cpu" else j001.J001Warp
        return cls(n, cfg, str(path), topo, table, cmd, mdp, device=device, eval_mode=True, randomize=False)


def summarize(obs, state, failed, targets):
    rows = []
    for i, h in enumerate(targets):
        s = state[:, i]
        o = obs[:, i]
        end = min(200, len(s) // 3)
        xy = s[:, :2]
        rest = s[min(100, len(s) // 3) :]
        z = float(s[-end:, 2].mean())
        v = s[-end:, 7:9].mean(0)
        rows.append(
            dict(
                height=h,
                actual_m=z,
                failed=bool(failed[:, i].any()),
                xyz_mm=[
                    [round(float(x) * 1000, 3) for x in s[t - 1, :3]]
                    for t in (20, 50, 100, 200, 500, 1000, 1500, 3000)
                    if t <= len(s)
                ],
                peak_mm=float(xy.norm(dim=-1).max() * 1000),
                path_mm=float(rest[:, :2].diff(dim=0).norm(dim=-1).sum() * 1000),
                span_mm=float((rest[:, :2].amax(0) - rest[:, :2].amin(0)).norm() * 1000),
                angular_rms_deg_s=float(rest[:, 10:12].square().sum(-1).mean().sqrt().rad2deg()),
                angular_change_deg_s=float(rest[:, 10:12].diff(dim=0).square().sum(-1).mean().sqrt().rad2deg()),
                height_std_mm=float(rest[:, 2].std() * 1000),
                mean_v_mm_s=(1000 * v).tolist(),
                rms_v_mm_s=float(s[-end:, 7:9].square().sum(-1).mean().sqrt() * 1000),
                wheel_rad_s=o[-end:, 8:10].mean(0).tolist(),
                wheel_action=o[-end:, -2:].mean(0).tolist(),
                pitch_deg=float(o[-end:, 13].mean().asin().rad2deg()),
                pitch_rms_deg_s=float(o[-end:, 11].square().mean().sqrt().rad2deg()),
            )
        )
    return rows


@torch.inference_mode()
def run(ckpt, targets, steps, path):
    guide.install()
    ev, pi, cfg, _ = load(ckpt)
    commands = torch.zeros(len(targets), steps + 6, 5)
    commands[..., 3] = torch.tensor(targets)[:, None]
    env = plant(ev, cfg, commands)
    history = env.observe().unsqueeze(1).repeat(1, pi.hist, 1)
    data = {k: [] for k in ("s", "s1", "a", "a_prev", "xi", "obs", "goal", "term")}
    for _ in range(steps):
        obs = env.observe()
        history = torch.cat((history[:, 1:], obs[:, None]), 1)
        goal = env.cmd.goal(env.f, 5)
        a = pi(history, goal)
        out = env.step_core(a)
        out.update(obs=obs, goal=goal)
        for k, x in data.items():
            x.append(out[k])
    samples = {k: torch.stack(x) for k, x in data.items()}
    rows = summarize(samples["obs"], samples["s1"], samples["term"], targets)
    result = dict(ckpt=str(ckpt), steps=steps, rows=rows, guide_rule=guide.RULE, guide_summary=guide.summary())
    path.parent.mkdir(exist_ok=True, parents=True)
    torch.save(samples, path.with_suffix(".pt"))
    path.write_text(json.dumps(result, allow_nan=False, indent=2))
    print("peak mm", [round(r["peak_mm"], 2) for r in rows], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--seconds", type=int, default=15)
    parser.add_argument("--dense", action="store_true")
    args = parser.parse_args()
    if not V5.is_dir():
        raise SystemExit("Run only on L40")
    torch.set_num_threads(1)
    rows = json.loads((ROOT / "scores.json").read_text())
    name = args.name
    targets = HEIGHTS if not args.dense else tuple(i / 1000 for i in range(145, 306, 5))
    tag = "dense" if args.dense else "stand"
    path = PROBE / f"{tag}_{name}_{args.seconds}.json"
    run(Path(rows[name]["path"]), targets, 100 * args.seconds, path)
