"""Joint terrain, speed and braking feedback optimization with randomized 1129 physical rollouts."""

import argparse
import json
import math
import random
import time

import torch

from . import guide, lip, population, refine
from .bootstrap import ROOT, V5
from .descent_range import Flight
from .tracking_probe import PROBE, load

DEV = population.DEVICE
STEPS = 710
D = 45 + 40 + 5
COUNT = 23


def routes(seed, epoch):
    rng = random.Random(110380 * seed + epoch)
    out = []
    for sign in (1, -1):
        for i, (sl, sh) in enumerate(((0.82, 1.4), (1.4, 1.92), (1.95, 2.35), (2.4, 2.8))):
            out.append(
                dict(
                    kind="flat",
                    vx_m_s=sign * rng.uniform(sl, sh),
                    height_m=rng.uniform(0.171, 0.278),
                    spawn=(0.0, 0.0, 0.0),
                    turn=0.0 if i != 2 else sign * rng.uniform(1.25, 2.45),
                )
            )
    for sign in (1, -1):
        for i in range(6):
            if i in (0, 1):
                speed = rng.uniform(0.80, 1.14)
                h = rng.uniform(0.267, 0.298)
            elif i in (2, 3):
                speed = rng.uniform(1.08, 1.51)
                h = rng.uniform(0.252, 0.295)
            else:
                speed = rng.uniform(1.30, 1.62)
                h = rng.uniform(0.226, 0.267)
            yaw = math.pi if sign > 0 else 0.0
            spawn = (lip._LIP.end + rng.uniform(0.92, 1.69), lip._LIP.y, rng.uniform(-0.095, 0.095) + yaw)
            out.append(dict(kind="down", vx_m_s=sign * speed, height_m=h, spawn=spawn, turn=0.0))
    for i in range(3):
        spawn = (-rng.uniform(1.07, 1.77), lip._LIP.y, rng.uniform(-0.076, 0.076))
        out.append(
            dict(kind="up", vx_m_s=rng.uniform(0.94, 1.17), height_m=rng.uniform(0.292, 0.309), spawn=spawn, turn=0.0)
        )
    return out


def project(pi, z):
    # Deviations from the same initial policy. Keep mirror symmetry and bounded corrections.
    forward = pi.travel[0] + z[:, :45]
    travel = torch.stack((forward, pi.travel[1].expand_as(forward)), 1)
    response = pi.response + z[:, 45:85]
    controls = pi.controls + z[:, 85:88]
    controls = torch.stack(
        (controls[:, 0].clamp(0.6, 1.15), controls[:, 1].clamp(0.7, 1.10), controls[:, 2].clamp(0.2, 0.62)), 1
    )
    blend = pi.blend.expand(len(z), -1).clone()
    blend[:, 1] = (blend[:, 1] + z[:, 88]).clamp(1.35, 2.0)
    blend[:, 3] = (blend[:, 3] + z[:, 89]).clamp(0, 0.48)
    return dict(travel=travel, response=response, controls=controls, blend=blend)


class Maneuvers(Flight):
    def __init__(self, ev, pi, cfg, rows, pop):
        super().__init__(ev, pi, cfg, rows * pop, steps=STEPS, nparams=D)
        self.pop = pop
        self.targets = torch.zeros((self.env.N, 3), device=DEV)
        self.flat = ~self.lane_mask
        self.up = torch.tensor([r["kind"] == "up" for r in rows], device=DEV).repeat(pop)
        self.stop_xy = torch.zeros((self.env.N, 2), device=DEV)
        self.stop_m = torch.zeros_like(self.travel)
        self.costs = torch.zeros((self.env.N, 6), device=DEV)
        self.top_ticks = torch.zeros_like(self.travel)
        self.exit_top = torch.zeros_like(self.flat)
        self.options = {k: torch.empty_like(t) for k, t in project(pi, self.params).items()}

    def policy(self, hist, goal):
        t = self.env.ep_step
        vx, h, turn = self.targets.unbind(1)
        a = ((t >= 18) & (t < 214)).float()
        b = ((t >= 348) & (t < 553)).float()
        goal[:, 0::5] = torch.where(self.flat, vx * (a - 0.89 * b), vx)[:, None]
        goal[:, 2::5] = torch.where((t > 100) & (t < 168), turn, 0.0)[:, None]
        goal[:, 3::5] = h[:, None]
        return self.pi.control(hist, goal, **self.options)

    def measure(self, out, obs):
        super().measure(out, obs)
        env = self.env
        p, R, v, w = env.state()[:4]
        t = env.ep_step
        vxy = v[:, :2]
        forward = R[:, :2, 0]
        vx = (vxy * forward).sum(1) / forward.norm(dim=1).clamp_min(1e-5)
        error = (vx - self.goal[:, 0]).abs()
        tilt = R[:, 2, 2].clamp(-1, 1).acos()
        moving = self.goal[:, 0] != 0
        stop = (t > 214) & ~moving
        self.stop_xy.copy_(torch.where(((t == 214) | (t == 553))[:, None], p[:, :2], self.stop_xy))
        stop_speed = vxy.norm(dim=1)
        distance = (p[:, :2] - self.stop_xy).norm(dim=1)
        torch.maximum(self.stop_m, distance * stop, out=self.stop_m)
        accelerate = ((t > 18) & (t < 100)) | ((t > 348) & (t < 430))
        self.costs.add_(
            torch.stack(
                (
                    moving * error,
                    stop * stop_speed,
                    stop * (stop_speed > 0.10),
                    accelerate * (error > self.goal[:, 0].abs() * 0.1),
                    tilt.square(),
                    (w[:, 2] - self.goal[:, 2]).abs(),
                ),
                1,
            )
        )
        left, right, other, _ = self.contact.unbind(1)
        stable = (left > 0) & (right > 0) & (other == 0) & (v[:, 2].abs() < 0.25) & (tilt < math.radians(15))
        top = self.xpos[:, self.wheel_idx, 0].amin(1) - 0.06 > lip._LIP.end
        self.top_ticks.copy_(torch.where(top & stable & ~self.failed, self.top_ticks + 1, 0.0))
        self.exit_top.logical_or_(self.top_ticks >= 15)

    def solve(self, z, rows):
        self.env._eval_spawns_t.copy_(self.goal.new_tensor([r["spawn"] for r in rows]).repeat(self.pop, 1))
        self.targets.copy_(
            self.goal.new_tensor([(r["vx_m_s"], r["height_m"], r["turn"]) for r in rows]).repeat(self.pop, 1)
        )
        for k, w in project(self.pi, z.repeat_interleave(COUNT, 0)).items():
            self.options[k].copy_(w)
        for a in (self.stop_xy, self.stop_m, self.costs, self.top_ticks, self.exit_top):
            a.zero_()
        self.run(z.repeat_interleave(COUNT, 0))
        error, brake, late, slow, tilt, turn = self.costs.unbind(1)
        fault = self.failed | (self.exceeded != 0)
        flat = (
            error / 401
            + 0.75 * brake / 200
            + 0.50 * self.stop_m
            + 0.002 * late
            + 0.003 * slow
            + 0.60 * (tilt / STEPS).sqrt()
            + turn / STEPS
        )
        flat += 0.10 * (self.rate / STEPS).sqrt() + 10.0 * fault.float()
        passable = torch.where(self.up, self.exit_top, self.passed()) & ~fault & ~self.gimbal
        p, theta, load, ticks, side, t, contact, rot, gt = self.sums.unbind(1)
        safe = passable & (theta <= 40)
        cost = (~passable).float() + 0.35 * (~safe).float() + 0.48 * (1 - p) * (~self.up) + 0.25 * self.gimbal.float()
        cost += 0.15 * (theta / 35).clamp_max(3) + 0.14 * (load / 2100).clamp_max(3) + 0.003 * ticks + 0.002 * contact
        cost += 0.09 * side.clamp_max(1.5) + 0.10 * (self.rate / t.clamp_min(1)).sqrt()
        vals = torch.where(self.flat, flat, cost).nan_to_num(15.0, 15.0, 15.0).view(self.pop, COUNT)
        a = vals[:, :8]
        b = vals[:, 8:20].reshape(self.pop, 2, 6)
        c = vals[:, 20:]
        group = b.mean(2)
        loss = 1.75 * a.mean(1) + 0.15 * a.amax(1) + 0.85 * group.mean(1) + 0.32 * group.amax(1) + 0.70 * c.mean(1)
        good = safe.view(self.pop, COUNT)
        counts = torch.stack([good[:, 8:14].sum(1), good[:, 14:20].sum(1), good[:, 20:].sum(1)], 1)
        return loss, a.mean(1), counts


@torch.no_grad()
def train(args):
    torch.set_num_threads(1)
    guide.install()
    file = refine.source(args.parent)
    ev, pi, cfg, _ = load(file, DEV)
    gen = torch.Generator(device=DEV).manual_seed(args.seed)
    engine = Maneuvers(ev, pi, cfg, routes(args.seed, 0), args.pop)
    mean = torch.zeros(D, device=DEV)
    std = mean.new_tensor([0.055] * 45 + [0.032] * 40 + [0.065, 0.05, 0.05, 0.11, 0.08]) * args.scale
    floor = std * 0.13
    if args.init:
        earlier = json.loads((PROBE / args.init).read_text())
        if earlier["source"] != str(file):
            raise ValueError("Initial delta uses a different reference")
        mean.copy_(mean.new_tensor(earlier["center"]))
    folder = PROBE / args.tag
    folder.mkdir(exist_ok=False)
    for epoch in range(args.rounds):
        if (ROOT / "STOP").exists():
            break
        begin = time.monotonic()
        pop = population.sample_cem(mean, std, args.pop, gen)
        rows = routes(args.seed, epoch)
        loss, drive, counts = engine.solve(pop, rows)
        mean, std = population.update_cem(pop, loss, mean, std, floor, args.elite)
        best = int(loss.argmin())
        brief = [[round(float(loss[i]), 4), round(float(drive[i]), 4), *counts[i].tolist()] for i in (0, 1, best)]
        print(epoch, round(time.monotonic() - begin, 1), brief, flush=True)
        data = dict(
            epoch=epoch,
            source=str(file),
            seed=args.seed,
            weights=pop[best].tolist(),
            center=mean.tolist(),
            std=std.tolist(),
            base_center_best=brief,
        )
        (folder / f"iter_{epoch:03d}.json").write_text(json.dumps(data, allow_nan=False))


def package(name, parent, file, key):
    path = refine.source(parent)
    config = json.loads((PROBE / file).read_text())
    if config["source"] != str(path):
        raise ValueError("Wrong parent")
    _, pi, _, saved = load(path)
    values = project(pi, torch.tensor(config[key])[None])
    return refine.derive(
        name, parent, saved["policy_meta"]["arch"], {k: x[0] for k, x in values.items()}, note=f"{file}:{key}"
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--parent", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--pop", type=int, default=80)
    p.add_argument("--rounds", type=int, default=53)
    p.add_argument("--elite", type=int, default=11)
    p.add_argument("--seed", type=int, default=80413)
    p.add_argument("--scale", type=float, default=1.0)
    p.add_argument("--init")
    a = p.parse_args()
    if not V5.is_dir():
        p.error("Use the L40 workspace")
    train(a)
