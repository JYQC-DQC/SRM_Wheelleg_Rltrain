"""Cloud CPU holdout for 1129 rough and grid driving, checked separately from the weighted score."""

import argparse
import json
from importlib import import_module
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import torch

from shu_train.world_model import j001, reference

from . import guide

ROWS = (0, 8, 16)
SPEEDS = (1.0, -1.0, 1.8, -1.8)
HZ, STEPS = 100, 750
BRAKE_M = 4.8  # Beyond the outer grid bars, leaving 1.2 m to stop on a 12 m tile.
rot = import_module(f"{reference.PACKAGE}.rotations")


def _cases(atlas) -> list[dict]:
    cases = []
    for kind, xy, z in (("rough", atlas.rough_xy, atlas.rough_z), ("grid", atlas.grid_xy, [0.0] * len(ROWS))):
        for row, (x, y), h in zip(ROWS, xy, z, strict=True):
            for vx in SPEEDS:
                cases.append(
                    dict(terrain=kind, row=row, spawn=(float(x), float(y), 0.0), floor_m=float(h), vx_cmd_m_s=vx)
                )
    return cases


def _report(cases: list[dict], trace: torch.Tensor, failed: torch.Tensor, commanded: torch.Tensor) -> dict:
    # State at the end of each 10 ms action. Stop tracking errors at the first termination.
    rotation = rot.quat_to_mat(trace[..., 3:7])
    vx = (rot.yaw_mat(rotation)[..., 0] * trace[..., 7:10]).sum(-1)
    tilt = torch.rad2deg(torch.acos(rotation[..., 2, 2].clamp(-1, 1)))
    rows = []
    for i, case in enumerate(cases):
        stop = failed[:, i].nonzero().flatten()
        end = int(stop[0]) if stop.numel() else len(trace)
        fell = end < len(trace)
        state = trace[:end, i]
        x0, y0, _ = case["spawn"]
        progress = (state[:, 0] - x0) * (1 if case["vx_cmd_m_s"] > 0 else -1)
        lateral = (state[:, 1] - y0).abs()
        run = int((commanded[:end, i] != 0).sum())
        tail = state[-20:]
        settled = (
            not fell
            and end - run >= 20
            and bool((tail[:, 7:9].norm(dim=1) < 0.10).all())
            and bool((tail[:, 9].abs() < 0.25).all())
            and bool((tilt[end - 20 : end, i] <= 15).all())
        )
        left_lane = bool(((progress.abs() >= 6) | (lateral > 1.0)).any())
        passed = settled and not left_lane and bool((progress[-20:] >= BRAKE_M).all())
        rows.append(
            dict(
                **case,
                passed=passed,
                fell=fell,
                failure_s=(end + 1) / HZ if fell else None,
                left_lane=left_lane,
                brake_s=run / HZ if run < end else None,
                settled=settled,
                final_progress_m=float(progress[-1]) if end else None,
                lateral_max_m=float(lateral.max()) if end else None,
                vx_mae_m_s=float((vx[:run, i] - commanded[:run, i]).abs().mean()) if run else None,
                tilt_p95_deg=float(torch.quantile(tilt[:end, i], 0.95)) if end else None,
            )
        )
    summary = {}
    for kind in ("", "rough", "grid"):
        subset = [r for r in rows if not kind or r["terrain"] == kind]
        prefix = kind + "_" if kind else ""
        summary[prefix + "cases"] = len(subset)
        summary[prefix + "passed"] = sum(r["passed"] for r in subset)
        summary[prefix + "falls"] = sum(r["fell"] for r in subset)
        for metric in ("vx_mae_m_s", "tilt_p95_deg"):
            values = [r[metric] for r in subset if r[metric] is not None]
            summary[prefix + metric] = mean(values) if values else None
    return dict(summary=summary, scenarios=rows)


@torch.inference_mode()
def evaluate(ckpt: Path) -> dict:
    from .mixed import EVAL_SEED, arena

    guide.install()
    ev = import_module(f"{reference.PACKAGE}.eval")
    ev.POLICY_ARCHS["h7"] = reference.SETTINGS["h7"]
    j001.cpu.prepare_mj_model = j001.prepare
    ev.robot_config_from_dict = j001.asset.checkpoint_robot
    pi, cfg, saved = ev.load_policy_bundle(str(ckpt))
    if cfg.id != "shu_j001_1129" or cfg.sim.control_dt != 1 / HZ or cfg.sim.decimation != 5:
        raise ValueError("Expected fixed-gimbal 1129 at 500/100 Hz")
    frames = saved["policy_meta"]["goal_frames"]
    flat = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(flat, cfg)
    table = j001.asset.make_reset_table(flat, cfg, topo)
    terrain, path = arena(cfg, topo, table, device="cpu", seed=EVAL_SEED, rows=ROWS)
    cases = _cases(terrain.atlas)
    n = len(cases)
    speed = torch.tensor([case["vx_cmd_m_s"] for case in cases])
    center = torch.tensor([case["spawn"][0] for case in cases])
    floor = torch.tensor([case["floor_m"] for case in cases])
    clips = torch.zeros(n, STEPS + 1 + frames, 5)
    clips[:, :, 3] = table.z_stand
    cmd = j001.OnlineCommands(clips.flatten(0, 1), [clips.shape[1]] * n)
    fk = ev.DiffFK.from_mj_model(flat, topo, device="cpu")
    task = reference.reference_task("all_in_one_blind")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand, terrain=terrain)

    class MixedCPU(j001.J001CPU):
        stair_contact = False

        def _sample_reset_batch(self, frames=None):
            batch = super()._sample_reset_batch(frames)
            # Use the highest central surface under either wheel, not the height at the root alone.
            batch[2][:, 2] = table.z_stand + floor
            return batch

    with TemporaryDirectory() as temp:
        tree = ET.parse(path)
        tree.find("compiler").set("discardvisual", "true")
        xml = Path(temp) / "mixed.xml"
        tree.write(xml, encoding="utf-8")
        env = MixedCPU(
            n,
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
    trace = torch.empty(STEPS, n, 13)
    failed = torch.empty(STEPS, n, dtype=torch.bool)
    commanded = torch.empty(STEPS, n)
    braking = torch.zeros(n, dtype=torch.bool)
    for t in range(STEPS):
        # Brake only after the measured crossing. No future command edge goes to the policy.
        commanded[t] = torch.where(braking, 0.0, speed)
        cmd.cmd[env.f + 1, 0] = commanded[t]
        history = torch.cat((history[:, 1:], env.observe().unsqueeze(1)), 1)
        action = pi(history, cmd.goal(env.f, frames))
        out = env.step_core(action.nan_to_num())
        failed[t] = out["term"] | ~torch.isfinite(action).all(1) | ~torch.isfinite(out["s1"]).all(1)
        trace[t] = out["s1"][:, :13]
        braking |= (trace[t, :, 0] - center) * speed.sign() >= BRAKE_M
    return dict(
        ckpt=str(ckpt),
        suite="mixed_holdout",
        seed=EVAL_SEED,
        duration_s=STEPS / HZ,
        height_cmd_m=table.z_stand,
        brake_at_m=BRAKE_M,
        rule="Travel from center, stay on tile within 1 m lateral, no termination. Finish beyond brake line "
        "for 0.2 s with planar speed <0.1 m/s, |vz| <0.25 m/s and tilt <=15 deg.",
        guide_rule=guide.RULE,
        guide_summary=guide.summary(),
        **_report(cases, trace, failed, commanded),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    report = evaluate(args.ckpt)
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out_json.with_suffix(".partial")
    tmp.write_text(json.dumps(report, allow_nan=False, indent=2), encoding="utf-8")
    tmp.replace(args.out_json)
    print(json.dumps(report["summary"]))
