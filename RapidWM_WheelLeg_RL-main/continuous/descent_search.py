"""Train a bounded proprioceptive feedback layer, using randomized speed bands and no route annotation."""

import argparse
import json
import time
from pathlib import Path

import torch

from . import descent_range, feedback, guide, refine
from .bootstrap import ROOT, V5
from .population import DEVICE, sample_cem, update_cem
from .tracking_probe import PROBE, load

D = feedback.N_FEATURES * 3


class SearchFlight(descent_range.Flight):
    def policy(self, hist, goal):
        return feedback.terrain_action(hist, goal, self.pi(hist, goal), self.params)

    def costs(self, pop, rep):
        # Optimize only pre-failure motion. Reject trajectories that tilt, drag or launch out of lane.
        p, tilt, force, counter, side, t, contact, rot, gtime = self.sums.unbind(1)
        cleared = self.passed()
        err = self.extra[:, 2] / t.clamp_min(1)
        rate = (self.rate / t.clamp_min(1)).sqrt()
        cost = (1 - p) * 3.0 + 1.2 * (~cleared).float() + 0.5 * self.failed.float() + 0.9 * self.gimbal.float()
        cost += 0.6 * (tilt / 40).clamp_max(3) + 0.7 * ((tilt - 35) / 45).clamp(0, 2)
        cost += 0.015 * contact + 0.007 * rot + 0.010 * counter + 0.20 * (force / 2000).clamp_max(3)
        cost += 0.4 * side.clamp_max(1) + 0.12 * err.sqrt().clamp_max(3) + 0.08 * rate.clamp_max(2)
        cost += 0.4 * (self.exceeded != 0).float()
        z = cost.nan_to_num(12.0, 12.0, 12.0).view(2, pop, rep)
        return z.mean(-1) + 0.14 * z.max(-1).values, torch.stack(
            (cleared.float(), (cleared & (tilt <= 40) & ~self.gimbal).float(), p, tilt, force, self.failed.float()), 1
        ).view(2, pop, rep, 6).mean(2)

    def group(self, rows, count):
        assert self.env.N == len(rows) * count
        self.env._eval_spawns_t.copy_(
            self.goal.new_tensor([r["spawn"] for r in rows]).view(2, -1, 3).repeat(1, count, 1).reshape(-1, 3)
        )
        k = self.goal.view(2, count, -1, 5, 5)
        k[:, :, :, :, 0] = self.goal.new_tensor([r["vx_m_s"] for r in rows]).view(2, 1, -1, 1)
        k[:, :, :, :, 3] = self.goal.new_tensor([r["height_m"] for r in rows]).view(2, 1, -1, 1)


def sample(seed, epoch, repeats, expand):
    # Draw nearby speeds and angles for each direction, broadening after the initial acquisition.
    import random

    rng = random.Random(seed * 71 + epoch)
    out = []
    for sign in (1, -1):
        for i in range(repeats):
            scale = min(1.0, epoch / 16) if expand else 0.0
            if sign > 0:
                vx = rng.uniform(0.69 - 0.06 * scale, 0.97 + 0.34 * scale)
                h = rng.uniform(0.272 - 0.025 * scale, 0.305)
            else:
                vx = rng.uniform(1.02 - 0.24 * scale, 1.56 + 0.20 * scale)
                h = rng.uniform(0.232 - 0.015 * scale, 0.292)
            trial = descent_range.cases([vx], [h], 1, rng.randrange(1 << 30), directions=(sign,))[0]
            out.append(trial)
    return out


@torch.no_grad()
def train(args):
    torch.set_num_threads(1)
    torch.manual_seed(args.seed)
    guide.install()
    src = refine.source(args.name)
    ev, pi, cfg, _ = load(src, DEVICE)
    gen = torch.Generator(device=DEVICE).manual_seed(args.seed)
    rows = sample(args.seed, 0, args.reps, args.expand)
    flight = SearchFlight(ev, pi, cfg, rows * args.pop, steps=args.steps, nparams=D)
    center = torch.zeros((2, D), device=DEVICE)
    std = torch.full_like(center, args.sigma)
    std.view(2, 3, -1)[:, :, -3:] *= 0.65
    if args.init:
        center.copy_(center.new_tensor(json.loads(Path(args.init).read_text())["center"]))
    floor = std * 0.085
    dest = PROBE / args.tag
    dest.mkdir(exist_ok=False)
    for epoch in range(args.generations):
        if (ROOT / "STOP").exists():
            break
        start = time.monotonic()
        rows = sample(args.seed, epoch, args.reps, args.expand)
        flight.group(rows, args.pop)
        pop = torch.stack([sample_cem(center[d], std[d], args.pop, gen) for d in range(2)])
        flight.run(pop.flatten(0, 1).repeat_interleave(args.reps, 0))
        scores, perf = flight.costs(args.pop, args.reps)
        best = scores.argmin(1)
        weights = pop[torch.arange(2, device=DEVICE), best]
        for i in range(2):
            center[i], std[i] = update_cem(pop[i], scores[i], center[i], std[i], floor[i], args.elite)
        brief = []
        for i in range(2):
            b = best[i].item()
            brief.append(
                [[round(float(scores[i, j]), 3), *[round(v, 3) for v in perf[i, j, :4].tolist()]] for j in (0, 1, b)]
            )
        msg = dict(
            epoch=epoch,
            seed=args.seed,
            source=str(src),
            weights=weights.tolist(),
            center=center.tolist(),
            std=std.tolist(),
            rollouts=rows,
            base_center_best=brief,
            overflow=int((flight.exceeded != 0).sum()),
        )
        (dest / f"iter_{epoch:03d}.json").write_text(json.dumps(msg, allow_nan=False, indent=2))
        print(epoch, round(time.monotonic() - start, 1), brief, "flagged", msg["overflow"], flush=True)
    print("complete", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--name", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--seed", type=int, default=70641)
    p.add_argument("--pop", type=int, default=112)
    p.add_argument("--reps", type=int, default=8)
    p.add_argument("--elite", type=int, default=14)
    p.add_argument("--generations", type=int, default=36)
    p.add_argument("--steps", type=int, default=730)
    p.add_argument("--sigma", type=float, default=0.16)
    p.add_argument("--expand", action="store_true")
    p.add_argument("--init")
    a = p.parse_args()
    if not V5.is_dir() or a.elite < 2 or a.elite >= a.pop:
        p.error("Cloud trials only")
    train(a)
