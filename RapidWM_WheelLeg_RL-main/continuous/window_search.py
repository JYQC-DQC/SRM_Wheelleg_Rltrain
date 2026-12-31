"""Optimize a wide jump-button window, using whole-robot clearances in the identified GPU plant."""

import argparse
import json
import random
import time

import mujoco
import torch

from shu_train.world_model import j001, reference

from . import feedback, guide, leap_search, population, refine
from .bootstrap import ROOT, V5
from .leap_search import PRESS, STEPS
from .tracking_probe import PROBE, load

D = 3 * feedback.FLIGHT_FEATURES
DEV = population.DEVICE
BEAM_LENGTH = 0.35


def pulse_grid(cfg, table, topo, seed):
    rng = random.Random(seed)
    jump = cfg.resolved_jump(table.z_stand, topo.chassis_bottom_offset)
    rows = [(s, table.z_stand, 0, jump["peak_range"][1]) for s in (1.8, 2.0, 2.25, 2.50, 2.75)]
    for i in range(9):
        s = rng.uniform(1.75, 2.78)
        h = rng.uniform(0.19, 0.26)
        rows.append((s, h, rng.randrange(0, 36), jump["peak_range"][1]))
    for i in range(2):
        rows.append(
            (rng.uniform(0.6, 2.25), rng.uniform(0.17, 0.28), rng.randrange(0, 36), rng.uniform(*jump["peak_range"]))
        )
    plan = torch.zeros(len(rows), STEPS + 6, 5)
    for i, (vx, h, begin, apex) in enumerate(rows):
        plan[i, begin:, 0] = vx
        plan[i, :, 3] = h
        pulse = torch.zeros(60, 5)
        ticks = reference.command.inject_jump_pulse(
            pulse, 0, h, apex, h_crouch=jump["h_crouch"], h_land=jump["h_land"], air_steps=jump["air_steps"]
        )
        plan[i, PRESS : PRESS + 2 * ticks, 3:] = pulse[:ticks, 3:].repeat_interleave(2, 0)
    goals = plan[:, :STEPS].repeat(1, 1, 5)
    for j in range(1, 5):
        goals[:, PRESS:, 5 * j : 5 * (j + 1)] = plan[:, PRESS + j : STEPS + j]
    return goals


def circular_bounds(center, radii, mat, radius, length, round_geom, beam_z):
    # At the top edge of a beam a wheel has a narrower swept cross-section
    # than its rotating axis-aligned box. Enclose capsules and cylinders in a
    # segment swept by a sphere. Other geometry keeps the original conservative box.
    offset = length * mat[:, :, 2, 2].abs()
    above = (center[:, :, 2] - offset - beam_z).relu()
    chord = (radius.square() - above.square()).relu().sqrt()
    half_x = chord + length * mat[:, :, 0, 2].abs()
    box = center[:, :, 2] - radii[:, :, 2] < beam_z
    intersects = torch.where(round_geom, above < radius, box)
    return intersects, torch.where(round_geom, half_x, radii[:, :, 0])


class Flight(leap_search.Leap):
    def __init__(self, ev, pi, cfg, table, topo, pop, reserve):
        super().__init__(ev, pi, cfg, table, topo, pop, envelope=True, samples=pulse_grid, dim=D)
        model = self.env.mj_model
        ix = self.ids.cpu().numpy()
        types = torch.tensor(model.geom_type[ix], device=DEV)
        size = self.goal.new_tensor(model.geom_size[ix])
        segment = (types == int(mujoco.mjtGeom.mjGEOM_CYLINDER)) | (types == int(mujoco.mjtGeom.mjGEOM_CAPSULE))
        self.round_geom = segment | (types == int(mujoco.mjtGeom.mjGEOM_SPHERE))
        self.length = torch.where(segment, size[:, 1], 0.0)
        self.radius = size[:, 0]
        self.reserve = reserve
        self.press_velocity = torch.zeros_like(self.peak)
        self.max_speed = torch.zeros_like(self.peak)
        self.approach_error = torch.zeros_like(self.peak)
        self.contact_landing = torch.zeros_like(self.peak)
        self.speed_touchdown = torch.zeros_like(self.peak)

    def policy(self, hist, goal):
        active = self.commands.index_select(0, self.tick.view(1)).squeeze(0)
        goal.copy_(active.repeat(self.pop, 1))
        return feedback.flight_action(hist, goal, self.pi(hist, goal), self.params)

    def bounds_at_beam(self, center, radii, mat):
        return circular_bounds(center, radii, mat, self.radius, self.length, self.round_geom, 0.30 + self.reserve)

    def measure(self, out, obs):
        t = self.tick - PRESS
        self.press_velocity.copy_(torch.where(t == 0, out["s"][:, 7], self.press_velocity))
        speed = out["s1"][:, 7]
        self.approach_error.add_(((t >= 0) & (t < 30)) * (speed - self.target).abs())
        torch.maximum(self.max_speed, torch.where(t >= 0, speed, 0.0), out=self.max_speed)
        super().measure(out, obs)
        self.speed_touchdown.copy_(torch.where((t > 0) & (self.touchdown == t), speed, self.speed_touchdown))
        self.contact_landing.add_(((self.touchdown > 0) & (self.env.guide_force > 3)).float())

    def solve(self, pop, goals):
        for v in (self.press_velocity, self.max_speed, self.approach_error, self.contact_landing, self.speed_touchdown):
            v.zero_()
        super().solve(pop, goals)
        ok = self.crossed & (self.touchdown > 0)
        margin = torch.where(ok, self.exit - self.entry - BEAM_LENGTH, -0.45).clamp(-0.45, 0.90)
        # Approximate sensitivity to a late or early button at the *measured* approach speed.
        width = margin / self.press_velocity.clamp(1.3, 3.2)
        faulty = self.failed | (self.exceeded != 0) | (self.takeoff < 15) | (self.touchdown <= 0) | (self.settled <= 0)
        faulty |= (self.peak < 0.26) | (self.bounce > 0.008)
        omega, rate, track, _, angle, _ = self.total.unbind(1)
        loss = 22.0 * faulty.float() + 150 * (self.bounce - 0.002).relu() + 1.2 * (self.impact_speed - 3.25).relu()
        loss += 0.038 * self.takeoff + 0.19 * (self.takeoff - 28).relu() + 0.008 * self.settled
        loss += 2.1 * self.peak_tilt + 4.5 * (self.peak_tilt - 0.30).relu() + 0.065 * self.contact_landing
        loss += 0.10 * (omega / 200).sqrt() + 0.10 * rate / 200 + 0.6 * track / 100 + 0.5 * angle / 200
        loss += 0.008 * self.approach_error + 0.15 * (self.speed_touchdown - self.target).abs()
        loss += 1.3 * (self.max_speed - self.target - 1.1).relu()
        loss -= 5.0 * self.peak.clamp_max(0.61) + 1.8 * self.top.clamp_max(0.61)
        loss += 18.0 * (0.395 - self.peak).relu()
        k = self.reps
        shaped = loss.nan_to_num(55.0, 55.0, 55.0).view(self.pop, k)
        window = width.nan_to_num(-0.3, -0.3, -0.3).view(self.pop, k)[:, :-2]
        conservative = window.topk(4, 1, largest=False).values.mean(1)
        rank = shaped.mean(1) + 0.16 * shaped.topk(2, 1).values.mean(1)
        rank -= 25.0 * window.mean(1) + 12.0 * conservative + 5.0 * window[:, 3]
        rank += 0.3 * (self.contact_landing.view(self.pop, k) > 0).float().sum(1)
        rank += 0.6 * (shaped[:, 0:5] > 15).float().sum(1)
        report = torch.stack(
            (
                rank,
                window.mean(1),
                conservative,
                window[:, 3],
                self.peak.view(self.pop, k)[:, 3],
                self.takeoff.view(self.pop, k).mean(1),
                self.peak_tilt.view(self.pop, k).amax(1),
                faulty.view(self.pop, k).float().sum(1),
                self.max_speed.view(self.pop, k)[:, 3],
            ),
            1,
        )
        return rank, report


@torch.no_grad()
def train(args):
    torch.set_num_threads(1)
    guide.install()
    source = refine.source(args.parent)
    ev, pi, cfg, saved = load(source, DEV)
    if saved["policy_meta"]["arch"] != feedback.LAND_ARCH:
        raise ValueError("Train over a v9 actor with a fixed takeoff")
    flat = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(flat, cfg)
    table = j001.asset.make_reset_table(flat, cfg, topo)
    engine = Flight(ev, pi, cfg, table, topo, args.pop, args.reserve)
    gen = torch.Generator(device=DEV).manual_seed(args.seed)
    mean = torch.zeros(D, device=DEV)
    std = torch.full_like(mean, args.sigma)
    floor = std * 0.08
    if args.init:
        earlier = json.loads((PROBE / args.init).read_text())
        mean.copy_(mean.new_tensor(earlier["center"]))
    dest = PROBE / args.tag
    dest.mkdir(exist_ok=False)
    for i in range(args.generations):
        if (ROOT / "STOP").exists():
            break
        start = time.monotonic()
        goals = pulse_grid(cfg, table, topo, args.seed + i).to(DEV)
        pop = population.sample_cem(mean, std, args.pop, gen)
        loss, report = engine.solve(pop, goals)
        best = int(loss.argmin())
        brief = [[round(float(v), 4) for v in report[j]] for j in (0, 1, best)]
        mean, std = population.update_cem(pop, loss, mean, std, floor, args.elite)
        doc = dict(
            args=vars(args),
            source=str(source),
            epoch=i,
            base_center_best=brief,
            weights=pop[best].tolist(),
            center=mean.tolist(),
            std=std.tolist(),
        )
        (dest / f"iter_{i:03d}.json").write_text(json.dumps(doc, allow_nan=False))
        print(i, round(time.monotonic() - start, 2), brief, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--tag", required=True)
    p.add_argument("--parent", required=True)
    p.add_argument("--seed", type=int, default=685193)
    p.add_argument("--generations", type=int, default=56)
    p.add_argument("--pop", type=int, default=108)
    p.add_argument("--elite", type=int, default=12)
    p.add_argument("--init")
    p.add_argument("--reserve", type=float, default=0.012)
    p.add_argument("--sigma", type=float, default=0.11)
    a = p.parse_args()
    if not V5.is_dir() or not 2 <= a.elite < a.pop or not 0.0 <= a.reserve <= 0.08:
        p.error("Use the original L40 workspace and a valid population")
    train(a)
