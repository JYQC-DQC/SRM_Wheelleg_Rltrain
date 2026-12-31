"""1129 guide-roller contact termination for the isolated cloud trainer and CPU judge."""

import mujoco
import numpy as np
import torch

from shu_train.wheelleg.safety import leaky_termination
from shu_train.world_model import j001, rise

PARAMS = j001.asset.GIMBAL["training"]["termination"]
GUIDES = j001.asset.GIMBAL["asset"]["guide_body_names"]
RULE = "guide_v1"
_stats = None
_installed = False


def stair_bounds(boxes, device):
    # The last SHU tread extends 16 m as an exit pad. End the exception at its riser
    # plus the robot's reach, not at the far edge of that pad or at episode reset.
    lanes = {}
    for box in boxes:
        if not box.name.startswith(("stair_", "shu_")):
            continue
        end = box.x_min if box.name.startswith("shu_") else box.x_max
        lo, hi = lanes.get((box.y_min, box.y_max), (box.x_min, end))
        lanes[box.y_min, box.y_max] = min(lo, box.x_min), max(hi, end)
    # The outer rollers are 0.2575 m from the root, radius 0.020 m.
    bounds = [(lo - 0.30, hi + 0.30, left, right) for (left, right), (lo, hi) in lanes.items()]
    return torch.tensor(bounds, device=device, dtype=torch.float32).reshape(-1, 4)


def on_flight(pos, bounds):
    x, y = pos[:, :1], pos[:, 1:2]
    return ((x >= bounds[:, 0]) & (x <= bounds[:, 1]) & (y >= bounds[:, 2]) & (y <= bounds[:, 3])).any(1)


def guide_ids(model):
    # 0 is the world, -1 excludes all other bodies, including the main wheels.
    ids = np.full(model.nbody, -1, dtype=np.int64)
    ids[0] = 0
    for i, name in enumerate(GUIDES, 1):
        ids[model.body(name).id] = i
    return ids[model.geom_bodyid]


def cpu_peak(model, data, ids, scratch):
    """Maximum per-roller norm of the vector sum of its world contacts on one 2 ms tick."""
    net = {}
    for k, contact in enumerate(data.contact):
        a, b = ids[contact.geom1], ids[contact.geom2]
        if (a == 0 and b > 0) or (b == 0 and a > 0):
            mujoco.mj_contactForce(model, data, k, scratch)
            force = scratch[:3] @ contact.frame.reshape(3, 3)
            body = a + b
            net[body] = net.get(body, 0.0) + (force if a == 0 else -force)
    return max((np.linalg.norm(v) for v in net.values()), default=0.0)


def warp_peak(env):
    # Reuse the world-frame forces already decoded by stair_contact.warp_force.
    # Contact slots past nacon can still contain a previous substep's geom and world IDs.
    a, b = env.guide_ids[env._con_geom.clamp(0, env.mj_model.ngeom - 1).long()].unbind(-1)
    valid = (env._con_ar < env._nacon[0]) & (((a == 0) & (b > 0)) | ((b == 0) & (a > 0)))
    body = torch.where(valid, a + b, 0)
    world = env._con_wid.clamp(0, env.N - 1).long()
    force = torch.where((a == 0)[:, None], env.force_buf[:, :3], -env.force_buf[:, :3])
    env.guide_net.zero_().view(-1, 3).index_add_(0, world * (len(GUIDES) + 1) + body, force)
    return env.guide_net[:, 1:].norm(dim=-1).amax(dim=1)


def advance(counter, peak_n, exempt, dt):
    risk = (peak_n > PARAMS["contact_force_n"]) & ~exempt
    return leaky_termination(counter, risk, dt, PARAMS["duration_s"], PARAMS["decay_s"])


def prepare(env):
    global _stats
    if env.robot_cfg.id != "shu_j001_1129" or env.decim != 5 or env.mdp.control_dt != 0.01:
        raise ValueError("Expected 1129 at 500/100 Hz")
    env.guide_bounds = stair_bounds(env.terrain.plateaus if env.terrain else (), env.device)
    env.guide_force = torch.zeros(env.N, device=env.device)
    env.guide_counter = torch.zeros_like(env.guide_force)
    env.guide_failed = torch.zeros_like(env.guide_force, dtype=torch.bool)
    if isinstance(env, j001.J001Warp):
        if not env.stair_contact:
            raise RuntimeError("Guide monitoring requires Warp world-frame contact reporting")
        env.guide_ids = torch.as_tensor(guide_ids(env.mj_model), device=env.device)
        env.guide_net = torch.zeros((env.N, len(GUIDES) + 1, 3), device=env.device)
    else:
        env.guide_ids = guide_ids(env.base_m)
        env.guide_scratch = np.empty(6)
    if env.eval_mode:
        # Each evaluation subprocess owns one batch. Stop recording at each route's first failure.
        env.guide_stats = _stats = dict(
            ended=torch.zeros_like(env.guide_failed),
            terminal=torch.zeros_like(env.guide_failed),
            peak=torch.zeros_like(env.guide_force),
            ticks=torch.zeros_like(env.guide_counter),
        )


def summary():
    if _stats is None:
        raise RuntimeError("No monitored evaluation batch")
    indices = _stats["terminal"].nonzero().flatten().tolist()
    return dict(
        cases=len(_stats["peak"]),
        contact_cases=int((_stats["peak"] > PARAMS["contact_force_n"]).sum()),
        terminations=len(indices),
        terminated_indices=indices,
        max_counter_s=float(_stats["ticks"].max()) / 100,
        max_force_n=float(_stats["peak"].max()),
    )


def finish(env, state, reward, failed, hit):
    exempt = env.rising | on_flight(state[0], env.guide_bounds)
    ticks, stop = advance(env.guide_counter, env.guide_force, exempt, env.mdp.control_dt)
    env.guide_counter.copy_(ticks)
    env.guide_failed.copy_(stop)
    if env.eval_mode:
        stats = env.guide_stats
        live = ~stats["ended"]
        peak = torch.where(live & ~exempt, env.guide_force, 0.0)
        torch.maximum(stats["peak"], peak, out=stats["peak"])
        torch.maximum(stats["ticks"], torch.where(live, ticks, 0.0), out=stats["ticks"])
        stats["terminal"] |= live & stop
        stats["ended"] |= failed | hit | stop
    # DriveSteps.step_core applies its original one-time penalty and builds term/done hereafter.
    return reward, failed, hit | stop


def install():
    """Only patch the J001 classes in this process, including already-defined CPU probe subclasses."""
    global _installed
    if _installed:
        return
    drive = j001.DriveSteps
    reset, place, step = drive.reset, drive._apply_masked_reset_to_sim, drive.step_core
    cpu = j001.J001CPU._step_physics_substep
    warp = j001.J001Warp.measure_contact
    protect = rise.protect

    def setup(env, *args, **kwargs):
        prepare(env)
        return reset(env, *args, **kwargs)

    def reset_rows(env, mask, *args, **kwargs):
        place(env, mask, *args, **kwargs)
        env.guide_counter.masked_fill_(mask, 0)
        env.guide_force.masked_fill_(mask, 0)
        env.guide_failed.masked_fill_(mask, False)

    def step_core(env, a):
        env.guide_force.zero_()
        return step(env, a)

    def cpu_step(env, policy_ctrl, spring_ctrl):
        cpu(env, policy_ctrl, spring_ctrl)
        peak = env.guide_force.numpy()
        for i, d in enumerate(env.datas):
            force = cpu_peak(env.models[i], d, env.guide_ids, env.guide_scratch)
            peak[i] = max(peak[i], force)

    def warp_step(env):
        warp(env)
        torch.maximum(env.guide_force, warp_peak(env), out=env.guide_force)

    def terminate(env, state, reward, failed, hit):
        # Use the same grace mask as all other contacts, including early handoff after recovery.
        return finish(env, state, *protect(env, state, reward, failed, hit))

    drive.reset, drive._apply_masked_reset_to_sim, drive.step_core = setup, reset_rows, step_core
    j001.J001CPU._step_physics_substep = cpu_step
    j001.J001Warp.measure_contact = warp_step
    rise.protect = terminate
    _installed = True
