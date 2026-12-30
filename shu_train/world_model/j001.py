"""J001 identified simulation for the isolated RapidWM process."""

from __future__ import annotations

from functools import partial
from importlib import import_module

import numpy as np
import torch

from . import j001_asset as asset
from . import reference as ref
from . import rise, stair_contact
from .j001_actuator import IdentifiedDrive, configure_losses

base = import_module(f"{ref.PACKAGE}.sim_base")
cpu = import_module(f"{ref.PACKAGE}.env_cpu")
warp = import_module(f"{ref.PACKAGE}.env_warp")


def prepare(xml_path, cfg, topo):
    m = base.prepare_mj_model(xml_path, cfg, topo)
    configure_losses(m, asset.TRAINING)
    if topo.n_spring != 2 or cfg.sim.decimation != 5 or m.neq != 6:
        raise ValueError("Expected two spring sliders, 5 PD ticks per action and 6 pin closures")
    return m


class DriveSteps:
    rise_prob = 0.0
    stair_contact = False

    def reset(self, env_ids=None, frames=None):
        self.drive = IdentifiedDrive(
            asset.TRAINING, self.N, self.device, self.mdp.q_default_leg, asset.HIP_SIGN, asset.SHARED
        )
        if not self.eval_mode:
            self.max_episode_steps = 1000
        if not self.eval_mode and getattr(self.cmd, "stair_prob", 0):
            self.step_spawn_prob = 1.0
        if self.stair_contact:
            stair_contact.prepare(self)
        rise.prepare(self)
        super().reset(env_ids, frames)

    def reset_masked(self, mask: torch.Tensor, frames: torch.Tensor | None = None) -> None:
        super().reset_masked(mask, frames)
        rise.reset(self, mask)

    def _sample_reset_batch(self, frames=None):
        batch = super()._sample_reset_batch(frames)
        if not self.eval_mode and frames is None and getattr(self.cmd, "stair_prob", 0):
            from .stairs import sample

            return sample(self, batch)
        return batch

    def _apply_masked_reset_to_sim(self, mask, root_pos, root_quat, root_vel_world, root_ang_body, q_joints, qd_joints):
        super()._apply_masked_reset_to_sim(
            mask, root_pos, root_quat, root_vel_world, root_ang_body, q_joints, qd_joints
        )
        self.drive.reset(mask, q_joints[:, self.mdp.act_leg_idx])
        if self.stair_contact:
            active = stair_contact.on_stairs(root_pos, self.stair_bounds)
            self.stair_active.copy_(torch.where(mask, active, self.stair_active))
            self.stair_counter.masked_fill_(mask, 0)
            self.stair_force.masked_fill_(mask, 0)
            self.stair_failed.masked_fill_(mask, False)

    def step_core(self, a: torch.Tensor) -> dict[str, torch.Tensor]:
        # Adapted from RapidWM sim_base.BaseWheelEnv.step_core, normal all-in-one path.
        # Actuators receive shaft torques and slider forces, bypassing the reference position servo.
        a = a.clamp(-self.action_clip, self.action_clip)
        s = self.state()
        f, prev = self.f.clone(), self.a_prev.clone()
        self._maybe_push_masked(s)
        self._begin_step_contact_monitor()
        if self.stair_contact:
            self.stair_force.zero_()
        for _ in range(self.decim):
            q, qd, slider = self._read_act_and_spring_q_qd()
            motors, springs = self.drive.step(a, q, qd, slider, self.slider_velocity())
            self.write_friction()
            self._step_physics_substep(motors, springs)
            if self.stair_contact:
                self.measure_contact()
        s1 = self.state()
        f1 = torch.minimum(f + 1, self.cmd.clip_end[self.cmd.clip_id[f]])
        hit = self._get_step_contact_hit()
        rew = self.mdp.reward(s1, f1, a, prev, a_prev2=self.a_prev2)
        failed = self.mdp.termination(s1)
        if self.stair_contact:
            rew, failed, hit = stair_contact.apply(self, s1, rew, failed, hit)
        rew, failed, hit = rise.protect(self, s1, rew, failed, hit)
        rew = rew + self.mdp.rw.w_termination * self.mdp.control_dt * (hit & ~failed).float()
        term = failed | hit
        self.ep_step.add_(1)
        done = term | (self.ep_step >= self.max_episode_steps) | (f1 >= self.cmd.clip_end[self.cmd.clip_id[f]])
        self.ep_disc_ret.add_((self.gamma ** (self.ep_step.float() - 1.0)) * rew)
        self.ep_ret.add_(rew)
        self.a_prev2.copy_(prev)
        self.a_prev.copy_(a)
        self.f.copy_(f1)
        return dict(
            s=base.flatten_state(s),
            s1=base.flatten_state(s1),
            a=a,
            a_prev=prev,
            r=rew,
            done=done,
            term=term,
            contact_hit=hit,
            f=f,
            xi=self.xi.clone(),
        )


class J001CPU(DriveSteps, cpu.CpuWheelEnv):
    measure_contact = stair_contact.cpu_force

    def _init_per_env_models(self) -> None:
        super()._init_per_env_models()
        self.slider_idx = self.v_adr_np[list(self.topo.spring_idx)]

    def slider_velocity(self) -> torch.Tensor:
        return torch.from_numpy(np.stack([d.qvel[self.slider_idx] for d in self.datas])).to(self.device, torch.float32)

    def write_friction(self) -> None:
        friction = self.drive.hip_friction.detach().cpu().numpy()
        for m, fc in zip(self.models, friction, strict=True):
            m.dof_frictionloss[self.act_v_adr_np[:4]] = fc


class J001Warp(DriveSteps, warp.WarpWheelEnv):
    measure_contact = stair_contact.warp_force

    def _apply_startup_dr(self) -> None:
        super()._apply_startup_dr()
        self.slider_idx = self.v_adr[list(self.topo.spring_idx)]
        warp._expand_wp_fields(self.wm, self.N, ("dof_frictionloss",))
        self.losses = self.wp.to_torch(self.wm.dof_frictionloss)
        if self.losses.shape[0] != self.N:
            raise RuntimeError("Warp requires independent friction loss arrays for all worlds")

    def slider_velocity(self) -> torch.Tensor:
        return self.qvel[:, self.slider_idx]

    def write_friction(self) -> None:
        self.losses[:, self.act_v_adr[:4]] = self.drive.hip_friction


def train_clips(original, *, online_goals: bool = False, **kwargs):
    # The upstream jump and switch times are indexed at 50 Hz. Repeat each target for two 100 Hz actions.
    if kwargs.pop("control_dt") != 0.01:
        raise ValueError("Expected 100 Hz J001 policy")
    device = kwargs.pop("device")
    src = original(device="cpu", control_dt=0.02, **kwargs)
    library = OnlineCommands if online_goals else ref.command.CommandLib
    return library(src.cmd.repeat_interleave(2, dim=0), (src.clip_len * 2).tolist(), device=device, names=src.names)


def suite(original, robot, z_stand: float, terrain, jcfg: dict, steps: int = 505) -> tuple:
    n = max(205, (steps + 1) // 2)
    clips, lengths, names, spawns, kinds = ref.evaluation_suite(original, robot, z_stand, terrain, jcfg, steps=n)
    cmd = clips.reshape(len(names), n, 5).repeat_interleave(2, dim=1)[:, :steps]
    return cmd.flatten(0, 1), [steps] * len(names), names, spawns, kinds


class OnlineCommands(ref.command.CommandLib):
    """Only a jump that has already been requested can supply future height and phase."""

    def __init__(self, cmd, clip_lens, device="cpu", names=None):
        super().__init__(cmd, clip_lens, device, names)
        crouch = self.cmd[:, 4] == 0.5
        onset = crouch & ~crouch.roll(1)
        onset[self.clip_start] = crouch[self.clip_start]
        idx = torch.arange(len(cmd), device=self.device)
        self.last_press = torch.where(onset, idx, -1).cummax(0).values

    def goal(self, f: torch.Tensor, K: int) -> torch.Tensor:
        future = self.future_frames(f, K)
        current = future[:, 0]
        held = self.cmd[current, None, :].expand(-1, K, -1).clone()
        press = self.last_press[current]
        # 10 crouch + 16 airborne + 19 landing frames, each held for two 100 Hz actions.
        active = (press >= self.clip_start[self.clip_id[current]]) & (current < press + 90)
        # If a new button press interrupts the tail of a pulse, never preview the next press.
        available = (self.last_press[future] == press[:, None]) & (future < press[:, None] + 90)
        last = current + available.sum(dim=1).clamp_min(1) - 1
        heights = self.cmd[torch.minimum(future, last[:, None]), 3:]
        held[..., 3:] = torch.where(active[:, None, None], heights, held[..., 3:])
        return held.flatten(1)


def install(trainer, evaluation, *, online_goals: bool = False) -> None:
    # CLI-only binding. Leave the original checkout, PPO and reference entry points intact.
    trainer.load_robot_config = asset.load_robot
    evaluation.robot_config_from_dict = asset.checkpoint_robot
    trainer.calibrate_reset_table = evaluation.calibrate_reset_table = asset.make_reset_table
    cpu.prepare_mj_model = warp.prepare_mj_model = prepare
    trainer.CpuWheelEnv = evaluation.CpuWheelEnv = J001CPU
    warp.WarpWheelEnv = J001Warp
    ref.command.BIN_FRAMES = 100
    lib = ref.command.CommandLib
    lib.random_all_in_one = staticmethod(partial(train_clips, lib.random_all_in_one, online_goals=online_goals))
