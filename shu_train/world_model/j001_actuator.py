"""J001 nominal output-shaft model. Tick inputs are LF, LR, RF, RR, L wheel, R wheel."""

from pathlib import Path

import mujoco as mj
import numpy as np
import torch
import yaml


def configure_losses(model: mj.MjModel, training: dict) -> None:
    """Replace the XML/implicit drives before allocating MuJoCo or Warp data."""
    hip, wheel, passive = training["hip"], training["wheel"], training["passive"]
    model.opt.timestep = training["timing"]["physics_dt_s"]
    model.actuator_gaintype[:] = mj.mjtGain.mjGAIN_FIXED
    model.actuator_biastype[:] = mj.mjtBias.mjBIAS_NONE
    model.actuator_gainprm[:] = 0
    model.actuator_gainprm[:, 0] = 1
    model.actuator_biasprm[:] = 0
    # The drive clips motor commands before adding passive torques and forces.
    model.actuator_ctrllimited[:] = False
    model.actuator_forcelimited[:] = False
    model.jnt_actfrclimited[model.actuator_trnid[:, 0]] = False
    for i, side in enumerate(("left", "right")):
        for j, part in enumerate(("hip", "crank"), start=2 * i):
            dof = model.joint(f"{side}_{part}_joint").dofadr[0]
            model.dof_armature[dof] = hip["hip_armature_kg_m2"][j]
            model.dof_damping[dof] = hip["hip_viscous_nm_s_rad"][j]
            model.dof_frictionloss[dof] = hip["hip_coulomb_nm"][j] + hip["hip_stribeck_delta_nm"][j]
        knee = model.joint(f"{side}_knee_joint").dofadr[0]
        model.dof_frictionloss[knee] = passive["knee_coulomb_nm"][i]
        model.dof_damping[knee] = passive["knee_viscous_nm_s_rad"][i]
        for part in ("rear_link", "front_link", "parallel_link", "spring_rod"):
            model.dof_damping[model.joint(f"{side}_{part}_joint").dofadr[0]] = passive["link_viscous_nm_s_rad"]
        model.dof_damping[model.joint(f"{side}_spring_barrel_joint").dofadr[0]] = 0

        # Project the CAD inertia onto the actual axle and shift from CoM to the hinge.
        body = model.body(f"{side}_drive_wheel")
        joint = model.joint(f"{side}_drive_wheel_joint")
        rotation = np.empty(9)
        mj.mju_quat2Mat(rotation, body.iquat)
        axial = (rotation.reshape(3, 3).T @ joint.axis) ** 2 @ body.inertia
        axial += body.mass[0] * np.linalg.norm(np.cross(body.ipos - joint.pos, joint.axis)) ** 2
        extra = wheel["wheel_total_inertia_kg_m2"][i] - axial
        if extra < 0:
            raise ValueError(f"{side} wheel: identified inertia below CAD axial inertia {axial} kg m²")
        dof = joint.dofadr[0]
        model.dof_armature[dof] = extra
        model.dof_frictionloss[dof] = np.mean(wheel["wheel_coulomb_pos_neg_nm"][i])
        model.dof_damping[dof] = wheel["wheel_viscous_nm_s_rad"][i]
    mj.mj_setConst(model, mj.MjData(model))


class IdentifiedDrive:
    def __init__(
        self,
        training: dict,
        num_envs: int,
        device: torch.device | str,
        q_default_leg: torch.Tensor,
        hip_sign: torch.Tensor,
        shared: dict | None = None,
    ) -> None:
        if shared is None:
            path = Path(__file__).parents[1] / "config" / "robot.yaml"
            shared = yaml.safe_load(path.read_text(encoding="utf-8"))["training"]
        hip, wheel, spring = training["hip"], training["wheel"], training["spring"]
        dt = training["timing"]["physics_dt_s"]
        if not all(0 <= delay <= dt for delay in hip["hip_delay_s"]) or min(hip["hip_tau_s"]) <= 0:
            raise ValueError("J001 expects positive hip_tau_s and hip_delay_s within a single physics tick")
        self.filtered = torch.zeros(num_envs, 4, device=device, dtype=torch.float32)
        self.previous_command = torch.zeros_like(self.filtered)
        self.hip_friction = torch.empty_like(self.filtered)
        self.z = torch.zeros(num_envs, 2, device=device, dtype=torch.float32)
        self.previous_delta = torch.zeros_like(self.z)
        tensor = self.filtered.new_tensor
        self.default = torch.as_tensor(q_default_leg, device=device, dtype=torch.float32).reshape(4)
        self.sign = torch.as_tensor(hip_sign, device=device, dtype=torch.float32).reshape(4)
        self.fc = tensor(hip["hip_coulomb_nm"])
        self.delta_fc = tensor(hip["hip_stribeck_delta_nm"])
        self.vs = tensor(hip["hip_stribeck_speed_rad_s"])
        self.hip_friction.copy_(self.fc + self.delta_fc)
        self.gain = tensor(hip["torque_gain"])
        self.bias = tensor(hip["torque_bias_nm"])
        tau, delay = tensor(hip["hip_tau_s"]), tensor(hip["hip_delay_s"])
        self.old_decay = torch.exp(-delay / tau)
        self.new_decay = torch.exp(-(dt - delay) / tau)
        self.old_fraction, self.tau_over_dt = delay / dt, tau / dt
        self.width = spring["direction_width_rad"]
        self.direction_bias = tensor(spring["direction_bias_nm"])
        self.amplitude = tensor(spring["direction_amplitude_nm"])
        self.f20 = tensor(spring["f20_n"])
        self.stiffness = tensor(spring["stiffness_n_m"])
        self.extension_ref = spring["reference_extension_m"]
        self.damping = tensor(spring["damping_n_s_m"])
        self.spring_limit = tensor(shared["spring"]["force_limit_n"])
        # Solver friction is symmetric. This bias shifts the interval to [-Fc+, Fc-].
        positive, negative = tensor(wheel["wheel_coulomb_pos_neg_nm"]).unbind(1)
        self.wheel_bias = (negative - positive) * 0.5 * tensor(shared["wheel_rim_sign"])
        self.wheel_speed_limit = shared["wheel_speed_limit_rad_s"]
        legs = (0, 1, 3, 4)
        margin, cap = shared["joint_target_margin_rad"], shared["leg_target_abs_limit_rad"]
        self.lower = (tensor([shared["joint_lower_rad"][i] for i in legs]) + margin).clamp_min(-cap)
        self.upper = (tensor([shared["joint_upper_rad"][i] for i in legs]) - margin).clamp_max(cap)

        def ordered(key: str) -> torch.Tensor:
            return tensor([training["policy"][key][i] for i in (*legs, 2, 5)])

        self.scale = ordered("action_scales")
        self.kp, self.kd = ordered("kp")[:4], ordered("kd")
        self.limits = ordered("torque_limit_nm")
        self.limits[4:].clamp_max_(wheel["current_limited_torque_nm"])

    def _delta(self, q: torch.Tensor) -> torch.Tensor:
        fw = self.sign * q
        return fw[:, ::2] - fw[:, 1::2]

    def reset(self, mask: torch.Tensor, hip_q: torch.Tensor) -> None:
        reset = mask[:, None]
        self.filtered.masked_fill_(reset, 0)
        self.previous_command.masked_fill_(reset, 0)
        self.z.masked_fill_(reset, 0)
        self.previous_delta.copy_(torch.where(reset, self._delta(hip_q), self.previous_delta))

    def step(
        self,
        action: torch.Tensor,
        q: torch.Tensor,
        qd: torch.Tensor,
        spring_q: torch.Tensor,
        spring_qd: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Return [N,6] effort (N·m), [N,2] axial force (N). Copy hip_friction to solver before stepping."""
        target = self.scale * action
        hip_q, hip_v = q[:, :4], qd[:, :4]
        reference = (self.default + target[:, :4]).clamp(self.lower, self.upper)
        pd = self.kp * (reference - hip_q) - self.kd[:4] * hip_v
        command = (self.gain * pd + self.bias).clamp(-self.limits[:4], self.limits[:4])
        # Analytic mean over the delayed old hold and the new hold within this 2 ms tick.
        mid = self.previous_command + self.old_decay * (self.filtered - self.previous_command)
        end = command + self.new_decay * (mid - command)
        mean = (
            command + self.old_fraction * (self.previous_command - command) + self.tau_over_dt * (self.filtered - end)
        )
        self.filtered.copy_(end)
        self.previous_command.copy_(command)
        self.hip_friction.copy_(self.fc + self.delta_fc * torch.exp(-((hip_v / self.vs) ** 2)))

        delta = self._delta(hip_q)
        change = delta - self.previous_delta
        self.z.add_(torch.atan2(change.sin(), change.cos()) / self.width).clamp_(-1, 1)
        self.previous_delta.copy_(delta)
        u = self.direction_bias + self.amplitude * self.z
        hip = mean + torch.stack((-u, u), -1).flatten(1) * self.sign
        # J001 MJCF slide reads extension directly, positive as the rod extends.
        force = self.f20 - self.stiffness * (spring_q - self.extension_ref) - self.damping * spring_qd
        velocity = target[:, 4:].clamp(-self.wheel_speed_limit, self.wheel_speed_limit)
        wheel = (self.kd[4:] * (velocity - qd[:, 4:])).clamp(-self.limits[4:], self.limits[4:])
        return torch.cat((hip, wheel + self.wheel_bias), dim=1), force.clamp(-self.spring_limit, self.spring_limit)
