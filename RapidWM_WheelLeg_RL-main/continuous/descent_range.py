"""Blind speed-envelope exploration on six P1 lip steps. Confirm promising bands on independent CPU routes."""

import argparse
import json
import math
from contextlib import contextmanager
from importlib import import_module
from pathlib import Path
from statistics import mean

import numpy as np
import torch

from shu_train.world_model import reference, stair_eval, stairs

from . import guide, lip, refine
from .bootstrap import ROOT, V5
from .population import DEVICE, Rollouts, gpu_plant
from .tracking_probe import PROBE, load


def cases(speeds, heights, repeats, seed, directions=(1, -1)):
    rng = np.random.default_rng(seed)
    offsets = rng.uniform(0.88, 1.73, repeats)
    yaw = rng.uniform(-0.09, 0.09, repeats)
    template = {r["direction"]: r for r in lip._cases(False)}
    rows = []
    for sign in directions:
        direction = "down" if sign == 1 else "reverse"
        for h in heights:
            for speed in speeds:
                for i, (d, rot) in enumerate(zip(offsets, yaw, strict=True)):
                    spawn = (lip._LIP.end + float(d), lip._LIP.y, float(rot) + (math.pi if sign == 1 else 0))
                    rows.append(
                        dict(template[direction], vx_m_s=float(sign * speed), height_m=float(h), spawn=spawn, rep=i)
                    )
    return rows


def grouped(rows):
    groups = {}
    for r in rows:
        pair = (r["vx_m_s"], r["height_m"])
        groups.setdefault(pair, []).append(r)
    out = []
    for (vx, h), runs in groups.items():
        good = [r for r in runs if r["passed"] and r["peak_tilt_deg"] <= 40 and not r["gimbal"]]
        out.append(
            dict(
                vx=vx,
                h=h,
                cases=len(runs),
                passes=sum(r["passed"] for r in runs),
                safe_tilt=len(good),
                tilt_mean=mean(r["peak_tilt_deg"] for r in runs),
                mean_progress=mean(r["progress"] for r in runs),
                tilt_worst=max(r["peak_tilt_deg"] for r in runs),
                gimbal=sum(r["gimbal"] for r in runs),
                force_peak=max(r["peak_non_exempt_force_n"] for r in runs),
            )
        )
    return out


def lip_boxes():
    original = stairs.COURSES
    try:
        stairs.COURSES = (lip._LIP,)
        return stairs.boxes()
    finally:
        stairs.COURSES = original


class Flight(Rollouts):
    """Batched search on Warp. An upright, stable exit with only wheel support is required."""

    def __init__(self, ev, pi, cfg, rows, steps=800, nparams=1):
        self.rows = rows
        self.steps = steps
        self.lane_mask = torch.tensor([r.get("kind") != "flat" for r in rows], device=DEVICE)
        env = gpu_plant(ev, cfg, len(rows), steps, lip_boxes(), [r["spawn"] for r in rows])
        super().__init__(pi, env, nparams)
        self.goal.view(-1, 5, 5)[:, :, 0] = self.goal.new_tensor([r["vx_m_s"] for r in rows])[:, None]
        self.goal.view(-1, 5, 5)[:, :, 3] = self.goal.new_tensor([r["height_m"] for r in rows])[:, None]
        self.sums = torch.zeros((env.N, 9), device=DEVICE)
        self.travel = torch.zeros(env.N, device=DEVICE)
        self.extra = torch.zeros((env.N, 3), device=DEVICE)
        self.wheel_ids = list(env.topo.wheel_body_ids)
        self.xpos = env.wp.to_torch(env.wd.xpos)
        self.wheel_idx = torch.tensor(self.wheel_ids, device=DEVICE)
        m = env.mj_model
        # ID 0 = terrain, positive = left/right wheel, -2 = gimbal, -1 = all other robot parts.
        ids = np.full(m.ngeom, -1, dtype=np.int64)
        ids[m.geom_bodyid == 0] = 0
        for i, body in enumerate(self.wheel_ids):
            ids[m.geom_bodyid == body] = i + 1
        for i in range(m.ngeom):
            if m.geom(i).name.startswith("gimbal_envelope"):
                ids[i] = -2
        self.ids = torch.as_tensor(ids, device=DEVICE)
        self.contact = torch.zeros(env.N, 4, device=DEVICE)
        self.gimbal = torch.zeros_like(self.failed)
        self.left_lane = torch.zeros_like(self.failed)
        self.was_failed = torch.zeros_like(self.failed)
        self.support = torch.zeros(env.N, device=DEVICE)
        self.clear = torch.zeros_like(self.failed)
        self.rate = torch.zeros(env.N, device=DEVICE)

    def reset(self, params):
        super().reset(params)
        self.sums.zero_()
        self.extra.zero_()
        self.travel.zero_()
        self.gimbal.zero_()
        self.left_lane.zero_()
        self.was_failed.zero_()
        self.clear.zero_()
        self.support.zero_()
        self.rate.zero_()

    def policy(self, hist, goal):
        return self.pi(hist, goal)

    def measure(self, out, obs):
        env = self.env
        wheels = self.xpos[:, self.wheel_idx, :]
        rear = -wheels[:, :, 0].amax(1) - env.robot_cfg.wheel_radius
        side = (wheels[:, :, 1] - lip._LIP.y).abs().amax(1)
        progress = ((rear + lip._LIP.end) / (lip._LIP.end + 0.10)).clamp(0, 1)
        live = ~self.was_failed
        self.left_lane.logical_or_(live & self.lane_mask & (side > 1.8))
        self.failed.logical_or_(self.left_lane)
        p, R, v, w = env.state()[:4]
        tilt = R[:, 2, 2].clamp(-1, 1).acos().rad2deg()
        a, b = self.ids[env._con_geom.clamp(0, len(self.ids) - 1).long()].unbind(-1)
        world = env._con_wid.clamp(0, env.N - 1).long()
        body = a + b
        valid = ((a == 0) ^ (b == 0)) & (env._con_ar < env._nacon[0])
        ground = valid & (env._con_dist <= 0)
        hit = valid & (body == -2) & (env.force_buf[:, :3].norm(dim=1) > 3)
        self.contact.zero_().index_add_(
            0, world, torch.stack((ground & (body == 1), ground & (body == 2), ground & (body < 0), hit), 1).float()
        )
        left, right, other, gimbal = self.contact.unbind(1)
        self.gimbal.logical_or_(live & (gimbal > 0))
        grounded = (left > 0) & (right > 0) & (other == 0)
        stable = (rear > 0.10) & (tilt <= 15) & (v[:, 2].abs() < 0.25) & grounded & ~self.failed
        self.support.copy_(torch.where(stable, self.support + 1, 0.0))
        self.clear.logical_or_(self.support >= 15)
        self.travel.copy_(torch.where(live, rear, self.travel))
        peaks = torch.stack((progress, tilt, env.stair_force, env.stair_counter, side), 1)
        self.sums[:, :5].copy_(torch.maximum(self.sums[:, :5], peaks * live[:, None]))
        rates = torch.stack((live, live & (env.stair_force > 3), live & (tilt > 40), live & (env.guide_force > 3)), 1)
        self.sums[:, 5:].add_(rates)
        self.extra.add_(
            torch.stack((tilt.square(), w[:, :2].square().sum(1), (-v[:, 0] - self.goal[:, 0].abs()).square()), 1)
            * live[:, None]
        )
        self.rate.add_(live * (out["a"] - out["a_prev"]).square().mean(1))
        self.was_failed.copy_(self.failed)

    def passed(self):
        return self.clear & (self.travel > 0.1) & ~self.failed & (self.exceeded == 0)

    def run(self, params):
        self.reset(params)
        for _ in range(self.steps):
            self.runner()

    def report(self):
        sums = self.sums.nan_to_num().tolist()
        out = []
        for i, (case, values) in enumerate(zip(self.rows, sums, strict=True)):
            p, tilt, force, count, side, t, contact, rot, guide_ticks = values
            out.append(
                dict(
                    **case,
                    progress=p,
                    peak_tilt_deg=tilt,
                    peak_non_exempt_force_n=force,
                    peak_counter_s=count / 100,
                    peak_lateral_m=side,
                    duration_s=t / 100,
                    non_exempt_contact_s=contact / 100,
                    tilt_s=rot / 100,
                    guide_contact_s=guide_ticks / 100,
                    gimbal=bool(self.gimbal[i]),
                    passed=bool(self.passed()[i]),
                    fell=bool(self.failed[i]),
                    overflow=int(self.exceeded[i]),
                )
            )
        return out


@torch.no_grad()
def scan(ckpt, rows):
    ev, pi, cfg, _ = load(ckpt, DEVICE)
    env = Flight(ev, pi, cfg, rows)
    env.run(torch.zeros(len(rows), 1, device=DEVICE))
    return env.report()


@contextmanager
def deployment(name, ckpt):
    # The small cloud checkout of stair_eval predates its ONNX flag. Keep the
    # same calibration and CPU scoring, replacing only the loaded actor in this process.
    from .tunnel_window import OrtActor

    ev = import_module(f"{reference.PACKAGE}.eval")
    original = ev.load_policy_bundle
    exported = OrtActor(name)
    calls = 0

    def infer(hist, goal):
        nonlocal calls
        calls += 1
        return exported(hist, goal)

    def load_export(path, *args, **kwargs):
        if Path(path) != ckpt:
            raise ValueError("Mismatched export requested")
        model, cfg, saved = original(path, *args, **kwargs)
        model.forward = infer
        return model, cfg, saved

    try:
        ev.load_policy_bundle = load_export
        yield
        if calls != 800:
            raise RuntimeError(f"Only {calls} ONNX actions for an eight-second confirmation")
    finally:
        ev.load_policy_bundle = original


def confirm(ckpt, rows):
    old = stairs.COURSES, stairs.boxes, stair_eval._cases
    try:
        stairs.COURSES, stairs.boxes = lip._PHYSICAL, lip._BOXES
        stair_eval._cases = lambda *_: rows
        report = stair_eval.evaluate(ckpt, stair_contact=True, extended=True)
    finally:
        stairs.COURSES, stairs.boxes, stair_eval._cases = old
    return [dict(r, gimbal=r["gimbal_contact_s"] > 0) for r in report["scenarios"]]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--seed", type=int, default=471022)
    parser.add_argument("--repeats", type=int, default=6)
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument("--onnx", action="store_true", help="Use the exported single-row ONNX policy on the CPU plant")
    parser.add_argument("--directions", type=int, nargs="+", default=[1, -1], choices=(1, -1))
    parser.add_argument("--speeds", type=float, nargs="+", default=[i / 10 for i in range(6, 22)])
    parser.add_argument(
        "--heights", type=float, nargs="+", default=[0.18, 0.20, 0.22, 0.24, 0.26, 0.28, 0.29, 0.30, 0.31]
    )
    args = parser.parse_args()
    if not V5.is_dir() or (ROOT / "STOP").exists():
        raise SystemExit("Cloud only")
    torch.set_num_threads(1)
    from . import feedback

    guide.install()
    feedback.install()
    rows = cases(args.speeds, args.heights, args.repeats, args.seed, args.directions)
    path = PROBE / (args.tag + ".json")
    ckpt = refine.source(args.name)
    if args.onnx:
        args.cpu = True
        with deployment(args.name, ckpt):
            result = confirm(ckpt, rows)
        ckpt = ROOT / "exports" / args.name / "policy.onnx"
    else:
        result = (confirm if args.cpu else scan)(ckpt, rows)
    summary = grouped(result)
    for sign in args.directions:
        pool = [r for r in summary if r["vx"] * sign > 0]
        print(
            "direction",
            sign,
            "passes",
            sum(r["passes"] for r in pool),
            "clean",
            sum(r["safe_tilt"] for r in pool),
            "total",
            sum(r["cases"] for r in pool),
            flush=True,
        )
        for r in sorted(pool, key=lambda a: (a["safe_tilt"], a["passes"], a["mean_progress"]), reverse=True)[:5]:
            print(
                r["vx"],
                r["h"],
                r["safe_tilt"],
                r["passes"],
                round(r["mean_progress"], 3),
                round(r["tilt_worst"], 1),
                flush=True,
            )
    temp = path.with_suffix(".tmp")
    temp.write_text(
        json.dumps(
            dict(
                ckpt=str(ckpt),
                seed=args.seed,
                cpu=args.cpu,
                onnx=args.onnx,
                groups=summary,
                scenarios=result,
                guide_rule=guide.RULE,
            ),
            indent=2,
            allow_nan=False,
        )
    )
    temp.replace(path)


if __name__ == "__main__":
    main()
