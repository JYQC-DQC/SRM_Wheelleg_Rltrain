"""Operator-like continuation tests. Record original failure, never credit it as a clean pass."""

import argparse
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import numpy as np
import torch

from shu_train.world_model import j001, reference, rise

from . import guide, lip
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE, load

HZ = 100
DURATION = 850
KINDS = ("release", "impact", "descent")


def scenarios(seed: int):
    rng = np.random.default_rng(seed)
    rows = []
    for speed in (1.2, -1.2, 2.1, -2.1):
        for pose in range(4):
            rows.append(dict(kind="release", pose=pose, vx=speed, h=0.2225, spawn=(-20.0, 0.0, 0.0)))
    for sgn in (1, -1):
        for height in (0.14, 0.20, 0.26):
            for speed in (1.8, 2.55):
                start = -float(rng.uniform(1.6, 2.4))
                rows.append(
                    dict(
                        kind="impact",
                        vx=sgn * speed,
                        h=0.2225,
                        curb=height,
                        spawn=(start, -70 - 25 * height, 0.0 if sgn > 0 else math.pi),
                    )
                )
        for speed in (1.0, 1.25, 1.5, 1.8):
            for h in (0.24, 0.29):
                x = lip._LIP.end + float(rng.uniform(1.0, 1.65))
                yaw = (math.pi if sgn > 0 else 0.0) + float(rng.uniform(-0.045, 0.045))
                rows.append(dict(kind="descent", vx=sgn * speed, h=h, spawn=(x, lip._LIP.y, yaw)))
    return rows


def course():
    old = lip.stairs.COURSES
    try:
        lip.stairs.COURSES = (lip._LIP,)
        boxes = lip.stairs.boxes()
    finally:
        lip.stairs.COURSES = old
    geo = lip.stairs.geo
    for h in (0.14, 0.20, 0.26):
        boxes += (geo.StepPlateau(f"curb_{round(100 * h)}", 0.075, -70 - 25 * h, 0.075, 1.20, h, "0.53 0.32 0.22 1"),)
    return boxes


def setup(ev, cfg, rows, steps):
    model = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(model, cfg)
    table = j001.asset.make_reset_table(model, cfg, topo)
    geo = lip.stairs.geo
    boxes = course()
    terrain = geo.ArenaTerrain(boxes, "cpu", probe_offsets=geo._ALL_PROBES_9, terrain_mode="all")
    path = ev.compile_robot_xml(cfg, extra_worldbody_xml=geo.plateaus_to_xml_snippet(boxes), extra_tag="carry_v1")
    clips = torch.zeros(len(rows), steps + 6, 5)
    for clip, row in zip(clips, rows, strict=True):
        clip[:, 0] = row["vx"]
        clip[:, 3] = row["h"]
        # Back away from the obstacle after the attempt. Other trials keep the stick held.
        if row["kind"] == "impact":
            clip[241:291, 0] = 0
            clip[291:, 0] = -math.copysign(1.1, row["vx"])
    cmd = j001.OnlineCommands(clips.flatten(0, 1), [clips.shape[1]] * len(rows))
    fk = ev.DiffFK.from_mj_model(model, topo, device="cpu")
    task = reference.reference_task("all_in_one_blind")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand, terrain=terrain)

    class Stress(j001.J001CPU):
        stair_contact = True

    with TemporaryDirectory() as td:
        tree = ET.parse(path)
        tree.find("compiler").set("discardvisual", "true")
        xml = Path(td) / "continue.xml"
        tree.write(xml, encoding="utf8")
        env = Stress(
            len(rows),
            cfg,
            str(xml),
            topo,
            table,
            cmd,
            mdp,
            eval_mode=True,
            randomize=False,
            terrain=terrain,
            eval_spawns=[r["spawn"] for r in rows],
        )
    return env


def first_window(mask, n):
    if len(mask) < n:
        return None
    runs = np.flatnonzero(np.lib.stride_tricks.sliding_window_view(mask, n).all(-1))
    return int(runs[0]) if len(runs) else None


def score(row, s, obs, cmd, extra):
    # qpos references the root, so compare height against actual wheel centres in world coordinates.
    t, contact, wheel_z, wheels, other, warn, tilt, vx = extra.T
    t = t.astype(bool)
    move = np.linalg.norm(np.diff(s[:, :2], axis=0, prepend=s[:1, :2]), axis=1)
    gap = s[:, 2] - wheel_z + 0.06
    supported = (contact > 3) & (wheels > 0)
    # A pitched chassis can lean on a guide even at 15 cm clearance. Do not let a
    # clearance threshold hide this, or count only rolling while ignoring wheelspin.
    folded = supported & ((gap < 0.12) | (tilt > 18) | (gap < cmd[:, 3] - 0.045))
    sliding = supported & (np.abs(vx) > 0.08)
    spinning = supported & (np.abs(obs[:, 8:10]).mean(axis=1) > 8)
    start = 0
    if row["kind"] != "release":
        first = first_window(folded, 10)
        start = first if first is not None else 0
    else:
        first = 0
    upright = (gap >= np.maximum(0.14, cmd[:, 3] - 0.045)) & (tilt < 15) & (contact <= 3) & (other <= 3) & (wheels == 2)
    regained = first_window(upright[start:], 30) if first is not None else None
    target = np.abs(cmd[:, 0]) > 0.3
    driving = upright & target & (abs(vx - cmd[:, 0]) < np.maximum(0.3, 0.25 * np.abs(cmd[:, 0])))
    if row["kind"] == "impact":
        start = max(start, 290)
    clean = first_window(driving[start:], 35)
    last = float(driving[-100:].mean())
    terminal = np.flatnonzero(t)
    can_drive = clean is not None and last >= 0.8 and not warn.any()
    return dict(
        **row,
        initial_failure_s=(int(terminal[0]) + 1) / HZ if len(terminal) else None,
        folded=first is not None,
        tilt_peak_deg=float(tilt.max()),
        inverted=bool((tilt > 90).any()),
        contact_s=float((contact > 3).sum() / HZ),
        crawl_s=float(sliding.sum() / HZ),
        crawl_m=float(move[sliding].sum()),
        wheelspin_supported_s=float(spinning.sum() / HZ),
        guide_travel_tail_m=float(move[-100:][sliding[-100:]].sum()),
        sustained_support=first_window(supported, 40) is not None,
        last_folded_s=float(folded[-100:].sum() / HZ),
        lifted_after_s=regained / HZ if regained is not None else None,
        driving_after_s=clean / HZ if clean is not None else None,
        driving_at_end=last,
        resumed=bool(can_drive),
        warnings=bool(warn.any()),
        min_gap=float(gap.min()),
        final_gap_m=float(gap[-100:].mean()),
        final_vx_m_s=float(vx[-100:].mean()),
        final_pitch_deg=float(np.degrees(np.arcsin(np.clip(obs[-100:, 13], -1, 1))).mean()),
    )


def summary(records):
    out = {}
    for kind in KINDS:
        rows = [r for r in records if r["kind"] == kind]
        if not rows:
            continue
        folded = [r for r in rows if r["folded"]]
        out[kind] = dict(
            cases=len(rows),
            original_failure=sum(r["initial_failure_s"] is not None for r in rows),
            inverted=sum(r["inverted"] for r in rows),
            resumed=sum(r["resumed"] for r in rows),
            folded=len(folded),
            resumed_from_fold=sum(r["resumed"] for r in folded),
            crawl_1s=sum(r["crawl_s"] >= 1 for r in rows),
            sustained_support=sum(r["sustained_support"] for r in rows),
            wheelspin_1s=sum(r["wheelspin_supported_s"] >= 1 for r in rows),
            crawl_m=round(sum(r["crawl_m"] for r in rows), 3),
            worst_crawl_m=round(max(r["crawl_m"] for r in rows), 3),
        )
    return out


@torch.inference_mode()
def run(ckpt, seed, out, keep=False, kinds=KINDS):
    guide.install()
    ev, pi, cfg, _ = load(ckpt)
    rows = [r for r in scenarios(seed) if r["kind"] in kinds]
    env = setup(ev, cfg, rows, DURATION)
    if "release" in kinds:
        rise.force(env, torch.tensor([i if r["kind"] == "release" else -1 for i, r in enumerate(rows)]), seed=seed)
    hist = env.observe()[:, None].repeat(1, pi.hist, 1)
    data = {k: [] for k in ("s", "s1", "a", "a_prev", "obs", "goal", "extra", "xi")}
    m = env.base_m
    wheel = set(env.topo.wheel_body_ids)
    for _ in range(DURATION):
        obs = env.observe()
        hist = torch.cat((hist[:, 1:], obs[:, None]), 1)
        goal = env.cmd.goal(env.f, 5)
        act = pi(hist, goal)
        if not torch.isfinite(act).all():
            raise FloatingPointError("Invalid action")
        # step_core records the real terminal mask but never respawns, unlike the collector.
        step = env.step_core(act)
        p, R, v = env.state()[:3]
        heading = R[:, :2, 0]
        vx = (v[:, :2] * heading).sum(1) / heading.norm(dim=1).clamp_min(1e-5)
        tilt = R[:, 2, 2].clamp(-1, 1).acos().rad2deg()
        measured = []
        for d in env.datas:
            contacts = set()
            for c in d.contact:
                a, b = m.geom_bodyid[c.geom]
                if c.dist <= 0 and (a == 0 or b == 0):
                    contacts.add(a + b)
            measured.append([d.xpos[list(wheel), 2].mean(), len(contacts & wheel), bool(d.warning.number.any())])
        z, n, warn = torch.tensor(measured, dtype=torch.float32).T
        extra = torch.stack((step["term"], env.guide_force, z, n, env.stair_force, warn, tilt, vx), 1)
        step.update(obs=obs, goal=goal, extra=extra)
        for key, values in data.items():
            values.append(step[key].clone())
    traces = {k: torch.stack(values, 1) for k, values in data.items()}
    records = [score(r, *(traces[k][i].numpy() for k in ("s1", "obs", "goal", "extra"))) for i, r in enumerate(rows)]
    out.parent.mkdir(exist_ok=True, parents=True)
    result = dict(ckpt=str(ckpt), seed=seed, guide_rule=guide.RULE, summary=summary(records), scenarios=records)
    if keep:
        torch.save(traces, out.with_suffix(".pt"))
    out.write_text(json.dumps(result, allow_nan=False, indent=2))
    print(json.dumps(result["summary"]), flush=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--seed", type=int, default=481793)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--kinds", nargs="+", choices=KINDS, default=KINDS)
    args = parser.parse_args()
    torch.set_num_threads(1)
    if not V5.is_dir():
        raise SystemExit("Cloud only")
    scores = json.loads((ROOT / "scores.json").read_text())
    out = PROBE / f"continue_{args.name}_{args.seed}.json"
    run(Path(scores[args.name]["path"]), args.seed, out, args.keep, args.kinds)
