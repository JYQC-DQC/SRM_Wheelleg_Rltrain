"""Deterministic J001 flat-ground drift from rest and after commanded braking."""

import argparse
import json
from importlib import import_module
from pathlib import Path

import mujoco
import torch

from . import j001, reference


@torch.inference_mode()
def evaluate(ckpt: Path) -> dict:
    # Same policy loading and physics as RapidWM eval.py. No terrain under the vehicle except a level plane.
    ev = import_module(f"{reference.PACKAGE}.eval")
    trainer = import_module(f"{reference.PACKAGE}.train")
    ev.POLICY_ARCHS["h7"] = reference.SETTINGS["h7"]
    j001.install(trainer, ev)
    pi, robot, saved = ev.load_policy_bundle(str(ckpt))
    if robot.id not in j001.asset.MODELS or saved["policy_meta"]["cmd_dim"] != 5:
        raise ValueError("Expected a J001 all-in-one checkpoint")
    frames = saved["policy_meta"]["goal_frames"]
    hz = round(1 / robot.sim.control_dt)
    xml = ev.compile_robot_xml(robot)
    model = mujoco.MjModel.from_xml_path(xml)
    topo = ev.RobotTopology.from_mj_model(model, robot)
    table = ev.calibrate_reset_table(model, robot, topo)
    nominal = table.z_stand
    cases = [
        ("flat_stand", nominal, 0, 0, "constant"),
        ("low", 0.16, 0, 0, "constant"),
        ("high", 0.28, 0, 0, "constant"),
    ]
    for mode in ("preview", "causal"):
        for name, vx, wz in (("forward", 2, 0), ("reverse", -2, 0), ("spin_ccw", 0, 10), ("spin_cw", 0, -10)):
            cases.append((f"{name}_{mode}", nominal, vx, wz, mode))
    count, steps = len(cases), 17 * hz
    clips = torch.zeros(count, steps + 1 + frames, 5)
    # Action at frame f follows cmd[f+1]. Issue exactly 2 s of nonzero commands before the first zero target.
    for i, (_, h, vx, wz, _) in enumerate(cases):
        clips[i, :, 3] = h
        clips[i, : 2 * hz + 1, 0] = vx
        clips[i, : 2 * hz + 1, 2] = wz
    cmd = ev.CommandLib(clips.flatten(0, 1), [clips.shape[1]] * count)
    task = reference.reference_task("all_in_one_blind")
    fk = ev.DiffFK.from_mj_model(model, topo, device="cpu")
    mdp = ev.UniversalMDP(robot, task, topo, fk, cmd, table.q_default_leg, nominal)
    env = j001.J001CPU(count, robot, xml, topo, table, cmd, mdp, eval_mode=True, randomize=False)
    history = env.observe().unsqueeze(1).repeat(1, pi.hist, 1)
    causal = torch.tensor([mode == "causal" for *_, mode in cases])
    trace = torch.zeros(steps + 1, count, 6)
    trace[0, :, :3] = env.state()[0]
    failures = torch.zeros(steps, count, dtype=torch.bool)
    for t in range(steps):
        history = torch.cat((history[:, 1:], env.observe().unsqueeze(1)), 1)
        goal = cmd.goal(env.f, frames)
        goal[causal] = clips[causal, t + 1].repeat(1, frames)
        a = pi(history, goal)
        out = env.step(a)
        state = out["s1"]
        failures[t] = out["term"] | ~torch.isfinite(state).all(1) | ~torch.isfinite(a).all(1)
        # RapidWM flatten_state stores root xyz, quaternion, world linear velocity and world angular velocity.
        trace[t + 1] = state[:, [0, 1, 2, 7, 8, 12]]

    rows = []
    for i, (name, h, vx, wz, mode) in enumerate(cases):
        start = 2 * hz if vx or wz else 0
        row = dict(name=name, height_cmd_m=h, lead_vx_m_s=vx, lead_wz_rad_s=wz, goal_mode=mode)
        if not failures[:start, i].any():
            row["at_stop_vx_world_m_s"] = float(trace[start, i, 3])
            row["at_stop_wz_world_rad_s"] = float(trace[start, i, 5])
        for duration in (5, 15):
            end = start + duration * hz
            stats = row[f"{duration}s"] = {"fell": bool(failures[:end, i].any())}
            if stats["fell"]:
                stats["first_failure_from_reset_s"] = (int(failures[:end, i].nonzero()[0, 0]) + 1) / hz
                continue
            xy = trace[start : end + 1, i, :2]
            drift = (xy - xy[0]).norm(dim=1)
            tail = trace[end - hz + 1 : end + 1, i]
            stats.update(
                net_drift_m=float(drift[-1]),
                peak_drift_m=float(drift.max()),
                post_1s_peak_drift_m=float((xy[hz:] - xy[hz]).norm(dim=1).max()),
                tail_speed_m_s=float(tail[:, 3:5].norm(dim=1).mean()),
                tail_abs_wz_rad_s=float(tail[:, 5].abs().mean()),
                tail_height_m=float(tail[:, 2].mean()),
            )
        rows.append(row)
    return dict(
        ckpt=str(ckpt),
        iteration=saved["iteration"],
        policy_hz=hz,
        hist=pi.hist,
        goal_frames=frames,
        initial_height_m=nominal,
        scenarios=rows,
        metric_notes=[
            "All scenarios start from the same nominal pose. Static holds start at reset.",
            "Braking holds start immediately after 2 s of motion commands. Causal repeats the next issued command.",
            "Net and peak drift use world XY relative to hold start. post_1s re-anchors after 1 s of settling.",
            "Tail metrics average the final second. A fall or numerical failure excludes the affected hold.",
        ],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    report = evaluate(args.ckpt)
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps(report["scenarios"][0]))


if __name__ == "__main__":
    main()
