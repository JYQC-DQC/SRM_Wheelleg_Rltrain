"""Online zero-speed stand-up test after a passive 160 ms release. No respawn credit."""

import argparse
import json
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import numpy as np
import torch

from . import j001, reference, rise
from .metrics import _first_hold

MODES = ("BB", "FF", "FB", "BF")


def _wheels_only(model, data, wheels: set) -> bool:
    contact = set()
    for c in data.contact:
        a, b = model.geom_bodyid[c.geom]
        if (a == 0 or b == 0) and c.dist <= 0:
            contact.add(a + b)
    return contact == wheels


@torch.inference_mode()
def evaluate(ckpt: Path, holdout: bool = False) -> dict:
    ev = import_module(f"{reference.PACKAGE}.eval")
    ev.POLICY_ARCHS["h7"] = reference.SETTINGS["h7"]
    j001.cpu.prepare_mj_model = j001.prepare
    ev.robot_config_from_dict = j001.asset.checkpoint_robot
    pi, cfg, saved = ev.load_policy_bundle(str(ckpt))
    if cfg.id != "shu_j001_1129" or cfg.sim.control_dt != 0.01:
        raise ValueError("Expected the fixed-gimbal 100 Hz J001")
    frames = saved["policy_meta"]["goal_frames"]
    steps, n, seed = (500, 32, 11292) if holdout else (500, 12, 11291)
    with TemporaryDirectory() as temp:
        tree = ET.parse(ev.compile_robot_xml(cfg))
        tree.find("compiler").set("discardvisual", "true")
        xml = Path(temp) / "rise.xml"
        tree.write(xml, encoding="utf-8")
        model = mujoco.MjModel.from_xml_path(str(xml))
        topo = ev.RobotTopology.from_mj_model(model, cfg)
        table = j001.asset.make_reset_table(model, cfg, topo)
        clips = torch.zeros(n, steps + frames + 1, 5)
        clips[..., 3] = table.z_stand
        cmd = j001.OnlineCommands(clips.flatten(0, 1), [clips.shape[1]] * n)
        fk = ev.DiffFK.from_mj_model(model, topo, device="cpu")
        task = reference.reference_task("all_in_one_blind")
        mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand)
        env = j001.J001CPU(n, cfg, str(xml), topo, table, cmd, mdp, eval_mode=True, randomize=False)
    rise.force(env, torch.arange(n), seed=seed)
    start = env.state()[0].clone()
    wheels = set(topo.wheel_body_ids)
    hist = env.observe().unsqueeze(1).repeat(1, pi.hist, 1)
    stable = np.zeros((n, steps), dtype=bool)
    failed = np.zeros_like(stable)
    positions = np.zeros((n, steps, 3))
    for t in range(steps):
        hist = torch.cat((hist[:, 1:], env.observe().unsqueeze(1)), 1)
        a = pi(hist, cmd.goal(env.f, frames))
        out = env.step_core(a.nan_to_num())
        p, R, v, w = env.state()[:4]
        positions[:, t] = p.numpy()
        failed[:, t] = (out["term"] | ~torch.isfinite(out["s1"]).all(1) | ~torch.isfinite(a).all(1)).numpy()
        ok = (R[:, 2, 2] >= np.cos(np.deg2rad(10))) & (v[:, 2].abs() <= 0.2)
        ok &= ((p[:, 2] - table.z_stand).abs() <= 0.05) & (w[:, :2].norm(dim=-1) <= 0.5)
        stable[:, t] = ok.numpy() & np.array([_wheels_only(model, d, wheels) for d in env.datas])
    rows = []
    for i, pos in enumerate(positions):
        fail = np.flatnonzero(failed[i])
        end = int(fail[0]) if len(fail) else steps
        first = _first_hold(stable[i, :end], 50)
        displacement = np.linalg.norm(pos[:end, :2] - start[i, :2].numpy(), axis=1)
        rows.append(
            dict(
                mode=MODES[i % 4],
                initial_m=float(start[i, 2]),
                passed=first is not None and end == steps and bool(stable[i, -50:].all()),
                first_stable_s=None if first is None else (first + 50) / 100,
                failure_s=None if end == steps else (end + 1) / 100,
                max_height_m=float(pos[:end, 2].max(initial=0)),
                excursion_m=float(displacement.max(initial=0)),
            )
        )
    summary = {mode: sum(r["passed"] for r in rows if r["mode"] == mode) for mode in MODES}
    summary.update(cases=n, passed=sum(summary.values()), failures=sum(r["failure_s"] is not None for r in rows))
    return dict(ckpt=str(ckpt), seed=seed, holdout=holdout, summary=summary, scenarios=rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    parser.add_argument("--holdout", action="store_true")
    args = parser.parse_args()
    torch.set_num_threads(1)
    report = evaluate(args.ckpt, args.holdout)
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps(report["summary"]))


if __name__ == "__main__":
    main()
