"""Tune the response layer on signed steps, reversals and obstacle lanes together."""

import argparse
import json
import math
import random
import time

import torch

from . import feedback, guide, lip, refine
from .bootstrap import ROOT, V5
from .descent_range import Flight
from .population import DEVICE, sample_cem, update_cem
from .tracking_probe import PROBE, load

STEPS = 680
WIDTH = 40


def scenarios(seed):
    rng = random.Random(seed)
    rows = []
    for sign in (1, -1):
        for i, (lo, hi) in enumerate(((0.85, 1.35), (1.37, 1.75), (1.82, 2.26), (2.55, 2.85), (1.2, 2.35))):
            rows.append(
                dict(
                    kind="flat",
                    spawn=(0.0, 0.0, 0.0),
                    height_m=rng.uniform(0.17, 0.28),
                    vx_m_s=sign * rng.uniform(lo, hi),
                    yaw=sign * rng.uniform(1.0, 3.1) if i == 4 else 0.0,
                )
            )
    for sign in (1, -1):
        for i in range(3):
            speed = rng.uniform(0.73, 1.14) if sign > 0 else rng.uniform(0.92, 1.53)
            offset = rng.uniform(0.89, 1.72)
            yaw = (math.pi if sign > 0 else 0.0) + rng.uniform(-0.08, 0.08)
            rows.append(
                dict(
                    kind="down",
                    spawn=(lip._LIP.end + offset, lip._LIP.y, yaw),
                    height_m=rng.uniform(0.265, 0.303),
                    vx_m_s=sign * speed,
                    yaw=0.0,
                )
            )
    for _ in range(2):
        rows.append(
            dict(
                kind="up",
                spawn=(-rng.uniform(1.1, 1.6), lip._LIP.y, rng.uniform(-0.055, 0.055)),
                height_m=rng.uniform(0.295, 0.31),
                vx_m_s=rng.uniform(0.95, 1.15),
                yaw=0.0,
            )
        )
    return rows


class Response(Flight):
    def __init__(self, ev, pi, cfg, rows, pop):
        super().__init__(ev, pi, cfg, rows * pop, steps=STEPS, nparams=WIDTH)
        self.pop = pop
        self.flat_total = torch.zeros((self.env.N, 9), device=DEVICE)
        self.brake_xy = torch.zeros((self.env.N, 2), device=DEVICE)
        self.stop_m = torch.zeros(self.env.N, device=DEVICE)
        self.drive = torch.tensor([r["kind"] == "flat" for r in rows], device=DEVICE).repeat(pop)
        self.up = torch.tensor([r["kind"] == "up" for r in rows], device=DEVICE).repeat(pop)
        self.push = torch.zeros((self.env.N, 3), device=DEVICE)
        self.peak_angle = torch.zeros_like(self.stop_m)
        self.landed = torch.zeros_like(self.drive)
        self.top_ticks = torch.zeros_like(self.stop_m)

    def policy(self, hist, goal):
        # First drive, hold still, reverse and brake again. The actor only gets the current command.
        t = self.env.ep_step
        vx, wz, _ = self.push.unbind(1)
        speed = torch.where((t >= 30) & (t < 230), vx, torch.where((t >= 350) & (t < 540), -vx * 0.92, 0.0))
        turn = torch.where((t > 95) & (t < 165), wz, 0.0)
        goal[:, 0::5] = torch.where(self.drive, speed, vx)[:, None]
        goal[:, 2::5] = turn[:, None]
        return feedback.tracking_action(hist, goal, self.pi(hist, goal), self.params)

    def measure(self, out, obs):
        super().measure(out, obs)
        env = self.env
        t = env.ep_step
        p, R, v, w = env.state()[:4]
        direction = R[:, :2, 0]
        vx = (v[:, :2] * direction).sum(1) / direction.norm(dim=1).clamp_min(1e-5)
        move = self.goal[:, 0] != 0
        err = (vx - self.goal[:, 0]).abs()
        accel = ((t > 30) & (t <= 100)) | ((t > 350) & (t <= 420))
        coasting = move & ~accel
        tilt = R[:, 2, 2].clamp(-1, 1).acos()
        torch.maximum(self.peak_angle, tilt, out=self.peak_angle)
        braking = ((t > 230) & (t < 344)) | (t > 540)
        self.brake_xy.copy_(torch.where(((t == 230) | (t == 540))[:, None], p[:, :2], self.brake_xy))
        dist = (p[:, :2] - self.brake_xy).norm(dim=1) * braking
        torch.maximum(self.stop_m, dist, out=self.stop_m)
        dv = v[:, :2].norm(dim=1)
        self.flat_total.add_(
            torch.stack(
                (
                    err * accel,
                    err * coasting,
                    dv * braking,
                    (dv > 0.1) * braking,
                    tilt.square(),
                    (w[:, 2] - self.goal[:, 2]).abs(),
                    (p[:, 2] - self.goal[:, 3]).abs(),
                    (out["a"] - out["a_prev"]).square().mean(1),
                    ((vx.abs() - self.goal[:, 0].abs() - 0.1).relu() * move),
                ),
                1,
            )
        )
        wheel = self.xpos[:, self.wheel_idx, 0]
        top = wheel.amin(1) - 0.06 > lip._LIP.end
        left, right, other, _ = self.contact.unbind(1)
        stable = (left > 0) & (right > 0) & (other == 0) & (v[:, 2].abs() < 0.25) & (tilt < math.radians(15))
        self.top_ticks.copy_(torch.where(top & stable, self.top_ticks + 1, 0.0))
        self.landed.logical_or_(self.top_ticks >= 15)

    def run_round(self, params, rows):
        spawn = self.goal.new_tensor([r["spawn"] for r in rows]).repeat(self.pop, 1)
        self.env._eval_spawns_t.copy_(spawn)
        self.push.copy_(
            self.goal.new_tensor([[r["vx_m_s"], r["yaw"], r["height_m"]] for r in rows]).repeat(self.pop, 1)
        )
        self.goal[:, 3::5] = self.push[:, 2:3]
        self.brake_xy.zero_()
        self.stop_m.zero_()
        self.peak_angle.zero_()
        self.flat_total.zero_()
        self.top_ticks.zero_()
        self.landed.zero_()
        self.run(params.repeat_interleave(len(rows), 0))
        a, c, b, d, r, w, h, j, over = self.flat_total.unbind(1)
        tracking = a / 140 + c / 250 * 1.8 + b / 100 * 1.65 + d / 100 * 0.125 + 2 * self.stop_m
        smooth = 3.5 * (r / STEPS).sqrt() + 0.4 * (j / STEPS).sqrt() + w / STEPS + 27 * h / STEPS
        flat = tracking + smooth + over / 100 + 1.6 * (self.peak_angle - 0.27).relu()
        ok = torch.where(self.up, self.landed, self.passed()) & ~self.failed & ~self.gimbal
        stair = (~ok) * 1.6 + (0.9 * (self.sums[:, 1] - 20).relu() / 35).clamp_max(3) + 0.006 * self.sums[:, 6]
        stair += 0.18 * (self.sums[:, 2] / 1300).clamp_max(3) + 0.7 * self.sums[:, 4].clamp_max(1)
        losses = torch.where(self.drive, flat + 50 * (self.failed | (self.exceeded != 0)).float(), stair)
        losses = losses.nan_to_num(100.0, 100.0, 100.0).view(self.pop, -1)
        scores = losses[:, :10].mean(1) + 0.16 * losses[:, 10:].mean(1) + 0.12 * losses[:, :10].amax(1)
        return scores, torch.stack((tracking, smooth, self.stop_m, ok.float(), self.peak_angle), 1).view(
            self.pop, -1, 5
        )


@torch.no_grad()
def train(args):
    torch.set_num_threads(1)
    guide.install()
    source = refine.source(args.parent)
    ev, pi, cfg, _ = load(source, DEVICE)
    env = Response(ev, pi, cfg, scenarios(args.seed), args.pop)
    gen = torch.Generator(device=DEVICE).manual_seed(args.seed)
    mean = torch.zeros(WIDTH, device=DEVICE)
    std = torch.full_like(mean, 0.09)
    std.view(4, -1)[:, [2, 5, 7, 8]] *= 0.55
    floor = std * 0.08
    folder = PROBE / args.tag
    folder.mkdir(exist_ok=False)
    for epoch in range(args.generations):
        if (ROOT / "STOP").exists():
            break
        rows = scenarios(args.seed + epoch)
        start = time.monotonic()
        pop = sample_cem(mean, std, args.pop, gen)
        scores, stats = env.run_round(pop, rows)
        mean, std = update_cem(pop, scores, mean, std, floor, args.elite)
        best = int(scores.argmin())
        brief = []
        for i in (0, 1, best):
            values = stats[i, :10].mean(dim=0)
            brief.append(
                [
                    round(float(x), 4)
                    for x in (scores[i], values[0], values[1], values[2], stats[i, 10:, 3].sum(), values[4])
                ]
            )
        print(epoch, round(time.monotonic() - start, 2), brief, flush=True)
        meta = dict(
            epoch=epoch,
            seed=args.seed,
            base_center_best=brief,
            parent=str(source),
            center=mean.tolist(),
            weights=pop[best].tolist(),
            std=std.tolist(),
        )
        (folder / f"iter_{epoch:03d}.json").write_text(json.dumps(meta, allow_nan=False))
    print("complete", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--parent", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--generations", type=int, default=32)
    p.add_argument("--pop", type=int, default=88)
    p.add_argument("--elite", type=int, default=10)
    p.add_argument("--seed", type=int, default=50378)
    a = p.parse_args()
    if not V5.is_dir():
        p.error("Use the L40 workspace")
    train(a)
