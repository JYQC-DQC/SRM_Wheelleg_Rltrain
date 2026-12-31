"""Optimize recovery on the identified plant following real policy-generated incidents."""

import argparse
import json
import time

import torch

from . import continuation, feedback, guide, incident_bank, population, refine
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE, load

DEV = population.DEVICE
D = 3 * feedback.REC_FEATURES


def read_bank(paths, device):
    batches = [torch.load(path, map_location=device, weights_only=True) for path in paths]
    if not batches:
        raise RuntimeError("Collect training incidents first")
    main = {k: torch.cat([r[k] for r in batches]) for k in batches[0]}
    if any(not x.isfinite().all() for x in main.values()):
        raise ValueError("Invalid training snapshots")
    return main


def mixture(keys, n, gen):
    # Include ordinary passive releases as well as moving guide support and active stumbles.
    counts = [n // 3, n // 4, n // 3]
    counts.append(n - sum(counts))
    selection = []
    for k, count in enumerate(counts, 1):
        ids = (keys == k).nonzero().flatten()
        if not len(ids):
            raise ValueError(f"Missing incident stratum {k}")
        selection.append(ids[torch.randint(len(ids), (count,), device=keys.device, generator=gen)])
    return torch.cat(selection)


class Replay(population.Rollouts):
    def __init__(self, ev, pi, cfg, n, steps):
        env = population.gpu_plant(ev, cfg, n, steps, continuation.course())
        super().__init__(pi, env, D)
        self.outcome = torch.zeros((n, 11), device=DEV)
        self.end_ticks = torch.zeros(n, device=DEV)
        self.bad = torch.zeros_like(self.failed)
        self.last_wheel = env.wp.to_torch(env.wd.xpos)
        self.wheel_ids = env.qpos.new_tensor(env.topo.wheel_body_ids, dtype=torch.long)
        self.steps = steps

    def policy(self, hist, goal):
        return feedback.righting_action(hist, goal, self.pi(hist, goal), self.params)

    def start(self, rows, params):
        env = self.env
        self.reset(params)
        x, y = rows["qpos"], rows["qvel"]
        env._apply_masked_reset_to_sim(
            self.mask, x[:, :3], x[:, 3:7], y[:, :3], y[:, 3:6], x[:, env.q_adr], y[:, env.v_adr]
        )
        env.a_prev.copy_(rows["previous"])
        env.a_prev2.copy_(rows["history"][:, -1, 16:])
        for k in incident_bank.FIELDS:
            getattr(env.drive, k).copy_(rows[k])
        self.goal.copy_(rows["goal"])
        self.history.copy_(rows["history"])
        env.rising.copy_(rows["key"] == 1)
        self.outcome.zero_()
        self.end_ticks.zero_()
        self.bad.zero_()

    def measure(self, out, obs):
        env = self.env
        p, R, v, w = env.state()[:4]
        h = p[:, 2] - self.last_wheel[:, self.wheel_ids, 2].mean(1) + env.robot_cfg.wheel_radius
        err = (h - self.goal[:, 3]).abs().clamp_max(0.25)
        guide_load = env.guide_force > 3
        tilt = R[:, 2, 2].clamp(-1, 1).acos()
        forward = R[:, :2, 0]
        vx = (v[:, :2] * forward).sum(1) / forward.norm(dim=1).clamp_min(1e-5)
        tracking = (vx - self.goal[:, 0]).abs().clamp_max(4.0)
        dragging = guide_load * v[:, :2].norm(dim=1).clamp_max(4.0)
        spinning = guide_load * obs[:, 8:10].abs().mean(1).clamp_max(68.0) * 0.06
        bad = (tilt > 1.40) | (v.norm(dim=1) > 7) | ~out["s1"].isfinite().all(1)
        self.bad.logical_or_(bad)
        upright = (tilt < 0.28) & (err < 0.045) & ~guide_load & (env.stair_force <= 3)
        controlled = upright & (tracking < 0.38)
        late = env.ep_step > self.steps - 65
        self.end_ticks.add_(late & controlled)
        da = (out["a"] - out["a_prev"]).square().mean(1).clamp_max(40)
        penalty = torch.stack(
            (
                ~upright,
                guide_load,
                err,
                tilt,
                dragging,
                spinning,
                tracking,
                da,
                late * guide_load,
                w[:, :2].norm(dim=1).clamp_max(10.0),
                env.stair_force > 3,
            ),
            1,
        )
        self.outcome.add_(penalty)

    def solve(self, bank, idx, pop):
        count = len(idx)
        inputs = {k: v[idx.repeat(len(pop))] for k, v in bank.items()}
        self.start(inputs, pop.repeat_interleave(count, 0))
        for _ in range(self.steps):
            self.runner()
        bad, guide_load, h, angle, drag, spin, track, jerk, support, gyro, body = (self.outcome / self.steps).unbind(1)
        ready = self.end_ticks / 65
        cost = (
            1.0 * bad
            + guide_load
            + 4 * h
            + 1.2 * angle
            + 1.45 * drag
            + 0.38 * spin
            + 0.19 * track
            + 0.045 * jerk
            + 0.035 * gyro
            + 0.60 * body
        )
        cost += 1.0 * (1 - ready) + 2.5 * self.bad.float() + 0.75 * self.failed.float() + 4 * support
        cost = cost.nan_to_num(16, 16, 16).reshape(-1, count)
        loss = cost.mean(1) + 0.10 * cost.topk(max(1, count // 4), 1).values.mean(1)
        info = torch.stack((ready, drag, spin, angle, self.bad.float(), self.failed.float()), 1)
        return loss, info.view(len(pop), count, -1).mean(1)


@torch.no_grad()
def run(args):
    torch.set_num_threads(1)
    guide.install()
    seed = args.seed
    gen = torch.Generator(device=DEV).manual_seed(seed)
    files = sorted((PROBE / "incidents").glob("carry_*.pt"))
    data = read_bank(files, DEV)
    source = refine.source(args.parent)
    ev, pi, cfg, _ = load(source, DEV)
    engine = Replay(ev, pi, cfg, args.pop * args.reps, args.steps)
    mean = torch.zeros(D, device=DEV)
    std = torch.full_like(mean, args.sigma)
    folder = PROBE / args.tag
    folder.mkdir(exist_ok=False)
    print("training incidents", [p.stem for p in files], data["key"].bincount().tolist(), flush=True)
    floor = std * 0.12
    for epoch in range(args.generations):
        if (ROOT / "STOP").exists():
            break
        start = time.monotonic()
        idx = mixture(data["key"], args.reps, gen)
        pop = population.sample_cem(mean, std, args.pop, gen)
        scores, info = engine.solve(data, idx, pop)
        best = int(scores.argmin())
        mean, std = population.update_cem(pop, scores, mean, std, floor, args.elite)
        summary = [[round(float(scores[i]), 4), *[round(t, 3) for t in info[i].tolist()]] for i in (0, 1, best)]
        print(epoch, round(time.monotonic() - start, 2), summary, flush=True)
        meta = dict(
            epoch=epoch,
            seed=seed,
            source=str(source),
            center=mean.tolist(),
            std=std.tolist(),
            weights=pop[best].tolist(),
            train=[p.stem for p in files],
            indices=idx.tolist(),
            base_center_best=summary,
        )
        (folder / f"iter_{epoch:03d}.json").write_text(json.dumps(meta, allow_nan=False))
    print("complete", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--parent", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--seed", type=int, default=170205)
    p.add_argument("--pop", type=int, default=80)
    p.add_argument("--reps", type=int, default=24)
    p.add_argument("--steps", type=int, default=268)
    p.add_argument("--elite", type=int, default=12)
    p.add_argument("--generations", type=int, default=45)
    p.add_argument("--sigma", type=float, default=0.19)
    args = p.parse_args()
    if not V5.is_dir():
        p.error("Original L40 workspace only")
    run(args)
