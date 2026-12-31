"""Closed-loop optimization after a real button pulse, with takeoff and first landing recorded separately."""

import argparse
import json
import random
import time

import numpy as np
import torch

from shu_train.world_model import reference, stairs

from . import drive, feedback, guide, population, refine
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE, load

DEV = population.DEVICE
D = 3 * feedback.LEAP_FEATURES
PRESS = 115
STEPS = 315


def pulses(cfg, table, topo, seed):
    """Vary height, approach and requested apex. All cases use the native button timing."""
    rng = random.Random(seed)
    jump = cfg.resolved_jump(table.z_stand, topo.chassis_bottom_offset)
    base = [(0.0, 0.2225), (0.0, 0.2225), (2.5, 0.2225), (2.5, 0.2225)]
    for lo, hi, sign in ((0, 0, 1), (0.75, 1.5, 1), (1.7, 2.3, 1), (2.2, 2.7, 1), (0.8, 1.8, -1), (1.8, 2.5, -1)):
        for _ in range(2):
            base.append((rng.uniform(lo, hi) * sign, rng.uniform(0.18, 0.275)))
    commands = torch.zeros(len(base), STEPS + 6, 5)
    for i, (vx, h) in enumerate(base):
        commands[i, :, 0] = vx
        commands[i, :, 3] = h
        apex = jump["peak_range"][0 if i in (0, 2) else 1] if i < 4 else rng.uniform(*jump["peak_range"])
        pulse = torch.zeros(60, 5)
        length = reference.command.inject_jump_pulse(
            pulse, 0, h, apex, h_crouch=jump["h_crouch"], h_land=jump["h_land"], air_steps=jump["air_steps"]
        )
        commands[i, PRESS : PRESS + length * 2, 3:] = pulse[:length, 3:].repeat_interleave(2, 0)
    # Prior to the button edge all five command frames remain unchanged.
    goals = commands[:, :STEPS].repeat(1, 1, 5)
    for h in range(1, 5):
        goals[:, PRESS:, 5 * h : 5 * (h + 1)] = commands[:, PRESS + h : STEPS + h]
    return goals


class Leap(population.Rollouts):
    def __init__(
        self, ev, pi, cfg, table, topo, pop, *, envelope=False, speed_cost=0.085, samples=pulses, dim=D, spawns=None
    ):
        pad = stairs.geo.StepPlateau("stair_far", 1, 52, 0.5, 1.8, 0.1, "0.3 0.5 0.6 1")
        goals = samples(cfg, table, topo, 0)
        n = pop * len(goals)
        env = population.gpu_plant(ev, cfg, n, STEPS, (pad,), spawns)
        super().__init__(pi, env, dim)
        self.pop = pop
        self.reps = len(goals)
        self.commands = goals.to(DEV).transpose(0, 1).contiguous()
        self.tick = torch.zeros((), device=DEV, dtype=torch.long)
        self.xpos = env.wp.to_torch(env.wd.xpos)
        self.wheel_ids = torch.tensor(env.topo.wheel_body_ids, device=DEV)
        self.start_xyz = torch.zeros(n, 3, device=DEV)
        self.peak = torch.zeros(n, device=DEV)
        self.air_ticks = torch.zeros_like(self.peak)
        self.takeoff = torch.zeros_like(self.peak)
        self.touchdown = torch.zeros_like(self.peak)
        self.hold = torch.zeros_like(self.peak)
        self.settled = torch.zeros_like(self.peak)
        self.top = torch.zeros_like(self.peak)
        self.span = torch.zeros_like(self.peak)
        self.total = torch.zeros(n, 6, device=DEV)
        self.peak_tilt = torch.zeros_like(self.peak)
        self.impact_speed = torch.zeros_like(self.peak)
        self.target = goals[:, 0, 0].to(DEV).repeat(pop)
        self.envelope = envelope
        self.speed_cost = speed_cost
        self.crossed = torch.zeros_like(self.failed)
        self.entry = torch.zeros_like(self.peak)
        self.exit = torch.zeros_like(self.peak)
        self.bounce = torch.zeros_like(self.peak)
        self.controlled = False
        if envelope:
            model = env.mj_model
            ids = np.flatnonzero((model.geom_bodyid != 0) & ((model.geom_contype | model.geom_conaffinity) != 0))
            self.ids = torch.as_tensor(ids, device=DEV)
            self.bounds = self.goal.new_tensor(model.geom_aabb[ids])
            self.geom_pos = env.wp.to_torch(env.wd.geom_xpos)
            self.geom_quat = env.wp.to_torch(env.wd.geom_xquat)

    def policy(self, hist, goal):
        active = self.commands.index_select(0, self.tick.view(1)).squeeze(0)
        goal.copy_(active.repeat(self.pop, 1))
        return feedback.leap_action(hist, goal, self.pi(hist, goal), self.params)

    def bounds_at_beam(self, center, radii, mat):
        return (center[:, :, 2] - radii[:, :, 2] < 0.309), radii[:, :, 0]

    def measure(self, out, obs):
        env = self.env
        p, R, v, w = env.state()[:4]
        wheels = self.xpos[:, self.wheel_ids, :]
        clearance = wheels[:, :, 2].amin(1) - env.robot_cfg.wheel_radius
        t = self.tick - PRESS
        self.start_xyz.copy_(torch.where(t == 0, out["s"][:, :3], self.start_xyz))
        active = (t >= 0) & (self.touchdown == 0)
        up = clearance > 0.010
        # Exclude early wheel lift during crouch even if the later extension leaves
        # the ground normally. Penalize the clearance before the positive takeoff.
        lifting = active & (self.takeoff == 0) & (v[:, 2] <= 0)
        pre = torch.where(lifting, clearance, 0.0)
        torch.maximum(self.bounce, pre, out=self.bounce)
        self.air_ticks.copy_(torch.where(active & up, self.air_ticks + 1, 0.0))
        launch = (self.air_ticks >= 3) & (self.takeoff == 0) & (v[:, 2] > 0)
        self.takeoff.copy_(torch.where(launch, t.float() - 2.0, self.takeoff))
        flying = active & (self.takeoff > 0)
        first = flying & (clearance <= 0.002)
        self.touchdown.copy_(torch.where(first, t.float(), self.touchdown))
        self.impact_speed.copy_(torch.where(first, out["s"][:, 9].abs(), self.impact_speed))
        self.peak.copy_(torch.where(flying, torch.maximum(self.peak, p[:, 2] - self.start_xyz[:, 2]), self.peak))
        self.top.copy_(torch.maximum(self.top, torch.where(flying, clearance, 0.0)))
        # Integrate distance at clearance, not just one high point. Discourage sideways tilting.
        self.span.add_((flying & (clearance > 0.315)) * 0.01 * (v[:, 0] * self.target.sign()).clamp(0.0, 3.5))
        if self.envelope:
            # Sweep a virtual beam across the actual collision envelopes. The actor
            # sees no beam or distance. Independent CPU tests still include the solid beam.
            mat = drive.rot.quat_to_mat(self.geom_quat[:, self.ids])
            center = self.geom_pos[:, self.ids] + (mat * self.bounds[None, :, None, :3]).sum(-1)
            radii = (mat.abs() * self.bounds[None, :, None, 3:]).sum(-1)
            low, x_radius = self.bounds_at_beam(center, radii, mat)
            along = (center[:, :, 0] - self.start_xyz[:, 0:1]) * self.target.sign()[:, None]
            leading = (along + x_radius).masked_fill(~low, -100).amax(1)
            trailing = along - radii[:, :, 0]
            rear = (along - x_radius).masked_fill(~low, 100).amin(1)
            self.entry.copy_(torch.where(active & ~self.crossed, torch.maximum(self.entry, leading), self.entry))
            self.crossed.logical_or_(flying & ~low.any(1))
            self.exit.copy_(torch.where(flying & self.crossed, torch.minimum(self.exit, rear), self.exit))
            self.exit.copy_(torch.where(first, torch.minimum(self.exit, trailing.amin(1)), self.exit))
        tilt = R[:, 2, 2].clamp(-1, 1).acos()
        torch.maximum(self.peak_tilt, tilt, out=self.peak_tilt)
        stable = (
            (self.touchdown > 0) & (v[:, 2].abs() < 0.25) & (tilt < 0.26) & (clearance < 0.004) & (env.guide_force <= 3)
        )
        self.hold.copy_(torch.where(stable, self.hold + 1, 0.0))
        self.settled.copy_(torch.where((self.hold >= 15) & (self.settled == 0), t.float(), self.settled))
        da = (out["a"] - out["a_prev"]).square().mean(1)
        dx = (p[:, :2] - self.start_xyz[:, :2]).norm(dim=1)
        self.total.add_(
            (t >= 0)
            * torch.stack(
                (
                    w[:, :2].square().sum(1),
                    da,
                    (t > 100) * (v[:, 0] - self.target).abs(),
                    (self.target == 0) * dx,
                    tilt.square(),
                    (env.guide_force > 3).float(),
                ),
                1,
            )
        )
        self.tick.add_(1)

    def solve(self, pop, goals):
        self.reset(pop.repeat_interleave(self.reps, 0))
        self.commands.copy_(goals.transpose(0, 1))
        self.target.copy_(goals[:, PRESS, 0].repeat(len(pop)))
        for x in (
            self.tick,
            self.start_xyz,
            self.peak,
            self.air_ticks,
            self.takeoff,
            self.touchdown,
            self.hold,
            self.settled,
            self.top,
            self.span,
            self.total,
            self.peak_tilt,
            self.impact_speed,
            self.crossed,
            self.entry,
            self.bounce,
        ):
            x.zero_()
        self.exit.fill_(100.0)
        for _ in range(STEPS):
            self.runner()
        omega, rate, track, drift, angle, guide_time = self.total.unbind(1)
        failed = self.failed | (self.exceeded != 0) | (self.takeoff < 1) | (self.touchdown <= 0) | (self.settled <= 0)
        if self.controlled:
            failed |= (self.bounce > 0.008) | (self.takeoff < 15) | (self.peak < 0.25)
        moving = self.target.abs() >= 1.7
        loss = 20.0 * failed.float() + self.speed_cost * self.takeoff + 0.009 * self.settled
        loss -= (
            9.0 * self.peak.clamp_max(0.65) + 4.0 * self.top.clamp_max(0.63) + 2.6 * moving * self.span.clamp_max(1.30)
        )
        loss += 1.9 * self.peak_tilt + 2.7 * (self.peak_tilt - 0.38).relu() + 0.60 * track / 100 + 0.075 * rate / 200
        loss += (
            0.14 * (omega / 200).sqrt() + 0.008 * guide_time + 0.035 * drift + 0.15 * (self.impact_speed - 2.7).relu()
        )
        if self.envelope:
            margin = torch.where(self.crossed & (self.touchdown > 0), self.exit - self.entry - 0.35, -0.40).clamp(
                -0.40, 0.52
            )
            loss -= 12.0 * margin * (self.target > 1.9)
            loss += 8.0 * (0.33 - self.peak).relu() + 0.25 * (self.takeoff - 27).relu()
            loss += 0.8 * (self.settled > 145)
            self.span.copy_(margin)
        if self.controlled:
            loss += (self.bounce - 0.002).relu() * 150 + 0.45 * (self.takeoff - 27).relu()
            loss += (self.impact_speed - 3.3).relu() * 1.2 + 30.0 * (0.335 - self.peak).relu()
        z = loss.nan_to_num(30.0, 30.0, 30.0).view(self.pop, self.reps)
        quality = z.mean(1) + 0.13 * z.topk(3, 1).values.mean(1)
        info = torch.stack(
            (self.takeoff, self.peak, self.top, self.span, self.peak_tilt, self.settled, failed.float()), 1
        )
        return quality, info.view(self.pop, self.reps, 7)


@torch.no_grad()
def train(args):
    import mujoco

    from shu_train.world_model import j001

    torch.set_num_threads(1)
    guide.install()
    source = refine.source(args.parent)
    ev, pi, cfg, _ = load(source, DEV)
    flat = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(flat, cfg)
    table = j001.asset.make_reset_table(flat, cfg, topo)
    engine = Leap(ev, pi, cfg, table, topo, args.pop, envelope=args.envelope, speed_cost=args.speed_cost)
    engine.controlled = args.controlled
    gen = torch.Generator(device=DEV).manual_seed(args.seed)
    center = torch.zeros(D, device=DEV)
    std = torch.full_like(center, args.sigma)
    if args.init:
        initial = json.loads((PROBE / args.init).read_text())
        center.copy_(center.new_tensor(initial["center"]))
    floor = 0.06 * std
    dest = PROBE / args.tag
    dest.mkdir(exist_ok=False)
    for i in range(args.generations):
        if (ROOT / "STOP").exists():
            break
        begin = time.monotonic()
        goals = pulses(cfg, table, topo, args.seed + i).to(DEV)
        pop = population.sample_cem(center, std, args.pop, gen)
        loss, stats = engine.solve(pop, goals)
        best = int(loss.argmin())
        center, std = population.update_cem(pop, loss, center, std, floor, args.elite)
        brief = []
        for k in (0, 1, best):
            result = stats[k]
            row = [
                loss[k],
                result[:, 0].mean(),
                result[1, 1],
                result[3, 1],
                result[3, 3],
                result[:, 4].mean(),
                result[:, 5].mean(),
                result[:, 6].sum(),
            ]
            brief.append([round(float(value), 4) for value in row])
        print(i, round(time.monotonic() - begin, 2), brief, flush=True)
        save = dict(
            epoch=i,
            seed=args.seed,
            parent=str(source),
            base_center_best=brief,
            weights=pop[best].tolist(),
            center=center.tolist(),
            std=std.tolist(),
        )
        (dest / f"iter_{i:03d}.json").write_text(json.dumps(save, allow_nan=False))
    print("complete", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--parent", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--seed", type=int, default=168924)
    parser.add_argument("--generations", type=int, default=48)
    parser.add_argument("--pop", type=int, default=112)
    parser.add_argument("--elite", type=int, default=13)
    parser.add_argument("--sigma", type=float, default=0.16)
    parser.add_argument("--init")
    parser.add_argument("--envelope", action="store_true")
    parser.add_argument("--controlled", action="store_true")
    parser.add_argument("--speed_cost", type=float, default=0.085)
    args = parser.parse_args()
    if not V5.is_dir():
        parser.error("Original L40 workspace only")
    train(args)
