"""J001 bench calibration: place both main wheels and the lowest guide on the flat test tile."""

import math

import mujoco as mj
import numpy as np
import torch

from shu_train.wheelleg.direct_spawn import DIRECT_JOINT_NAMES, direct_coordinates, direct_length_range


def calibration_pose(player):
    # motor_sysid/robot_config.h: long-end logical angles; 1127 identified CAD = alpha_zero - logical.
    hip, crank = 0.428652864, 2.8962214893085307 - 1.011069236
    idx = [DIRECT_JOINT_NAMES.index(f"left_{j}_joint") for j in ("hip", "crank")]

    def joints(length, angle):
        L = torch.full((1, 2), length, dtype=torch.float64)
        return direct_coordinates(L, torch.full_like(L, angle))[0][0].numpy()

    lo, hi = direct_length_range()
    for _ in range(36):
        length = (lo + hi) / 2
        front, rear = joints(length, 0.0)[idx]
        if rear - front < crank - hip:
            lo = length
        else:
            hi = length
    q = player.birth_q.copy()
    all_q = joints(length, hip - front)
    np.testing.assert_allclose(all_q[idx], [hip, crank], atol=1e-7, rtol=0)
    q[player.joint_q] = all_q
    model = player.model
    tmp = mj.MjData(model)
    tile = model.geom("course_flat_0").id
    floor = model.geom("ground").id
    bodies = model.geom_bodyid
    colliders = np.flatnonzero((bodies != 0) & (model.geom_contype != 0))
    guides = [g for g in colliders if model.body(bodies[g]).name.startswith("guide_roller_")]
    wheels = [g for g in colliders if bodies[g] in player.wheels]
    r = player.root_q
    # The mixed atlas keeps the reference ground plane 32 m below its flat tile.
    # Solve within mj_geomDistance's 1 m search range, then translate onto the tile.
    q[r : r + 3] = [*model.geom_pos[tile, :2], model.geom_pos[floor, 2] + 0.3]

    def gaps(pitch):
        q[r + 3 : r + 7] = [math.cos(pitch / 2), 0.0, math.sin(pitch / 2), 0.0]
        tmp.qpos[:] = q
        mj.mj_forward(model, tmp)
        return {g: mj.mj_geomDistance(model, tmp, floor, int(g), 1.0, None) for g in colliders}

    def diff(pitch):
        d = gaps(pitch)
        return min(d[g] for g in wheels) - min(d[g] for g in guides)

    lo, hi = -0.65, 0.65
    if not diff(lo) < 0 < diff(hi):
        raise ValueError("No supported rear-leg calibration pose near horizontal")
    for _ in range(32):
        pitch = (lo + hi) / 2
        if diff(pitch) < 0:
            lo = pitch
        else:
            hi = pitch
    d = gaps(pitch)
    bottom = min(d.values())
    if any(d[g] - bottom > 1e-4 for g in wheels) or min(d[g] for g in guides) - bottom > 1e-4:
        raise ValueError("Another collider obstructs the guide/main wheel support plane")
    q[r + 2] += model.geom_pos[tile, 2] + model.geom_size[tile, 2] - model.geom_pos[floor, 2] - bottom
    # Seed 0.01 mm of solver contact instead of floating at a roundoff-sized positive gap.
    q[r + 2] -= 1e-5
    return q
