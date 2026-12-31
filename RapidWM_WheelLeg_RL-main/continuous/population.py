"""Batch closed-loop fine tuning on the original cloud GPU using the identified J001 plant."""

import argparse
import json
import time
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import torch

from shu_train.world_model import j001, reference, stairs

from . import guide
from .bootstrap import ROOT, V5
from .feedback import steady_action
from .tracking_probe import PROBE, load

DEVICE = "cuda:0"
trainer = import_module(f"{reference.PACKAGE}.train")


def gpu_plant(ev, cfg, n, steps, boxes, spawns=None):
    geo = stairs.geo
    terrain = geo.ArenaTerrain(boxes, DEVICE, probe_offsets=geo._ALL_PROBES_9, terrain_mode="all")
    path = ev.compile_robot_xml(cfg, extra_worldbody_xml=geo.plateaus_to_xml_snippet(boxes), extra_tag="rollout_v1")
    flat = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(flat, cfg)
    table = j001.asset.make_reset_table(flat, cfg, topo)
    clip = torch.zeros(steps + 8, 5, device=DEVICE)
    clip[:, 3] = table.z_stand
    cmd = j001.OnlineCommands(clip, [len(clip)], device=DEVICE)
    fk = ev.DiffFK.from_mj_model(flat, topo, device=DEVICE)
    task = reference.reference_task("all_in_one_blind")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand, DEVICE, terrain)

    class Population(j001.J001Warp):
        stair_contact = True

    with TemporaryDirectory() as td:
        tree = ET.parse(path)
        tree.find("compiler").set("discardvisual", "true")
        xml = Path(td) / "rollout.xml"
        tree.write(xml, encoding="utf8")
        return Population(
            n,
            cfg,
            str(xml),
            topo,
            table,
            cmd,
            mdp,
            device=DEVICE,
            eval_mode=True,
            randomize=False,
            terrain=terrain,
            eval_spawns=spawns,
        )


class Rollouts:
    def __init__(self, pi, env, dim):
        self.pi, self.env = pi, env
        self.history = env.observe().unsqueeze(1).repeat(1, pi.hist, 1)
        self.goal = torch.zeros(env.N, pi.goal_dim, device=DEVICE)
        self.params = torch.zeros(env.N, dim, device=DEVICE)
        self.failed = torch.zeros(env.N, device=DEVICE, dtype=torch.bool)
        self.mask = torch.ones_like(self.failed)
        self.runner = trainer._CollectGraphed(env, self.step, enabled=True)
        self.overflow = env.wp.to_torch(env.wd.overflow)
        self.exceeded = torch.zeros_like(self.overflow)

    def reset(self, params):
        self.params.copy_(params)
        self.env.reset_masked(self.mask)
        self.history.copy_(self.env.observe().unsqueeze(1))
        self.failed.zero_()
        self.exceeded.zero_()

    def step(self):
        env = self.env
        o = env.observe()
        self.history.copy_(torch.cat((self.history[:, 1:], o[:, None]), 1))
        a = self.policy(self.history, self.goal)
        out = env.step_core(a.nan_to_num())
        self.exceeded.bitwise_or_(self.overflow)
        self.failed.logical_or_(out["term"] | ~out["s1"].isfinite().all(1) | ~a.isfinite().all(1))
        self.measure(out, o)


class Hold(Rollouts):
    def __init__(self, ev, pi, cfg, n, steps):
        # One far-away tread for the shared contact bookkeeping. Every hold is on the flat plane.
        pad = stairs.geo.StepPlateau("stair_far", 1, 52, 0.5, 1.8, 0.1, "0.3 0.5 0.6 1")
        env = gpu_plant(ev, cfg, n, steps, (pad,))
        super().__init__(pi, env, 18)
        self.totals = torch.zeros(n, 7, device=DEVICE)
        self.peak = torch.zeros(n, device=DEVICE)

    def policy(self, history, goal):
        return steady_action(history, goal, self.pi(history, goal), self.params)

    def measure(self, out, obs):
        x = out["s1"]
        r = x[:, :2].norm(dim=1)
        torch.maximum(self.peak, r, out=self.peak)
        speed = x[:, 7:9].norm(dim=1)
        rollpitch = x[:, 10:12].norm(dim=1)
        jerk = (out["a"] - out["a_prev"]).square().mean(1)
        err = (x[:, 2] - self.goal[:, 3]).abs()
        tilt = x[:, 4:6].norm(dim=1) * 2
        # Do not punish steering transients at the start of a height change.
        mask = (self.env.ep_step > 100).float()
        self.totals.add_(
            mask[:, None]
            * torch.stack((speed, speed.square(), rollpitch.square(), jerk, err, tilt.square(), x[:, 7]), 1)
        )

    def run(self, pop, heights, steps):
        n = len(heights)
        self.reset(pop.repeat_interleave(n, 0))
        self.goal[:, 3::5] = heights.repeat(len(pop))[:, None]
        self.totals.zero_()
        self.peak.zero_()
        for _ in range(steps):
            self.runner()
        stats = self.totals / (steps - 100)
        v, v2, w2, jerk, h, tilt2, netx = stats.unbind(1)
        # A few cm of slow sway is fine. Penalize persistent speed, harsh reversals and lean.
        score = 150 * netx.abs() + 26 * v + 20 * (self.peak - 0.028).relu() + 4 * self.peak
        score += (
            20 * v2.sqrt() + 15 * w2.sqrt() + 10 * jerk.sqrt() + 32 * h + 6 * tilt2.sqrt() + 150 * (h - 0.012).relu()
        )
        score = torch.where(self.failed | (self.exceeded != 0), 100.0, score.nan_to_num(100, 100, 100))
        loss = score.reshape(-1, n)
        report = torch.stack((self.peak, v, v2.sqrt(), w2.sqrt(), h, tilt2.sqrt(), netx.abs(), jerk.sqrt()), 1)
        return loss.mean(1) + 0.35 * loss.topk(max(1, n // 4), 1).values.mean(1), report.reshape(-1, n, 8)


def sample_cem(mean, std, population, generator):
    samples = torch.randn((population, len(mean)), device=mean.device, generator=generator)
    pop = mean + std * samples
    pop[0].zero_()
    pop[1] = mean
    return pop


def update_cem(pop, score, mean, std, floor, elite):
    cost = score + 0.04 * pop.square().sum(1)
    idx = cost.topk(elite, largest=False).indices
    survivors = pop[idx]
    return mean.lerp(survivors.mean(0), 0.58), torch.maximum(std.lerp(survivors.std(0), 0.42), floor)


@torch.no_grad()
def run(args):
    torch.set_num_threads(1)
    torch.manual_seed(args.seed)
    guide.install()
    source = Path(json.loads((ROOT / "scores.json").read_text())[args.name]["path"])
    ev, pi, cfg, _ = load(source, DEVICE)
    gen = torch.Generator(device=DEVICE).manual_seed(args.seed)
    env = Hold(ev, pi, cfg, args.pop * args.heights, args.steps)
    center = torch.zeros(18, device=DEVICE)
    std = torch.tensor(
        [0.16, 0.12, 0.14, 0.10, 0.07, 0.06, 0.13, 0.02, 0.02, 0.14, 0.09, 0.11, 0.08, 0.06, 0.05, 0.08, 0.01, 0.01],
        device=DEVICE,
    )
    floor = std * 0.08
    if args.init:
        center.copy_(torch.tensor(json.loads(Path(args.init).read_text())["weights"], device=DEVICE))
        std.mul_(0.42)
    folder = PROBE / args.tag
    folder.mkdir(exist_ok=False)
    for epoch in range(args.generations):
        if (ROOT / "STOP").exists():
            break
        start = time.monotonic()
        pop = sample_cem(center, std, args.pop, gen)
        heights = (
            0.15
            + 0.145
            * (torch.arange(args.heights, device=DEVICE) + torch.rand(args.heights, device=DEVICE, generator=gen))
            / args.heights
        )
        score, raw = env.run(pop, heights, args.steps)
        if not torch.isfinite(raw[0]).all() or score[0] > 60:
            raise ValueError("Nominal rollout failed, check physics and contacts")
        best = score.argmin().item()
        center, std = update_cem(pop, score, center, std, floor, args.elite)
        scores = score.cpu()
        dims = [round(float(x), 5) for x in raw[best].mean(0)]
        print(
            epoch,
            round(time.monotonic() - start, 2),
            "loss baseline/mean/best",
            *[round(float(scores[i]), 4) for i in (0, 1, best)],
            "bad",
            int((scores > 60).sum()),
            "overflow",
            int((env.exceeded != 0).sum()),
            "best",
            dims,
            flush=True,
        )
        payload = dict(
            source=str(source),
            seed=args.seed,
            epoch=epoch,
            weights=pop[best].tolist(),
            center=center.tolist(),
            std=std.tolist(),
            loss=float(scores[best]),
            heights=heights.tolist(),
            measured=raw[best].tolist(),
            baseline=raw[0].tolist(),
            valid=int((scores < 60).sum()),
        )
        (folder / f"iter_{epoch:03d}.json").write_text(json.dumps(payload, allow_nan=False, indent=2))
    print("complete", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--seed", type=int, default=4365)
    parser.add_argument("--generations", type=int, default=24)
    parser.add_argument("--pop", type=int, default=96)
    parser.add_argument("--elite", type=int, default=12)
    parser.add_argument("--heights", type=int, default=15)
    parser.add_argument("--steps", type=int, default=800)
    parser.add_argument("--init")
    args = parser.parse_args()
    if not V5.is_dir() or not 2 <= args.elite < args.pop or args.steps <= 100:
        parser.error("Expected a valid cloud-only rollout search")
    run(args)
