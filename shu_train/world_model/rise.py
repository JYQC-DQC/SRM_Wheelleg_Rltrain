"""J001 prone starts from passive 1129 MuJoCo releases, outside the ordinary arena."""

from functools import lru_cache
from importlib import import_module

import mujoco as mj
import numpy as np
import torch

from shu_train.wheelleg.direct_spawn import DIRECT_JOINT_NAMES, direct_coordinates

from . import j001_asset as asset
from . import reference as ref
from .j001_actuator import IdentifiedDrive

# Training-only location on the infinite plane, away from the obstacle lanes.
# Actor observations have no world position. Table rows cycle BB, FF, FB, BF (left, right).
_X_M = -70.0
_GRACE_STEPS = 100


def _poses(n: int, seed: int) -> tuple[torch.Tensor, torch.Tensor]:
    spawn = asset.SHARED["shu_spawn"]
    g = torch.Generator().manual_seed(seed)

    # Keep each case invariant when a larger holdout suite is requested.
    samples = iter(torch.rand(n, 14, generator=g, dtype=torch.float64).split([2, 2, 2, 4, 2, 2], 1))

    def draw(key: str) -> torch.Tensor:
        lo, hi = spawn[key]
        return lo + (hi - lo) * next(samples)

    forward = torch.tensor([[False, False], [True, True], [True, False], [False, True]]).repeat(n // 4, 1)
    length = draw("recovery_length_m")
    drop = torch.where(forward, draw("recovery_forward_leg_height_m"), draw("recovery_rear_leg_height_m"))
    angle = torch.where(forward, -1.0, 1.0) * (drop / length).acos()
    return direct_coordinates(
        length,
        angle,
        active_qd=draw("leg_speed_rad_s").view(n, 2, 2),
        wheel_q=draw("wheel_angle_rad"),
        wheel_qd=draw("wheel_speed_rad_s"),
    )


@lru_cache(maxsize=4)
def _table(robot_id: str, n: int, seed: int) -> tuple[torch.Tensor, ...]:
    """Simulate the passive phase once. No disabled-actuator transitions enter the replay buffer."""
    from .j001 import prepare as prepare_model

    cfg = asset.load_robot(robot_id)
    xml = import_module(f"{ref.PACKAGE}.assets").compile_robot_xml(cfg)
    topo = asset.robot.RobotTopology.from_mj_model(mj.MjModel.from_xml_path(xml), cfg)
    model = prepare_model(xml, cfg, topo)
    rows = [mj.MjData(model) for _ in range(n)]
    (plane,) = np.flatnonzero(model.geom_type == mj.mjtGeom.mjGEOM_PLANE)
    geoms = np.flatnonzero((model.geom_bodyid != 0) & (model.geom_contype != 0))
    order = [DIRECT_JOINT_NAMES.index(name) for name in topo.joint_names]
    qa, va = np.array(topo.qpos_adr), np.array(topo.qvel_adr)
    act, slides = list(topo.act_joint_idx), list(topo.spring_idx)
    q, qd = _poses(n, seed)
    for i, d in enumerate(rows):
        d.qpos[:7] = [0, 0, 1, 1, 0, 0, 0]
        d.qpos[qa], d.qvel[va] = q[i, order].numpy(), qd[i, order].numpy()
        mj.mj_forward(model, d)
        gap = min(mj.mj_geomDistance(model, d, plane, gid, 2.0, None) for gid in geoms)
        d.qpos[2] += asset.SHARED["spawn_clearance_m"] - gap
        mj.mj_forward(model, d)
        if d.ncon or asset.robot._max_equality_err_mm(model, d) > cfg.reset.max_loop_err_mm:
            raise ValueError(f"Invalid ground release geometry in row {i}")

    drive = IdentifiedDrive(asset.TRAINING, n, "cpu", asset.Q_DEFAULT_LEG, asset.HIP_SIGN, asset.SHARED)
    # Zero motor current only. Direction load, wheel friction bias and springs remain active.
    drive.kp.zero_()
    drive.kd.zero_()
    drive.bias.zero_()
    drive.reset(torch.ones(n, dtype=torch.bool), q[:, order][:, act[:4]].float())
    action = torch.zeros(n, 6)
    ticks = round(asset.SHARED["shu_contact"]["release_s"] / cfg.sim.physics_dt)
    for _ in range(ticks):
        pos = torch.from_numpy(np.stack([d.qpos[qa] for d in rows])).float()
        vel = torch.from_numpy(np.stack([d.qvel[va] for d in rows])).float()
        tau, spring = drive.step(action, pos[:, act], vel[:, act], pos[:, slides], vel[:, slides])
        for i, d in enumerate(rows):
            model.dof_frictionloss[va[act[:4]]] = drive.hip_friction[i].numpy()
            d.ctrl[list(topo.policy_act_ids)] = tau[i].numpy()
            d.ctrl[list(topo.spring_act_ids)] = spring[i].numpy()
            mj.mj_step(model, d)
    p = torch.from_numpy(np.stack([d.qpos for d in rows])).float()
    v = torch.from_numpy(np.stack([d.qvel for d in rows])).float()
    if not torch.isfinite(p).all() or not torch.isfinite(v).all() or any(d.warning.number.any() for d in rows):
        raise ValueError("Unstable J001 passive release")
    return p[:, :3], p[:, 3:7], v[:, :3], v[:, 3:6], p[:, qa], v[:, va], drive.z, drive.previous_delta


def prepare(env) -> None:
    env.upright_ticks = torch.zeros_like(env.ep_step)
    env.rising = torch.zeros_like(env.ep_step, dtype=torch.bool)
    if not env.rise_prob or env.eval_mode:
        return
    env.rise_table = tuple(t.to(env.device) for t in _table(env.robot_cfg.id, 64, 11290))
    # stationary.stop_library holds the first half of the first stop clip at the nominal height.
    env.rise_start = env.cmd.clip_start[4] + 299
    hold = env.cmd.cmd[env.rise_start + torch.arange(501, device=env.device)]
    if not torch.allclose(hold, hold.new_tensor([0, 0, 0, env._nom_z, 0]).expand_as(hold)):
        raise ValueError("Rise training needs the nominal hold in stationary.stop_library")
    if env.mdp.guide:
        # A dedicated frame range ties replay rows to their initial hip angles without
        # adding anything to the observed command, state or deployable policy.
        env.mdp.release_actions = (
            env.rise_table[4][:, env.mdp.act_leg_idx] - env.mdp.q_default_leg
        ) / env.mdp.leg_act_scale
        env.mdp.short = (env._reset_q_table[0, env.mdp.act_leg_idx] - env.mdp.q_default_leg) / env.mdp.leg_act_scale
    env.rise_modes = torch.tensor([0, 0, 0, 0, 1, 2, 2, 3, 3], device=env.device)


def _place(env, mask: torch.Tensor, table: tuple[torch.Tensor, ...], index: torch.Tensor) -> None:
    pos, quat, vel, ang, q, qd, hysteresis, delta = (t[index] for t in table)
    if env.eval_mode:
        pos[:, :2] += env.state()[0][:, :2]
    else:
        pos[:, 0] += _X_M
    env._apply_masked_reset_to_sim(mask, pos, quat, vel, ang, q, qd)
    env.drive.z.copy_(torch.where(mask[:, None], hysteresis, env.drive.z))
    env.drive.previous_delta.copy_(torch.where(mask[:, None], delta, env.drive.previous_delta))
    env.rising.logical_or_(mask)


def reset(env, mask: torch.Tensor) -> None:
    env.upright_ticks.masked_fill_(mask, 0)
    env.rising.masked_fill_(mask, False)
    if not env.rise_prob or env.eval_mode:
        return
    selected = mask & (torch.rand(env.N, device=env.device) < env.rise_prob)
    mode = env.rise_modes[torch.randint(len(env.rise_modes), (env.N,), device=env.device)]
    index = torch.randint(len(env.rise_table[0]) // 4, (env.N,), device=env.device) * 4 + mode
    _place(env, selected, env.rise_table, index)
    start = env.cmd.clip_start[-64:][index] if env.mdp.guide else env.rise_start
    env.f.copy_(torch.where(selected, start, env.f))
    env.start_bin.copy_(torch.where(selected, env.cmd.frame_bin[env.f], env.start_bin))
    env._push_countdown.masked_fill_(selected, _GRACE_STEPS + 1)


def force(env, indices: torch.Tensor, *, seed: int = 11291) -> None:
    """Call after a fresh eval reset, before the observation history. -1 keeps an ordinary row."""
    indices = torch.as_tensor(indices, device=env.device, dtype=torch.long)
    if not env.eval_mode or indices.shape != (env.N,) or (indices < -1).any() or env.ep_step.any():
        raise ValueError("Expected fresh eval rows and one release index per environment")
    n = 4 * (int(indices.max()) // 4 + 1)
    if n:
        table = tuple(t.to(env.device) for t in _table(env.robot_cfg.id, n, seed))
        _place(env, indices >= 0, table, indices.clamp_min(0))


def protect(env, state, reward, failed, hit) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    if not env.rise_prob and not env.eval_mode:
        return reward, failed, hit
    p, rot, v, w, q, qd = state
    safe = (rot[:, 2, 2] >= env.mdp.term_tilt_cos) & (v.norm(dim=1) <= env.mdp.term_speed) & (p[:, 2] >= 0)
    for field in (p, v, w, q, qd):
        safe &= torch.isfinite(field).all(dim=1)
    # A single height crossing can precede clearance of the pitched chassis. Hand back after
    # 100 ms with the normal tests passing. Never restart the grace period within an episode.
    ready = (p[:, 2] >= env.robot_cfg.commands.height_range[0]) & ~hit & ~failed
    env.upright_ticks.copy_(torch.where(env.rising & ready, env.upright_ticks + 1, 0))
    env.rising.logical_and_(safe & (env.ep_step < _GRACE_STEPS) & (env.upright_ticks < 10))
    # Undo only the built-in termination charge for initial low/support states.
    reward = reward - (failed & env.rising).float() * env.mdp.rw.w_termination * env.mdp.control_dt
    return reward, failed & ~env.rising, hit & ~env.rising


def install(trainer, guide: float = 0.0) -> None:
    if guide:
        original = trainer._build_cmd_and_terrain

        def build(*args):
            cmd, terrain, path = original(*args)
            hold = cmd.cmd[cmd.clip_start[4] + torch.arange(299, 1299, device=cmd.device)]
            names = cmd.names + [f"release{i}" for i in range(64)]
            joined = type(cmd)(
                torch.cat((cmd.cmd, hold.repeat(64, 1))),
                cmd.clip_len.tolist() + [1000] * 64,
                device=cmd.device,
                names=names,
            )
            joined.stair_prob, joined.stair_start, joined.lanes = cmd.stair_prob, cmd.stair_start, cmd.lanes
            return joined, terrain, path

        trainer._build_cmd_and_terrain = build

    class RiseMDP(trainer.UniversalMDP):
        def reward(self, S, f, a, a_prev, terms=False, include_term=True, a_prev2=None):
            out = super().reward(S, f, a, a_prev, terms=terms, include_term=include_term, a_prev2=a_prev2)
            if not guide:
                return out
            # Encourage a short-leg PD reference during initial ground support only. No forced
            # action or extra actor input, and no reference shaping on jumping or stair episodes.
            clip = self.cmd.clip_id[f]
            age = f - self.cmd.clip_start[clip]
            row = clip - (len(self.cmd.names) - 64)
            initial = self.release_actions[row.clamp_min(0)]
            ref_action = torch.lerp(initial, self.short, (age.float() / 25).clamp_max(1).unsqueeze(-1))
            early = ((35 - age.float()) / 10).clamp(0, 1) * (row >= 0).float()
            cost = self.control_dt * guide * early * (a[..., :4] - ref_action).square().mean(-1)
            if terms:
                return out[0] - cost, dict(out[1], release_cost=cost)
            return out - cost

        def soft_termination(self, S, tz=0.008, tt=0.025):
            normal = super().soft_termination(S, tz, tt)
            # The actor's imagined rollout has no episode clock. Only in the isolated recovery
            # area, retain the tilt warning and the original differentiable clearance barrier.
            tilt = torch.sigmoid((max(self.term_tilt_cos, 0.788) - S[1][..., 2, 2]) / tt)
            return torch.where((S[0][..., 0] - _X_M).abs() < 4, tilt, normal)

    RiseMDP.guide = guide
    trainer.UniversalMDP = RiseMDP
