"""Collect time-aligned jump dynamics, including filtered hip effort and spring hysteresis. Cloud only."""

import argparse
import json
import random
from dataclasses import replace

import torch

from shu_train.world_model import reference, stairs

from . import feedback, guide, incident_bank, population, refine
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE, load

DEV = population.DEVICE
BANK = PROBE / "flight_data"
EDGE = 130
LENGTH = 292
PRE = EDGE - 38


def library(n, jump, seed):
    gen = random.Random(seed)
    rows = []
    commands = torch.zeros(n, LENGTH + 6, 5)
    peak = jump["peak_range"]
    for i, row in enumerate(commands):
        h = gen.uniform(0.158, 0.282)
        vx = 0.0 if i % 5 == 0 else (gen.uniform(0.6, 1.67) if i % 5 == 1 else gen.uniform(1.68, 2.85))
        apex = peak[1] if i % 3 else gen.uniform(*peak)
        t = gen.randint(0, 86)
        row[:, 3] = h
        row[t:, 0] = vx
        if i % 7 == 0:
            row[: max(12, t - 10), 2] = gen.uniform(6, 11) * gen.choice([-1, 1])
        if i % 9 == 1:
            row[EDGE + 100 :, 2] = gen.uniform(-2, 2)
        block = torch.zeros(60, 5)
        length = reference.command.inject_jump_pulse(
            block, 0, h, apex, h_crouch=jump["h_crouch"], h_land=jump["h_land"], air_steps=jump["air_steps"]
        )
        row[EDGE : EDGE + length * 2, 3:] = block[:length, 3:].repeat_interleave(2, 0)
        rows.append([h, vx, apex, t])
    goals = commands[:, :LENGTH].repeat(1, 1, 5)
    for j in range(1, 5):
        goals[:, EDGE:, 5 * j + 3 : 5 * j + 5] = commands[:, EDGE + j : LENGTH + j, 3:5]
    return torch.tensor(rows), goals


class Recorder(population.Rollouts):
    def __init__(self, ev, pi, cfg, n):
        pad = stairs.geo.StepPlateau("stair_far", 1, 52, 0.5, 1.8, 0.1, ".3 .5 .6 1")
        env = population.gpu_plant(ev, cfg, n, LENGTH, (pad,))
        super().__init__(pi, env, 3 * feedback.FLIGHT_FEATURES)
        self.tick = torch.zeros(1, device=DEV, dtype=torch.long)
        self.plan = self.goal.new_zeros((LENGTH, n, 25))
        self.eps = self.goal.new_zeros((LENGTH, n, 22))
        self.da = self.goal.new_zeros((LENGTH, n, 6))

    def step(self):
        env = self.env
        eps = self.eps.index_select(0, self.tick).squeeze(0)
        obs = env.observe() + eps
        self.history.copy_(torch.cat((self.history[:, 1:], obs[:, None]), 1))
        goal = self.plan.index_select(0, self.tick).squeeze(0)
        effort = torch.cat([getattr(env.drive, k) for k in incident_bank.FIELDS], 1)
        a = feedback.flight_action(self.history, goal, self.pi(self.history, goal), self.params)
        step = env.step_core((a + self.da.index_select(0, self.tick).squeeze(0)).nan_to_num())
        self.exceeded.bitwise_or_(self.overflow)
        self.failed.logical_or_(step["term"] | ~step["s1"].isfinite().all(1) | ~a.isfinite().all(1))
        self.tick.add_(1)
        return dict(
            s=step["s"],
            a=step["a"],
            ap=step["a_prev"],
            obs=obs,
            mem=effort,
            eps=eps,
            failed=self.failed.clone(),
            guide=env.guide_force.clone(),
        )


@torch.no_grad()
def capture(a):
    guide.install()
    torch.set_num_threads(1)
    path = refine.source(a.name)
    ev, pi, cfg, _ = load(path, DEV)
    # Policy exploration can produce many simultaneous foot, link, and guide contacts.
    cfg = replace(
        cfg, sim=replace(cfg.sim, ncon_per_world=max(96, cfg.sim.ncon_per_world), njmax=max(768, cfg.sim.njmax))
    )
    recorder = Recorder(ev, pi, cfg, a.n)
    env = recorder.env
    jump = cfg.resolved_jump(env.reset_table.z_stand, env.topo.chassis_bottom_offset)
    rows, goals = library(a.n, jump, a.seed)
    gen = torch.Generator(device=DEV).manual_seed(a.seed)

    def gaussian(*shape):
        return torch.randn(*shape, device=DEV, generator=gen)

    params = gaussian(*recorder.params.shape) * a.scatter
    params[::3].zero_()
    recorder.reset(params)
    recorder.plan.copy_(goals.transpose(0, 1))
    recorder.eps.uniform_(-1.0, 1.0, generator=gen).mul_(env.mdp.obs_noise * 0.35)
    recorder.eps[:, ::4] = 0
    recorder.da.normal_(generator=gen).mul_(a.noise)
    recorder.da[:, ::4] = 0
    trace = []
    for tick in range(LENGTH):
        data = recorder.runner()
        if tick >= PRE:
            trace.append({k: x.clone() for k, x in data.items()})
    overflow = recorder.exceeded.cpu().reshape(-1)
    if len(overflow) != a.n or (overflow != 0).float().mean() > 0.05:
        raise RuntimeError(f"Contact buffer overflow {overflow.unique(return_counts=True)}")
    clean = overflow == 0
    series = {k: torch.stack([r[k] for r in trace], dim=1).cpu() for k in trace[0]}
    series.update(goal=goals[:, PRE:].contiguous(), labels=rows, xi=env.xi.cpu(), params=params.cpu())
    series = {k: x[clean] for k, x in series.items()}
    for key, value in series.items():
        if not value.isfinite().all():
            raise ValueError(f"Nonfinite {key}")
    if not torch.equal(series["ap"][:, 1:], series["a"][:, :-1]):
        raise RuntimeError("Action misalignment")
    BANK.mkdir(exist_ok=True, parents=True)
    dest = BANK / (a.tag + ".pt")
    if dest.exists():
        raise FileExistsError(dest)
    doc = dict(
        args=vars(a),
        ckpt=str(path),
        guide_rule=guide.RULE,
        press=EDGE - PRE,
        cases=int(clean.sum()),
        excluded_overflow=int((~clean).sum()),
        length=LENGTH - PRE,
        failures=int(series["failed"][:, -1].sum()),
        memory_fields=incident_bank.FIELDS,
        near_contact=int((series["guide"] > 3).any(1).sum()),
    )
    tmp = dest.with_suffix(".tmp")
    torch.save(series, tmp)
    tmp.replace(dest)
    dest.with_suffix(".json").write_text(json.dumps(doc, indent=2))
    print(doc, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--name", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--n", type=int, default=384)
    p.add_argument("--noise", type=float, default=0.05)
    p.add_argument("--scatter", type=float, default=0.046)
    a = p.parse_args()
    if not V5.is_dir() or (ROOT / "STOP").exists() or not a.tag.isidentifier():
        p.error("Use a distinct training or validation tag on the original L40")
    capture(a)
