"""1127 output-shaft dynamics. PhysX solves the symmetric joint losses and contact together."""

import torch


class IdentifiedDynamics:
    def __init__(self, shared, robot, num_envs, device):
        self.cfg = shared["identified_1127"]
        self.legs, self.wheels = list(robot.leg_indices), list(robot.wheel_indices)
        self.wheel_electrical_limit_nm = self.cfg["wheel_torque_nm_per_a"] * self.cfg["wheel_current_limit_a"]
        self.dt = 1 / robot.control_hz
        self.motor_nm = torch.zeros(num_envs, 6, device=device)
        tensor = self.motor_nm.new_tensor
        self.alpha = torch.zeros_like(self.motor_nm)
        self.hip_mean_fraction = torch.zeros_like(self.motor_nm[:, self.legs])
        self.tables = tensor(self.cfg["wheel_scenarios"])
        self.rim_sign = tensor(shared["wheel_rim_sign"])
        self.hip_sign = tensor(self.cfg["hip_asset_to_firmware_sign"])
        self.static_bias = torch.zeros(num_envs, 2, device=device)
        self.moving_bias = torch.zeros_like(self.static_bias)
        self.z = torch.zeros_like(self.static_bias)
        self.previous_delta = torch.zeros_like(self.z)
        self.bias_nm = tensor(self.cfg["direction_bias_nm"]).expand(num_envs, -1).clone()
        self.amplitude_nm = tensor(self.cfg["direction_amplitude_nm"]).expand(num_envs, -1).clone()
        spring = shared["spring"]
        self.direction = tensor(spring["direction"])
        self.reference = tensor(spring["reference_q_m"])
        self.f20 = tensor(spring["f20_n"])
        self.k = tensor(spring["stiffness_n_m"])
        self.axial_damping = tensor(spring["damping_n_s_m"])
        self.force_limit = tensor(spring["force_limit_n"])
        self.f20_bias = torch.zeros_like(self.z)
        self.stiffness = torch.zeros_like(self.z)

    def hip_delta(self, q):
        fw = (q[:, self.legs] * self.hip_sign).reshape(-1, 2, 2)
        return fw[:, :, 0] - fw[:, :, 1]

    def configure_chassis(self, *, randomize: bool):
        """Set internal mechanics once; return the three (env, joint) solver friction properties."""
        c, q = self.cfg, self.motor_nm
        n = len(q)
        tensor = q.new_tensor

        def sample(bounds, shape):
            return torch.empty(shape, device=q.device).uniform_(*bounds)

        hip_fc, hip_b = tensor(c["hip_coulomb_nm"]), tensor(c["hip_viscous_nm_s_rad"])
        hip_tau = tensor(c["hip_tau_s"])
        table = self.tables[c["nominal_scenario"]].expand(n, -1, -1)
        ts = tensor(c["wheel_breakaway_nm"]).expand(n, -1, -1)
        self.stiffness[:] = self.k
        self.bias_nm[:] = tensor(c["direction_bias_nm"])
        self.amplitude_nm[:] = tensor(c["direction_amplitude_nm"])
        if randomize:
            right = tensor(c["right_direction_scenarios"])
            pairs = right[torch.randint(len(right), (n,), device=q.device)]
            self.bias_nm[:, 1], self.amplitude_nm[:, 1] = pairs.unbind(-1)
            table = self.tables[torch.randint(len(self.tables), (n,), device=q.device)]
            onset = []
            for events in c["wheel_breakaway_events_a"]:
                onset.append(tensor(events)[torch.randint(len(events), (n,), device=q.device)])
            ts = torch.stack(onset, dim=-1).reshape(n, 2, 2) * c["wheel_torque_nm_per_a"]
            hip_fc = hip_fc * sample(c["hip_friction_scale"], (n, 4))
            hip_b = hip_b * sample(c["hip_friction_scale"], (n, 4))
            lo, hi = tensor(c["hip_tau_range_s"]).unbind(-1)
            hip_tau = lo + (hi - lo) * torch.rand(n, 4, device=q.device)
            self.stiffness[:] = self.k * sample(c["stiffness_scale"], (n, 2))

        fc = table[:, :, :2]
        ts = torch.maximum(ts, fc)
        # Centre the asymmetric interval [-T+, T-] on a symmetric solver constraint.
        self.static_bias[:] = (ts[:, :, 1] - ts[:, :, 0]) * 0.5 * self.rim_sign
        self.moving_bias[:] = (fc[:, :, 1] - fc[:, :, 0]) * 0.5 * self.rim_sign
        static, moving, viscous, tau = (torch.empty_like(q) for _ in range(4))
        static[:, self.legs], static[:, self.wheels] = hip_fc, ts.mean(-1)
        moving[:, self.legs], moving[:, self.wheels] = hip_fc, fc.mean(-1)
        viscous[:, self.legs], viscous[:, self.wheels] = hip_b, table[:, :, 2]
        tau[:, self.legs], tau[:, self.wheels] = hip_tau, table[:, :, 3]
        self.alpha[:] = -torch.expm1(-self.dt / tau)
        self.hip_mean_fraction[:] = 1 - tau[:, self.legs] * self.alpha[:, self.legs] / self.dt
        return static, moving, viscous

    def reset(self, ids, q, *, randomize: bool) -> None:
        """Initialise motor/leg memory at the actual reset pose and resample episode preload."""
        self.motor_nm[ids] = 0
        self.z[ids] = 0
        self.previous_delta[ids] = self.hip_delta(q)
        if randomize:
            scale = q.new_empty((len(ids), 2)).uniform_(*self.cfg["f20_scale"])
            self.f20_bias[ids] = self.f20 * (scale - 1)
        else:
            self.f20_bias[ids] = 0

    def effort(self, command_nm, q, qd, disabled):
        command_nm = command_nm.clone()
        command_nm[:, self.wheels] = command_nm[:, self.wheels].clamp(
            -self.wheel_electrical_limit_nm, self.wheel_electrical_limit_nm
        )
        old = self.motor_nm[:, self.legs]
        mean_hip = torch.lerp(old, command_nm[:, self.legs], self.hip_mean_fraction)
        self.motor_nm.lerp_(command_nm, self.alpha)
        self.motor_nm.masked_fill_(disabled[:, None], 0)
        delta = self.hip_delta(q)
        # Each hip reading may wrap at +/-pi. Only the signed displacement over this 2 ms step matters.
        change = delta - self.previous_delta
        change = torch.atan2(change.sin(), change.cos())
        self.z.add_(change / self.cfg["direction_width_rad"]).clamp_(-1, 1)
        self.previous_delta.copy_(delta)
        u = self.bias_nm + self.amplitude_nm * self.z
        result = self.motor_nm.clone()
        result[:, self.legs] = mean_hip.masked_fill(disabled[:, None], 0)
        result[:, self.legs] += torch.stack((-u, u), -1).flatten(1) * self.hip_sign
        # Numerical rest tolerance (rad/s), independent of the bench event detector.
        result[:, self.wheels] += torch.where(qd[:, self.wheels].abs() <= 1e-5, self.static_bias, self.moving_bias)
        return result

    def spring_force(self, q, qd):
        compression_from_20mm = self.direction * (q - self.reference)
        force = -self.direction * (self.f20 + self.f20_bias + self.stiffness * compression_from_20mm)
        return (force - self.axial_damping * qd).clamp(-self.force_limit, self.force_limit)
