"""Matched RapidWM terrain probes, collision geometry and online commands for J001 stair drills."""

from __future__ import annotations

import math
from dataclasses import dataclass
from importlib import import_module

import torch

from . import reference as ref

geo = import_module(f"{ref.PACKAGE}.terrain")


@dataclass(frozen=True)
class Course:
    name: str
    count: int
    rise: float
    tread: float
    lip: bool
    y: float

    @property
    def end(self) -> float:
        return (self.count - 1) * self.tread

    @property
    def top(self) -> float:
        return self.count * (self.rise - (0.05 if self.lip else 0))


# Representative P1 sections in metres. First two lanes bridge the gap to the native 4 cm steps.
COURSES = tuple(
    Course(f"shu_{h:02d}" + ("_lip" if lip else ""), n, h / 100, d / 100, lip, 52 + 5 * i)
    for i, (n, h, d, lip) in enumerate(
        (
            (6, 6, 35, False),
            (4, 8, 60, False),
            (5, 10, 70, False),
            (5, 12, 70, False),
            (5, 14, 70, False),
            (5, 16, 60, False),
            (5, 18, 60, False),
            (6, 20, 50, False),
            (6, 21, 50, False),
            (6, 20, 50, True),
        )
    )
)


def boxes() -> tuple:
    out = []
    for c in COURSES:
        for i in range(c.count):
            x = i * c.tread
            z = (i + 1) * c.top / c.count
            width = 16.0 if i == c.count - 1 else c.tread - (0.10 if c.lip else 0)
            out.append(geo.StepPlateau(f"{c.name}_step{i}", x + width / 2, c.y, width / 2, 1.8, z, "0.3 0.5 0.6 1"))
            if c.lip:
                out.append(geo.StepPlateau(f"{c.name}_edge{i}", x - 0.05, c.y, 0.05, 1.8, z + 0.05, "0.7 0.4 0.2 1"))
    return tuple(out)


def arena(robot, topo, table, device="cpu") -> tuple:
    j = robot.resolved_jump(table.z_stand, topo.chassis_bottom_offset)
    base, ramps, zones = geo.build_terrain_layout(j["step_heights"], "all", table.z_stand, robot.wheel_radius)
    surfaces = base + boxes()
    terrain = geo.ArenaTerrain(surfaces, device, ramps, zones, geo._ALL_PROBES_9, "all")
    path = geo.compile_robot_xml(
        robot, extra_worldbody_xml=geo.plateaus_to_xml_snippet(surfaces, ramps), extra_tag="shu_stairs_v1"
    )
    return terrain, path


PER_DIRECTION = 24
STEPS = 600


def commands(seed: int) -> torch.Tensor:
    g = torch.Generator().manual_seed(seed + 512)
    clips = torch.zeros(3, PER_DIRECTION, STEPS, 5)
    vx, height = torch.rand(2, 3, PER_DIRECTION, 1, generator=g)
    clips[0, :, :, 0] = 1 + vx[0]
    clips[0, :, :, 3] = 0.285 + 0.0298 * height[0]
    clips[1:, :, :, 0] = 1.5 + 0.5 * vx[1:]
    clips[2, :, :, 0].neg_()
    clips[1:, :, :, 3] = 0.18 + 0.12 * height[1:]
    clips[:, 1::5, :150, 2] = 0.6 * torch.rand(3, 5, 1, generator=g) - 0.3
    # Slow, stop and resume during a subset of descents, never insert a jump.
    clips[1:, ::4, 90:125, 0] *= 0.45
    clips[1:, ::4, 125:180, 0] = 0
    return clips.flatten(0, 1)


def build(original, prob: float, robot, task, topo, table, dev, seed: int) -> tuple:
    lib, _, _ = original(robot, task, topo, table, dev, seed)
    terrain, path = arena(robot, topo, table, dev)
    extra = commands(seed)
    names = lib.names + [f"stair{i}" for i in range(len(extra))]
    joined = type(lib)(
        torch.cat((lib.cmd, extra.flatten(0, 1).to(dev))),
        lib.clip_len.tolist() + [STEPS] * len(extra),
        device=dev,
        names=names,
    )
    joined.stair_start = len(lib.names)
    joined.stair_prob = prob
    joined.lanes = torch.tensor(
        [(c.y, c.count, c.tread, c.end, 0.1 if c.lip else 0) for c in COURSES], device=dev, dtype=torch.float32
    )
    return joined, terrain, path


def sample(env, batch: tuple) -> tuple:
    """Condition the reset on the command family. Device-only operations for CUDA graph replay."""
    _, _, pos, quat, vel, omega, q, qd = batch
    cmd = env.cmd
    u = torch.rand(11, env.N, device=env.device)
    stair = u[0] < cmd.stair_prob
    up = u[0] < cmd.stair_prob / 2
    reverse = ~up & (u[1] < 0.30)
    direction = (~up).long() + reverse.long()
    clip = cmd.stair_start + PER_DIRECTION * direction + (u[2] * PER_DIRECTION).long()
    lane = (u[3] * len(COURSES)).long()
    y, count, tread, end, lip = cmd.lanes[lane].unbind(1)
    mid = u[4] < 0.27
    offset = 0.70 + u[5] * 1.40
    entry = torch.where(up, -offset - lip, end + offset)
    # Stay on the flat part of an intermediate tread, including for a raised lip.
    x = torch.where(mid, torch.floor((count - 1) * u[6]) * tread + (tread - lip) * 0.5, entry)
    y = y + (u[7] - 0.5) * 0.48
    yaw = (~up & ~reverse).float() * math.pi + (u[8] - 0.5).clamp_min(0) * (u[9] - 0.5) * 1.5
    pose = torch.stack((torch.cos(yaw / 2), 0 * yaw, 0 * yaw, torch.sin(yaw / 2)), 1)
    idx = (u[10] * len(env._reset_z_table)).long()
    start = torch.stack((x, y, env._reset_z_table[idx] + env.terrain.ground_height(x, y)), 1)

    # The other 70% use flat drive/hold, spin, jump, sequences and the original obstacle zones.
    # Preserve the upstream air resets on the ordinary pool; never drop a vehicle onto a stair edge.
    r = (u[0] - cmd.stair_prob) / (1 - cmd.stair_prob)
    obstacle = r >= 6 / 7
    mode = torch.where(r < 2.5 / 7, 4, torch.where(r < 3.5 / 7, 2, torch.where(r < 5 / 7, 3, 1)))
    mode = torch.where(obstacle, torch.where(u[5] < 0.5, 0, 5), mode)
    ordinary = (u[2] * (cmd.stair_start // 6)).long() * 6 + mode
    f0 = cmd.clip_start[ordinary] + (u[3] * (cmd.clip_len[ordinary] - 400)).long()
    f0 = torch.where(mode == 1, cmd.clip_start[ordinary] + (u[3] * 4).long() * 400, f0)
    f = torch.where(stair, cmd.clip_start[clip], f0)
    old_h = env.terrain.ground_height(pos[:, 0], pos[:, 1])
    flat = torch.stack((pos[:, 0] * 0 - 28, pos[:, 1] * 0, pos[:, 2] - old_h), 1)
    m = stair[:, None]
    return (
        f,
        cmd.frame_bin[f],
        torch.where(m, start, torch.where(obstacle[:, None], pos, flat)),
        torch.where(m, pose, quat),
        torch.where(m, 0.0, vel),
        torch.where(m, 0.0, omega),
        torch.where(m, env._reset_q_table[idx], q),
        qd,
    )


def ascent_cost(mdp, state: tuple) -> torch.Tensor:
    """Reward wheel lift at the riser and upward body velocity just before impact."""
    p, R, v, _, q, _ = state
    wheels, _ = mdp.diff_fk(p, R, q)
    x, y, z = wheels.unbind(-1)
    height = mdp.terrain.ground_height
    below = height(x - 0.06, y)
    next_h = height(x + 0.18, y)
    rise = (next_h - below).clamp(0, 0.24)
    # The signed deficit keeps its gradient even before take-off, unlike clamped clearance.
    deficit = torch.nn.functional.softplus(next_h + mdp.robot_cfg.wheel_radius + 0.025 - z, beta=32)
    near = (rise / 0.06).clamp_max(1)
    preload = (height(x + 0.39, y) - height(x + 0.14, y)).clamp(0, 0.12) / 0.12
    vz_err = torch.nn.functional.softplus(1.35 - v[..., 2], beta=4).clamp_max(3)
    return (near * 60 * deficit).mean(-1) + 4 * preload.mean(-1) * vz_err


def install(trainer, prob: float, profile: str) -> dict[str, float]:
    from functools import partial

    trainer._build_cmd_and_terrain = partial(build, trainer._build_cmd_and_terrain, prob)
    if profile == "coverage":
        return {}
    weights = dict(w_climb_clear=2.4, w_climb_vz=1.6, w_stall=-0.65, w_drop_pitch=-3.0)
    if profile == "native":
        return weights

    class EdgeMDP(trainer.UniversalMDP):
        def _terrain_ahead_profile(self, p, H, h_g_center, vx_cmd):
            auto, near, h, fly, pit, drop = super()._terrain_ahead_profile(p, H, h_g_center, vx_cmd)
            active = (p[..., 1] > 49) & (vx_cmd.abs() > 0.25)
            sign = vx_cmd.sign()

            def delta(d):
                return (
                    self.terrain.ground_height(p[..., 0] + sign * d * H[..., 0, 0], p[..., 1] + sign * d * H[..., 1, 0])
                    - h_g_center
                )

            launch, ahead = delta(0.36), delta(0.55)
            climbing = active & (vx_cmd > 0)
            auto = auto | (climbing & (launch > 0.055))
            near = near | (climbing & (torch.maximum(launch, ahead) > 0.055))
            drop = drop | (active & (torch.minimum(launch, ahead) < -0.055))
            return auto, near, h, fly, pit, drop

        def reward(self, S, f, a, a_prev, terms=False, include_term=True, a_prev2=None):
            out = super().reward(S, f, a, a_prev, terms=terms, include_term=include_term, a_prev2=a_prev2)
            p, R, v, w = S[:4]
            # Only shape descending approach/landing. No absolute terrain coordinates go to the policy.
            direction = self.cmd.cmd_at(f)[..., 0].sign()
            dx = direction * R[..., 0, 0] * 0.45
            dy = direction * R[..., 1, 0] * 0.45
            height = self.terrain.ground_height
            dh = height(p[..., 0] - dx, p[..., 1] - dy) - height(p[..., 0] + dx, p[..., 1] + dy)
            gate = (p[..., 1] > 49).float() * torch.sigmoid((dh - 0.05) / 0.012)
            pitch_rate = (w * R[..., :, 1]).sum(-1)
            down = torch.nn.functional.softplus(-v[..., 2] - 0.9, beta=6)
            cost = self.control_dt * gate * (0.05 * pitch_rate.square() + 0.35 * down.square())
            ascent = torch.zeros_like(cost)
            if profile == "lift":
                climb = (p[..., 1] > 49) & (R[..., 0, 0] > 0) & (direction > 0)
                ascent = self.control_dt * climb.float() * ascent_cost(self, S)
            if terms:
                return out[0] - cost - ascent, dict(out[1], descent_cost=cost, ascent_cost=ascent)
            return out - cost - ascent

    trainer.UniversalMDP = EdgeMDP
    return weights
