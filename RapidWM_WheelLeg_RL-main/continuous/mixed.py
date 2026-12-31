"""Add P1 rough fields and grids to the existing J001 arena, command library and reset sampler."""

import json
import math
import random
from functools import partial
from pathlib import Path

import numpy as np
import torch

from shu_train.world_model import j001, stairs

from . import mixed_geometry as geometry
from .evaluate import MIXED_SEED as EVAL_SEED

geo = stairs.geo
N_CLIPS = 48


class MixedTerrain(geo.ArenaTerrain):
    def __init__(self, atlas, boxes, ramps, zones, device):
        super().__init__(boxes + atlas.grid_boxes, device, ramps, zones, geo._ALL_PROBES_9, "all")
        self.atlas = atlas
        self.fields = torch.as_tensor(atlas.rough, device=device, dtype=torch.float32).flatten()
        self.x0, self.y0 = (atlas.rough_xy[0] - np.array(geometry.SIZE) / 2).tolist()
        self.n, self.nx, self.ny = atlas.rough.shape
        self.cell = geometry.SPEC["rough"]["horizontal_scale"]
        centers = np.concatenate((atlas.rough_xy, atlas.grid_xy))
        z = np.concatenate((atlas.rough_z, np.zeros(self.n)))
        self.spawn_xyz = torch.as_tensor(np.column_stack((centers, z)), device=device, dtype=torch.float32)
        self.resets = torch.zeros(3, device=device, dtype=torch.long)

    @torch.no_grad()
    def ground_height(self, x, y):
        base = super().ground_height(x, y)
        # MJCF uses two triangles per cell, separated by the (0,0) to (1,1) diagonal.
        # Gather with bounded indices even on invalid imagined states or distant lanes.
        u = torch.nan_to_num((x - self.x0) / self.cell, nan=-1.0)
        v = torch.nan_to_num((y - self.y0) / self.cell, nan=-1.0)
        across = self.n * (self.nx - 1)
        inside = (u >= 0) & (u <= across) & (v >= 0) & (v <= self.ny - 1)
        u, v = u.clamp(0, across), v.clamp(0, self.ny - 1)
        i, j = u.long().clamp_max(across - 1), v.long().clamp_max(self.ny - 2)
        # Consecutive rough tiles share an edge but each stores its own boundary nodes.
        k = (i + i // (self.nx - 1)) * self.ny + j
        a, b = u - i, v - j
        h = self.fields[k] * (1 - torch.maximum(a, b)) + self.fields[k + self.ny + 1] * torch.minimum(a, b)
        h += self.fields[k + self.ny] * (a - b).relu() + self.fields[k + 1] * (b - a).relu()
        return torch.where(inside, h, base)


def arena(robot, topo, table, device="cpu", *, seed, rows):
    atlas = geometry.build(seed, rows)
    jump = robot.resolved_jump(table.z_stand, topo.chassis_bottom_offset)
    base, ramps, zones = geo.build_terrain_layout(jump["step_heights"], "all", table.z_stand, robot.wheel_radius)
    boxes = base + stairs.boxes()
    terrain = MixedTerrain(atlas, boxes, ramps, zones, device)
    path = geo.compile_robot_xml(
        robot,
        extra_worldbody_xml=geo.plateaus_to_xml_snippet(boxes, ramps) + atlas.world_xml + atlas.grid_xml,
        extra_asset_xml=atlas.asset_xml,
        extra_tag="shu_rough_grid_v1",
    )
    return terrain, path


def training_rows(seed):
    gen = random.Random(seed + 1129)
    return (gen.randrange(6), gen.randrange(6, 11), gen.randrange(11, geometry.ROWS))


def commands(seed):
    # Braking and reversing after ~4 m keeps both legs on the 12 m tile. No preview of events.
    rng = random.Random(seed + 2301)
    clips = []
    for i in range(N_CLIPS):
        speed = rng.uniform(1.0, 2.4) * (-1 if i % 2 else 1)
        length = round(rng.uniform(3.8, 4.3) * 100 / abs(speed))
        c = torch.zeros(2 * length + 110, 5)
        c[:, 3] = rng.uniform(0.16, 0.28)
        c[:length, 0] = speed
        c[length + 50 : -60, 0] = -speed
        if i % 4 < 2:
            # A short signed steering pulse, followed by the inverse on the return leg.
            pulse = rng.uniform(-1.25, 1.25)
            c[40:80, 2] = pulse
            c[-140:-100, 2] = -pulse
        clips.append(c)
    return clips


def add_commands(cmd, seed):
    # Insert after the 3 x 24 stair clips and before rise.install appends its 64 releases.
    clips = commands(seed)
    joined = type(cmd)(
        torch.cat((cmd.cmd, torch.cat(clips).to(cmd.device))),
        cmd.clip_len.tolist() + list(map(len, clips)),
        device=cmd.device,
        names=cmd.names + [f"mixed{i}" for i in range(len(clips))],
    )
    joined.stair_prob, joined.stair_start, joined.lanes = cmd.stair_prob, cmd.stair_start, cmd.lanes
    return joined


def reset_batch(env, batch, pool, rough, grid):
    f, bins, pos, quat, vel, omega, q, qd = batch
    cmd, terrain = env.cmd, env.terrain
    clip = cmd.clip_id[f]
    # Original AIO modes 0 and 5 start on obstacles. Preserve those, all stair drills
    # and the independent rise draw applied after this function.
    ordinary = (clip < cmd.stair_start) & (clip % 6 != 0) & (clip % 6 != 5)
    u = torch.rand(6, env.N, device=env.device)
    pick = u[0] * pool
    use = ordinary & (pick < rough + grid)
    tile = (u[1] * terrain.n).long() + (pick >= rough).long() * terrain.n
    xyz = terrain.spawn_xyz[tile]
    pose = (u[2] * len(env._reset_z_table)).long()
    xyz[:, :2] += (u[3:5].T - 0.5) * 0.9
    xyz[:, 2] += env._reset_z_table[pose]
    half = (u[5] - 0.5) * math.pi
    yaw = torch.stack((half.cos(), half * 0, half * 0, half.sin()), dim=1)
    mixed = cmd.stair_start + 3 * stairs.PER_DIRECTION + torch.randint(N_CLIPS, (env.N,), device=env.device)
    start = cmd.clip_start[mixed]
    m = use[:, None]
    return (
        torch.where(use, start, f),
        torch.where(use, cmd.frame_bin[start], bins),
        torch.where(m, xyz, pos),
        torch.where(m, yaw, quat),
        torch.where(m, 0.0, vel),
        torch.where(m, 0.0, omega),
        torch.where(m, env._reset_q_table[pose], q),
        qd,
    )


def install(seed, stair_prob, rise_prob, rough, grid):
    """Install before the J001 CLI binds stairs.build. Each recipe has a private process."""
    if seed == EVAL_SEED:
        raise ValueError("Reserved mixed-terrain evaluation seed")
    rows = training_rows(seed)
    pool = (1 - stair_prob - rise_prob) * 6 / 7
    if min(rough, grid) <= 0 or rough + grid >= pool:
        raise ValueError("Mixed resets must fit in the ordinary flat pool")
    original, sample, reset = stairs.build, stairs.sample, j001.DriveSteps.reset_masked
    stairs.arena = partial(arena, seed=seed, rows=rows)
    stats = dict(seed=seed, rows=rows, rough_share=rough, grid_share=grid)

    def build(*params):
        cmd, terrain, path = original(*params)
        stats["counts"] = terrain.resets
        return add_commands(cmd, seed), terrain, path

    def resample(env, batch):
        return reset_batch(env, sample(env, batch), pool, rough, grid)

    def count(env, mask, frames=None):
        reset(env, mask, frames)
        # Count only rows actually reset and still on these tiles after prone starts replace rows.
        y = env.qpos[:, 1]
        rough_y = env.terrain.spawn_xyz[0, 1]
        grid_y = env.terrain.spawn_xyz[env.terrain.n, 1]
        nr = (mask & ((y - rough_y).abs() < 0.5)).sum()
        ng = (mask & ((y - grid_y).abs() < 0.5)).sum()
        env.terrain.resets.add_(torch.stack((mask.sum(), nr, ng)))

    stairs.build, stairs.sample, j001.DriveSteps.reset_masked = build, resample, count

    def record(log_dir):
        total, r, g = stats["counts"].tolist()
        report = {k: v for k, v in stats.items() if k != "counts"}
        report.update(resets=total, rough_resets=r, grid_resets=g)
        (Path(log_dir) / "mixed.json").write_text(json.dumps(report, indent=2))
        print("[mixed]", report, flush=True)

    return record
