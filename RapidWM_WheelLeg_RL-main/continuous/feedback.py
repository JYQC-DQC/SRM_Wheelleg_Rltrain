"""Small proprioceptive corrections to a frozen single 1129 actor. No world state or terrain flags."""

from importlib import import_module

import torch

from shu_train.world_model import reference

network = import_module(f"{reference.PACKAGE}.networks")
ARCH = "h7_feedback_v1"
SLOPE_ARCH = "h7_feedback_v2"
ADAPT_ARCH = "h7_feedback_v3"
ROBUST_ARCH = "h7_feedback_v4"
N_FEATURES = 15


def receptive_goal(hist, goal, low, high):
    # A longitudinally folded leg with body pitch has a much shorter vertical reach.
    fold = hist[:, :, :4].reshape(-1, 8, 2, 2).mean(-1) + hist[:, :, 13:14]
    tucked = ((fold.abs().amax(2).mean(1) - low) / (high - low)).clamp(0, 1)
    weight = tucked * (1 - 2 * goal[:, 4]).clamp(0, 1)
    ref = goal.view(-1, 5, 5)
    w = weight[:, None, None]
    return torch.cat(
        (ref[:, :, :3] * (1 - w), ref[:, :, 3:4] + (0.2225 - ref[:, :, 3:4]) * w, ref[:, :, 4:]), 2
    ).flatten(1)


def hold_basis(hist, goal):
    # Condition on measured motion, with full attenuation at running or spinning speeds.
    o = hist.mean(1)
    avg_wheel = o[:, 8:10].mean(1)
    moving = (hist[:, :, 8:10].abs().mean((1, 2)) - 0.7) / 2.0
    turning = (o[:, 10:13].abs().amax(1) - 0.15) / 0.6
    swing = (o[:, :4].reshape(-1, 2, 2).mean(-1).abs().amax(1) - 0.25) / 0.25
    demand = goal[:, 0].abs() / 0.12 + goal[:, 2].abs() / 0.5 + goal[:, 4].abs() * 2
    live = (1 - torch.stack((moving, turning, swing, demand), 1).amax(1)).clamp(0, 1)
    t = (goal[:, 3] - 0.22) / 0.08
    f = torch.stack(
        (
            avg_wheel / 0.35,
            o[:, 11] / 0.025,
            o[:, 4:8].mean(1) / 0.06,
            o[:, 20:22].mean(1) / 0.08,
            (hist[:, -1, 8:10].mean(1) - hist[:, 0, 8:10].mean(1)) / 0.12,
            o[:, 13] / 0.04,
            o[:, :4].mean(1) / 0.06,
            t,
            torch.ones_like(t),
        ),
        dim=1,
    )
    return live[:, None], f.clamp(-2, 2)


def steady_action(hist, goal, base, params):
    # Studied with population rollouts: two tied sagittal hip outputs and two tied wheels.
    weight, f = hold_basis(hist, goal)
    correction = (params.reshape(-1, 2, 9) * f[:, None]).sum(2).tanh() * weight
    legs = base[:, :4] + 0.035 * correction[:, :1]
    wheels = base[:, 4:] + 0.085 * correction[:, 1:2]
    return torch.cat((legs, wheels), 1)


def terrain_features(hist, goal, base):
    # Symmetric features available to the actor. Signs follow the commanded body direction.
    cmd = goal[:, 0]
    sign = cmd.sign()
    raw = hist[:, -1]
    mean = hist.mean(1)
    pitch = raw[:, 13] * sign
    wheel = raw[:, 8:10].mean(1) * 0.06 * sign
    swing = raw[:, :4].mean(1) * sign
    stretch = (raw[:, 1:4:2] - raw[:, 0:4:2]).mean(1)
    leg_speed = (raw[:, 5:8:2] - raw[:, 4:8:2]).mean(1)
    rate = raw[:, 11] * sign
    w_mean = mean[:, 8:10].mean(1) * 0.06 * sign
    velocity_error = wheel - cmd.abs()
    raw_torque = base[:, 4:].mean(1) * 0.60 * sign - wheel
    slow_rate = mean[:, 11] * sign
    swing_rate = raw[:, 4:8].mean(1) * sign
    # Taper corrections in gentle driving, at very low speed and during a jump.
    evidence = (
        torch.stack(
            (
                (pitch.abs() - 0.08) / 0.19,
                (rate.abs() - 0.58) / 1.8,
                (swing.abs() - 0.22) / 0.4,
                (leg_speed.abs() - 2) / 8,
                ((wheel - w_mean).abs() - 0.55) / 1.1,
            ),
            1,
        )
        .amax(1)
        .clamp(0, 1)
    )
    gate = ((cmd.abs() - 0.20) / 0.45).clamp(0, 1) * (1 - goal[:, 2].abs() / 3.0).clamp(0, 1)
    gate = gate * (1 - goal[:, 4] * 2).clamp(0, 1)
    feature = torch.stack(
        (
            pitch / 0.25,
            rate / 3,
            slow_rate / 2.5,
            swing / 0.45,
            swing_rate / 5,
            (stretch - 0.95) / 0.5,
            leg_speed / 9,
            velocity_error / 1.8,
            (wheel - w_mean) / 1.5,
            raw_torque / 1.4,
            pitch.relu() / 0.2,
            swing.relu() / 0.4,
            (goal[:, 3] - 0.24) / 0.06,
            cmd.abs() - 1.25,
            torch.ones_like(cmd),
        ),
        1,
    )
    return gate * evidence, feature.clamp(-2, 2)


def terrain_action(hist, goal, base, weights):
    g, f = terrain_features(hist, goal, base)
    dirs = goal[:, 0].sign()
    y = (weights.reshape(-1, 3, N_FEATURES) * f[:, None]).sum(2).tanh() * g[:, None]
    hip = 0.75 * y[:, 0] * dirs
    length = 0.8 * y[:, 1]
    wheel = 2.25 * y[:, 2] * dirs
    return base + torch.stack((hip - length, hip + length, hip - length, hip + length, wheel, wheel), dim=1)


def slip_context(hist, goal, base):
    # Predict an innovation relative to the current H7 actions, never a replacement controller.
    o = hist[:, -5:]
    scaled = torch.cat((o[:, :, :4], o[:, :, 4:10] * 0.1, o[:, :, 10:13] * 0.5, o[:, :, 13:16], o[:, :, 16:] * 0.5), 2)
    g = torch.stack((goal[:, 0], goal[:, 1], goal[:, 2] * 0.5, (goal[:, 3] - 0.24) * 10), 1)
    return torch.cat((scaled.flatten(1), g, base * 0.5), 1)


def reverse_gain(hist, goal, controls):
    # Continuous command envelope. Keep the recovery path active for severely folded poses.
    vx = -goal[:, 0]
    demand = ((vx - 0.18) / 0.72).clamp(0, 1) * ((2.65 - vx) / 0.65).clamp(0, 1)
    demand *= (1 - goal[:, 2].abs() / 3).clamp(0, 1) * (1 - 2 * goal[:, 4]).clamp(0, 1)
    folded = (hist[:, :, :4].reshape(-1, 8, 2, 2).mean(-1) + hist[:, :, 13:14]).abs().amax(2).mean(1)
    weight = ((controls[1] - folded) / controls[2]).clamp(0, 1)
    return (controls[0] * demand * weight)[:, None]


class FeedbackPolicy(network.Policy):
    """One H7 actor with a folded-posture feature and a small low-speed feedback layer."""

    def __init__(self, *args, feedback=False, terrain_head=False, slip=False, balanced=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.feedback = feedback
        self.terrain_head = terrain_head
        self.slip = slip
        self.balanced = balanced
        if feedback:
            self.register_buffer("support", torch.tensor([2.8, 3.0]))
            self.register_buffer("steady", torch.zeros(18))
        if terrain_head:
            self.register_buffer("travel", torch.zeros(2, 3 * N_FEATURES))
        if slip:
            self.adapter = network.build_mlp(120, (128, 64, 32), 6)
            self.register_buffer("controls", torch.tensor([1.0, 0.93, 0.38]))
        if balanced:
            self.register_buffer("blend", torch.tensor([0.5, 1.55, 0.45, 0.0]))

    def forward(self, obs_hist, goal, amp_dtype=None):
        if not self.feedback:
            return super().forward(obs_hist, goal, amp_dtype)
        h = obs_hist.reshape(-1, 8, 22)
        effective = receptive_goal(h, goal, self.support[0], self.support[1])
        base = super().forward(h, effective, amp_dtype)
        base = steady_action(h, goal, base, self.steady)
        if self.terrain_head:
            params = torch.where((goal[:, :1] < 0), self.travel[1], self.travel[0])
            base = terrain_action(h, goal, base, params)
        if self.slip:
            core = base.clamp(-6.8, 6.8)
            residual = self.adapter(slip_context(h, goal, core))
            gain = reverse_gain(h, goal, self.controls)
            if self.balanced:
                # Match the same sagittal mirror used by the H7 decoder. Suppress
                # a drift in yaw on the flat exit after the last obstacle.
                mirror = self.adapter(
                    slip_context(
                        h[..., self.m_obs_perm] * self.m_obs_sign,
                        goal[..., self.m_goal_perm] * self.m_goal_sign,
                        core[..., self.m_act_perm] * self.m_act_sign,
                    )
                )
                corrected = mirror[..., self.m_act_perm] * self.m_act_sign
                residual = residual + self.blend[0] * (corrected - residual)
                speed = -goal[:, :1]
                extra = (1 - (speed - self.blend[1]).relu() / self.blend[2]).clamp(0, 1)
                stress = terrain_features(h, goal, core)[0][:, None]
                gain = gain * extra * (1 - self.blend[3] * (1 - stress))
            base = core + residual * gain
        return base


def install():
    ev = import_module(f"{reference.PACKAGE}.eval")
    ev.POLICY_ARCHS[ARCH] = dict(reference.SETTINGS["h7"], feedback=True)
    ev.POLICY_ARCHS[SLOPE_ARCH] = dict(reference.SETTINGS["h7"], feedback=True, terrain_head=True)
    ev.POLICY_ARCHS[ADAPT_ARCH] = dict(reference.SETTINGS["h7"], feedback=True, terrain_head=True, slip=True)
    ev.POLICY_ARCHS[ROBUST_ARCH] = dict(
        reference.SETTINGS["h7"], feedback=True, terrain_head=True, slip=True, balanced=True
    )
    ev.Policy = FeedbackPolicy
