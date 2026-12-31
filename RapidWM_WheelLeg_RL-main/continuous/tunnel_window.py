"""Measure contiguous manual jump windows with the solid Sim2Sim beam and the original pass rule."""

import argparse
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import numpy as np
import torch

from shu_train.world_model import j001, reference, tunnel_eval

from . import guide, refine, tracking_probe
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE

HZ = 100
STEPS = 400


def bands(values, stride):
    """Widths are endpoint differences. A single successful sample has zero measured width."""
    groups = []
    for x in sorted(set(values)):
        if not groups or x - groups[-1][1] != stride:
            groups.append([x, x])
        else:
            groups[-1][1] = x
    return sorted(groups, key=lambda pair: pair[0] - pair[1])


def scenes(speed, profile, seed):
    out = [dict(start_m=3.0, lateral_m=0.0, yaw_rad=0.0, height_m=None, noise=0.0, speed=speed)]
    if profile != "nominal":
        rng = np.random.default_rng(seed)
        count = {"pilot": 3, "confirm": 9}[profile]
        for i in range(count):
            out.append(
                dict(
                    start_m=float(rng.uniform(2.65, 4.05)),
                    lateral_m=float(rng.uniform(-0.04, 0.04)),
                    yaw_rad=float(rng.uniform(-0.024, 0.024)),
                    height_m=float(rng.uniform(0.204, 0.244)),
                    noise=(0.0, 0.20, 0.4)[i % 3],
                    speed=speed,
                )
            )
    return out


def accepted(row):
    touch = row["first_touch"]
    return bool(
        row["over_beam"]
        and touch
        and touch["wheels_only"]
        and touch["rear_x_m"] > 0.35
        and row["settled_s"] is not None
        and not (row["beam_hit"] or row["rail_hit"] or row["fell"])
    )


def summarize(rows, stride, unit):
    table = {}
    for r in rows:
        table.setdefault(r["button"], []).append(r)
    counts = {k: sum(r["passed"] for r in group) for k, group in sorted(table.items())}
    n = len(next(iter(table.values())))
    if not all(len(g) == n for g in table.values()):
        raise ValueError("Incomplete button sweep")
    out = dict(
        unit=unit,
        stride=stride,
        trials_per_point=n,
        passed=counts,
        all_pass=bands([k for k, c in counts.items() if c == n], stride),
        nine_in_ten=bands([k for k, c in counts.items() if 10 * c >= 9 * n], stride),
    )
    if out["all_pass"]:
        lo, hi = out["all_pass"][0]
        ok = [r for r in rows if lo <= r["button"] <= hi]
        out["width"] = hi - lo
        out["middle"] = lo + ((hi - lo) // (2 * stride)) * stride
        out["distance_m"] = [round(f(r["distance_at_press_m"] for r in ok), 4) for f in (min, max)]
        out["launch_ms"] = [round(1000 * f(r["takeoff_s"] - r["press_s"] for r in ok)) for f in (min, max)]
        out["min_landing_margin_m"] = round(min(r["first_touch"]["rear_x_m"] - 0.35 for r in ok), 4)
        out["max_tilt_deg"] = round(max(r["tilt_deg"] for r in ok), 3)
    return out


class OrtActor:
    def __init__(self, name):
        import onnxruntime as ort

        folder = ROOT / "exports" / name
        report = json.loads((folder / "export_parity.json").read_text())
        if (report["model"], report["ckpt"], report["guide_rule"]) != (name, str(refine.source(name)), guide.RULE):
            raise ValueError("Unverified ONNX actor")
        opt = ort.SessionOptions()
        opt.intra_op_num_threads = opt.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(folder / "policy.onnx"), sess_options=opt, providers=["CPUExecutionProvider"]
        )

    def __call__(self, h, g):
        preds = [
            self.session.run(None, dict(obs_hist_flat=obs.reshape(1, -1), goal=goal[None]))[0]
            for obs, goal in zip(h.numpy(), g.numpy(), strict=True)
        ]
        return torch.from_numpy(np.concatenate(preds))


def simulation(ev, cfg, rows):
    n = len(rows)
    with TemporaryDirectory() as td:
        scene = Path(td) / "tunnel.xml"
        tunnel_eval._scene(ev.compile_robot_xml(cfg), scene)
        # A separate MuJoCo model is needed for each drive's friction history.
        # Strip purely visual meshes before making copies. All collision shapes remain.
        tree = ET.parse(scene)
        tree.find("compiler").set("discardvisual", "true")
        tree.write(scene, encoding="utf8")
        model = mujoco.MjModel.from_xml_path(str(scene))
        topo = ev.RobotTopology.from_mj_model(model, cfg)
        table = j001.asset.make_reset_table(model, cfg, topo)
        h = table.z_stand
        jump = cfg.resolved_jump(h, topo.chassis_bottom_offset)
        if abs(jump["peak_range"][1] - 0.71) > 1e-5:
            raise ValueError("Unexpected high jump")
        clips = torch.zeros(n, STEPS + 6, 5)
        block = torch.zeros(n, STEPS + 6, 2)
        for i, case in enumerate(rows):
            h0 = case["height_m"] or h
            clips[i, :, 0] = case["speed"]
            clips[i, :, 3] = h0
            pulse = torch.zeros(60, 5)
            ticks = reference.command.inject_jump_pulse(
                pulse, 0, h0, 0.71, h_crouch=jump["h_crouch"], h_land=jump["h_land"], air_steps=jump["air_steps"]
            )
            block[i, :, 0] = h0
            block[i, : ticks * 2] = pulse[:ticks, 3:].repeat_interleave(2, dim=0)
        cmd = j001.OnlineCommands(clips.flatten(0, 1), [clips.shape[1]] * n)
        fk = ev.DiffFK.from_mj_model(model, topo, device="cpu")
        mdp = ev.UniversalMDP(cfg, reference.reference_task("all_in_one_blind"), topo, fk, cmd, table.q_default_leg, h)
        spawns = [(-c["start_m"], c["lateral_m"], c["yaw_rad"]) for c in rows]
        env = tunnel_eval.TunnelCPU(
            n, cfg, str(scene), topo, table, cmd, mdp, eval_mode=True, randomize=False, eval_spawns=spawns
        )
    return env, clips[:, 0, :].clone(), block


@torch.inference_mode()
def evaluate(ev, pi, cfg, scenarios, points, unit, seed):
    # The virtual operator chooses the button edge. Distance never enters actor observations or goals.
    rows = [dict(case, button=k, scene=i) for i, case in enumerate(scenarios) for k in points]
    n = len(rows)
    env, base, pulse = simulation(ev, cfg, rows)
    for r, case in zip(env.records, rows, strict=True):
        r.update(case, press_s=STEPS / HZ + 1)
    history = env.observe()[:, None].repeat(1, 8, 1)
    eps = torch.stack(
        [
            2 * torch.rand((STEPS, 22), generator=torch.Generator().manual_seed(seed + i)) - 1
            for i in range(len(scenarios))
        ],
        1,
    )
    noise = torch.tensor([r["noise"] for r in rows])[:, None]
    thresholds = torch.tensor([r["button"] for r in rows])
    press = torch.full((n,), STEPS + 1)
    tilt = torch.zeros(n)
    guide_max = torch.zeros(n)
    frames = torch.arange(5)
    ids = torch.arange(n)
    for t in range(STEPS):
        o = env.observe()
        # Pair the same observation disturbances across the timing variants of one approach.
        if noise.any():
            o = o + noise * eps[t].repeat_interleave(len(points), 0) * env.mdp.obs_noise
        history = torch.cat((history[:, 1:], o[:, None]), 1)
        x = env.state()[0][:, 0]
        trigger = (thresholds == t) if unit == "tick" else (-x * 100 <= thresholds)
        now = (press > STEPS) & trigger
        press[now] = t
        for i in now.nonzero().flatten().tolist():
            env.records[i]["press_s"] = t / HZ
            env.records[i]["speed_at_press"] = float(env.datas[i].qvel[0])
        goal = base[:, None, :].expand(-1, 5, -1).clone()
        active = press <= t
        offsets = (t - press[active])[:, None] + frames
        goal[active, :, 3:] = pulse[ids[active, None], offsets]
        act = pi(history, goal.flatten(1))
        out = env.step_core(act.nan_to_num())
        failed = out["term"] | ~torch.isfinite(out["s1"]).all(1) | ~torch.isfinite(act).all(1)
        angle = env.state()[1][:, 2, 2].clamp(-1, 1).acos().rad2deg()
        torch.maximum(tilt, torch.where(active, angle, 0.0), out=tilt)
        torch.maximum(guide_max, env.guide_force, out=guide_max)
        for i in failed.nonzero().flatten().tolist():
            env.records[i]["fell"] = True
    for i, r in enumerate(env.records):
        r.update(tilt_deg=float(tilt[i]), guide_peak_n=float(guide_max[i]), passed=accepted(r))
    return env.records


def run(a):
    guide.install()
    src = refine.source(a.name)
    ev, pi, cfg, _ = tracking_probe.load(src)
    if a.onnx:
        pi = OrtActor(a.name)
    if not 0 < a.speed <= cfg.commands.vx_range[1]:
        raise ValueError("Use an in-range approach speed")
    mode = "onnx" if a.onnx else "torch"
    unit = "tick" if a.ticks else "cm"
    start, end, step = a.ticks or a.cm
    if not 0 < start <= end or step <= 0 or (unit == "tick" and end >= STEPS - 105):
        raise ValueError("Check button sampling range")
    points = list(range(start, end + 1, step))
    cases = scenes(a.speed, a.profile, a.seed)
    rows = []
    for i in range(0, len(cases), a.batch):
        if (ROOT / "STOP").exists():
            return
        result = evaluate(ev, pi, cfg, cases[i : i + a.batch], points, unit, a.seed + i)
        for r in result:
            r["scene"] += i
        rows.extend(result)
    summary = summarize(rows, step, unit)
    doc = dict(
        name=a.name,
        ckpt=str(src),
        mode=mode,
        seed=a.seed,
        profile=a.profile,
        beam_top_m=0.30,
        beam_bottom_m=0.28,
        speed=a.speed,
        guide_rule=guide.RULE,
        summary=summary,
        rows=rows,
    )
    dest = PROBE / f"beam_{a.name}_{mode}_{a.profile}_{a.seed}_{a.speed:g}_{unit}_{start}_{end}_{step}.json"
    tmp = dest.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, allow_nan=False, indent=2))
    tmp.replace(dest)
    print(a.name, mode, a.speed, unit, {k: v for k, v in summary.items() if k != "passed"}, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--name", required=True)
    p.add_argument("--speed", type=float, default=2.5)
    p.add_argument("--profile", choices=["nominal", "pilot", "confirm"], default="nominal")
    p.add_argument("--seed", type=int, default=641521)
    p.add_argument("--onnx", action="store_true")
    p.add_argument("--batch", type=int, default=2)
    grid = p.add_mutually_exclusive_group()
    grid.add_argument("--ticks", type=int, nargs=3, metavar=("FIRST", "LAST", "STEP"))
    grid.add_argument("--cm", type=int, nargs=3, default=[70, 150, 4], metavar=("FIRST", "LAST", "STEP"))
    a = p.parse_args()
    if a.batch < 1 or not math.isfinite(a.speed) or not V5.is_dir() or (ROOT / "STOP").exists():
        p.error("Requires the active L40 workspace and a valid sweep")
    torch.set_num_threads(1)
    run(a)
