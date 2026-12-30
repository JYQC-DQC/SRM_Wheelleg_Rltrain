"""P1's sustained contact/tilt rule for J001 stair episodes, with guide rollers exempt."""

import math

import mujoco
import numpy as np
import torch

from shu_train.wheelleg.safety import leaky_termination, numerical_failure

from . import j001_asset as asset

PARAMS = asset.SHARED["termination"]
STAIRS = ("step_", "stair_", "climb_2step_", "lip_step_", "two_step_", "shu_")


def lane_bounds(terrain, device) -> torch.Tensor:
    """Group adjacent treads. Include run-up and exit but exclude nearby non-stair routes."""
    lanes = {}
    for box in terrain.plateaus:
        if box.name.startswith(STAIRS):
            lo, hi = lanes.get(box.y_center, (box.x_min, box.x_max))
            lanes[box.y_center] = min(lo, box.x_min), max(hi, box.x_max)
    if not lanes:
        raise ValueError("No stairs in this arena")
    return torch.tensor([(lo - 2.5, hi + 2.5, y) for y, (lo, hi) in lanes.items()], device=device)


def on_stairs(pos: torch.Tensor, bounds: torch.Tensor) -> torch.Tensor:
    x, y = pos[..., 0:1], pos[..., 1:2]
    return ((x >= bounds[:, 0]) & (x <= bounds[:, 1]) & ((y - bounds[:, 2]).abs() <= 1.9)).any(-1)


def monitored_geoms(model: mujoco.MjModel) -> np.ndarray:
    # Only rolling bodies are exempt. Roller brackets and fixed gimbal are on base_link.
    robot = asset.GIMBAL["asset"]
    exempt = {model.body(name).id for name in (*robot["wheel_body_names"], *robot["guide_body_names"])}
    ids = model.geom_bodyid.copy()
    ids[np.isin(ids, list(exempt))] = -1
    return ids


def prepare(env) -> None:
    env.stair_bounds = lane_bounds(env.terrain, env.device)
    env.stair_active = torch.zeros(env.N, dtype=torch.bool, device=env.device)
    env.stair_failed = torch.zeros_like(env.stair_active)
    env.stair_counter = torch.zeros(env.N, device=env.device)
    env.stair_force = torch.zeros_like(env.stair_counter)
    if env.device.type == "cpu" and hasattr(env, "datas"):
        env.body_ids = monitored_geoms(env.base_m)
        env.body_net = np.zeros((env.base_m.nbody, 3))
        env.scratch_force = np.zeros(6)
    else:
        if not env._has_gpu_contact:
            raise RuntimeError("Warp contact reporting is required for stair training")
        env.body_ids = torch.as_tensor(monitored_geoms(env.mj_model), device=env.device, dtype=torch.long)
        env.body_net = torch.zeros((env.N, env.mj_model.nbody, 3), device=env.device)
        env.force_buf = torch.zeros((len(env._con_ar), 6), device=env.device)
        env.wp_forces = env.wp.from_torch(env.force_buf, dtype=env.wp.spatial_vector)
        env.wp_ids = env.wp.from_torch(env._con_ar, dtype=env.wp.int32)


def cpu_force(env) -> None:
    peak = env.stair_force.numpy()
    for i, d in enumerate(env.datas):
        net = env.body_net
        net.fill(0)
        for j, contact in enumerate(d.contact):
            a, b = env.body_ids[contact.geom]
            if not ((a == 0 and b > 0) or (b == 0 and a > 0)):
                continue
            mujoco.mj_contactForce(env.models[i], d, j, env.scratch_force)
            world = env.scratch_force[:3] @ contact.frame.reshape(3, 3)
            net[a + b] += world if a == 0 else -world
        peak[i] = np.maximum(peak[i], np.linalg.norm(net, axis=1).max())


def warp_force(env) -> None:
    # MuJoCo Warp decodes either friction cone, zeros unused contacts and rotates into world axes.
    wp = env.wp
    if env._external_capture:
        # The outer Warp capture already owns the torch stream. Wrapping it twice can
        # invalidate the capture before the next physics step.
        env.mjw.contact_force(env.wm, env.wd, env.wp_ids, True, env.wp_forces)
    else:
        env.stream.wait_stream(torch.cuda.current_stream(env.device))
        with wp.ScopedDevice(env.wp_device), wp.ScopedStream(env.wp_stream):
            env.mjw.contact_force(env.wm, env.wd, env.wp_ids, True, env.wp_forces)
        torch.cuda.current_stream(env.device).wait_stream(env.stream)
    a, b = env.body_ids[env._con_geom.clamp(0, env.mj_model.ngeom - 1).long()].unbind(-1)
    valid = ((a == 0) & (b > 0)) | ((b == 0) & (a > 0))
    world = env._con_wid.clamp(0, env.N - 1).long()
    body = torch.where(valid, a + b, 0)
    force = torch.where((a == 0)[:, None], env.force_buf[:, :3], -env.force_buf[:, :3])
    env.body_net.zero_().view(-1, 3).index_add_(0, world * env.mj_model.nbody + body, force)
    peak = env.body_net[:, 1:].norm(dim=-1).amax(dim=1)
    torch.maximum(env.stair_force, peak, out=env.stair_force)


def apply(env, state: tuple, reward, failed, hit) -> tuple:
    p, rot, v, w, q, qd = state
    on = env.stair_active
    # For ZYX, cos(roll) is Rzz / cos(pitch); compare without dividing at pitch +/-90.
    sin_pitch = rot[:, 2, 0]
    cos_pitch = torch.sqrt((1 - sin_pitch.square()).clamp_min(0))
    tilt = PARAMS["tilt_rad"]
    risk = (sin_pitch.abs() > math.sin(tilt)) | (rot[:, 2, 2] < math.cos(tilt) * cos_pitch)
    risk |= env.stair_force > PARAMS["contact_force_n"]
    ticks, sustained = leaky_termination(
        env.stair_counter, risk & on, env.mdp.control_dt, PARAMS["duration_s"], PARAMS["decay_s"]
    )
    env.stair_counter.copy_(ticks)
    env.stair_failed.copy_(on & sustained)
    numerical = numerical_failure(qd, v, w, asset.SHARED["numerical_safety"])
    numerical |= ~torch.isfinite(p).all(-1) | ~torch.isfinite(rot).all((1, 2)) | ~torch.isfinite(q).all(-1)
    numerical |= ~torch.isfinite(env.stair_force) | (p[:, 2] < -0.20) | (v.norm(dim=-1) > env.mdp.term_speed)
    actual = torch.where(on, sustained | numerical, failed)
    # Replace the upstream instantaneous charge once, including for terminal over-speed.
    reward = reward + env.mdp.rw.w_termination * env.mdp.control_dt * (actual.float() - failed.float())
    return reward, actual, hit & ~on


def install(trainer) -> None:
    class StairMDP(trainer.UniversalMDP):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.stair_bounds = lane_bounds(self.terrain, self.dev)

        def soft_termination(self, S, tz=0.008, tt=0.025):
            normal = super().soft_termination(S, tz, tt)
            # Imagination has no force counter. Keep the smooth clearance cost and attitude
            # gradients, but do not cut the return at every short contact or height discontinuity.
            return torch.where(on_stairs(S[0], self.stair_bounds), 0.0, normal)

    trainer.UniversalMDP = StairMDP
