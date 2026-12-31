"""Small proprioceptive corrections to a frozen single 1129 actor. No world state or terrain flags."""

from importlib import import_module

import torch

from shu_train.world_model import reference

network = import_module(f"{reference.PACKAGE}.networks")
ARCH = "h7_feedback_v1"
SLOPE_ARCH = "h7_feedback_v2"
ADAPT_ARCH = "h7_feedback_v3"
ROBUST_ARCH = "h7_feedback_v4"
DRIVE_ARCH = "h7_feedback_v5"
UNLOAD_ARCH = "h7_feedback_v6"
RECOVER_ARCH = "h7_feedback_v7"
REC_FEATURES = 13
LEAP_ARCH = "h7_feedback_v8"
LEAP_FEATURES = 18
LAND_ARCH = "h7_feedback_v9"
FLIGHT_ARCH = "h7_feedback_v10"
FLIGHT_FEATURES = 18
N_FEATURES = 15


def leg_posture(hist):
    return (hist[:, :, :4].reshape(-1, 8, 2, 2).mean(-1) + hist[:, :, 13:14]).abs().amax(2).mean(1)


def receptive_goal(hist, goal, low, high):
    # A longitudinally folded leg with body pitch has a much shorter vertical reach.
    tucked = ((leg_posture(hist) - low) / (high - low)).clamp(0, 1)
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
    folded = leg_posture(hist)
    weight = ((controls[..., 1] - folded) / controls[..., 2]).clamp(0, 1)
    return (controls[..., 0] * demand * weight)[:, None]


def tracking_features(hist, goal):
    """Velocity feedback is local to the chassis. No privileged base velocity in the deployed controller."""
    o = hist.mean(1)
    speed = goal[:, 0]
    wheel = o[:, 8:10].mean(1) * 0.06
    lag = speed - wheel
    swing = o[:, :4].mean(1)
    pitch = o[:, 13]
    accel = (hist[:, -1, 8:10] - hist[:, 0, 8:10]).mean(1) * 0.06
    # Fade at rest, at extreme tuck, under a jump pulse and when turning in place.
    driven = (speed.abs() / 0.65).clamp(0, 1)
    brake = (1 - speed.abs() / 0.35).clamp(0, 1) * ((wheel.abs() - 0.23) / 0.5).clamp(0, 1)
    live = (1 - goal[:, 4] * 2).clamp(0, 1) * (1 - goal[:, 2].abs() / 6).clamp(0, 1)
    live = live * ((0.82 - (swing + pitch).abs()) / 0.38).clamp(0, 1)
    live = live * ((0.65 - pitch.abs()) / 0.32).clamp(0, 1)
    f = torch.stack(
        (
            lag,
            pitch * 5,
            o[:, 11] * 0.7,
            swing * 2,
            accel * 2,
            speed * 0.4,
            lag * speed.sign(),
            speed.abs() * 0.5,
            o[:, 4:8].mean(1) * 0.35,
            (wheel - o[:, 20:22].mean(1) * 0.6),
        ),
        1,
    )
    return f.clamp(-2, 2), live * driven, live * brake


def tracking_action(hist, goal, base, params):
    # Four small corrective filters share the same measured error and inertial signals.
    f, travel, brake = tracking_features(hist, goal)
    out = (params.reshape(-1, 4, 10) * f[:, None]).sum(-1).tanh()
    hip = 0.24 * (travel * out[:, 0] + brake * out[:, 2])
    wheel = 1.2 * (travel * out[:, 1] + brake * out[:, 3])
    return base + torch.stack((hip, hip, hip, hip, wheel, wheel), 1)


def righting_action(hist, goal, base, params):
    # Use only the recent motion, pitch and leg posture to distinguish leaning
    # on supports from a short compression while actively balancing.
    q = hist[:, :, :4].mean(2)
    gx = hist[:, :, 13]
    lean = ((gx.abs().mean(1) - 0.30) / 0.24).clamp(0, 1)
    fold = (((q + gx).abs().mean(1) - 0.56) / 0.40).clamp(0, 1)
    quiet = ((2.20 - hist[:, :, 11].abs().mean(1)) / 1.65).clamp(0, 1)
    gate = torch.maximum(lean, fold) * quiet * (1 - goal[:, 4] * 2).clamp(0, 1)
    wheel = hist[:, :, 8:10].mean((1, 2)) / 55.0
    rate = hist[:, :, 11].mean(1)
    stretch = (hist[:, :, 1:4:2] - hist[:, :, 0:4:2]).mean((1, 2))
    pitch = gx.mean(1)
    angle = q.mean(1)
    speed = goal[:, 0]
    stance = angle + pitch
    x = torch.stack(
        (
            angle,
            pitch * 1.5,
            rate * 0.5,
            stretch - 0.9,
            wheel,
            base[:, 4:].mean(1) / 6.0,
            hist[:, :, 4:8].mean((1, 2)) * 0.4,
            hist[:, :, 15].mean(1) + 1,
            speed * 0.5,
            wheel * stance,
            stance.abs(),
            pitch.abs(),
            torch.ones_like(pitch),
        ),
        dim=1,
    ).clamp(-2, 2)
    y = (x[:, None] * params.reshape(-1, 3, REC_FEATURES)).sum(2).tanh() * gate[:, None]
    hips = base[:, :4] + 1.7 * torch.stack(
        (y[:, 0] - y[:, 1], y[:, 0] + y[:, 1], y[:, 0] - y[:, 1], y[:, 0] + y[:, 1]), 1
    )
    wheels = base[:, 4:] + 6.8 * y[:, 2:3]
    return torch.cat((hips, wheels), 1)


def landing_weight(goal):
    # OnlineCommands holds the entire height vector flat outside an issued pulse.
    # In the landing ramp the phase has already returned to zero. Blend down the
    # driving response until the last piece of that ramp is nearly constant.
    ramp = (goal[:, 3::5] - goal[:, 3:4]).abs().amax(1)
    return torch.maximum((ramp / 0.003).clamp(0, 1), (goal[:, 4] * 2).clamp(0, 1))


def leap_action(hist, goal, base, weights):
    # Only the pulse that has already arrived can enable this correction. No future button or map.
    o = hist[:, -1]
    g = goal.view(-1, 5, 5)
    phase = g[:, 0, 4]
    push = (2 * phase - 1).clamp(0, 1)
    early = 1 - push
    fast = goal[:, 0].abs() / 2.7
    height = g[:, 0, 3]
    finish = g[:, -1, 3]
    crouch = (0.20 - height) / 0.07
    pulse = (2 * phase).clamp(0, 1)
    leg = (o[:, 1:4:2] - o[:, 0:4:2]).mean(1)
    stretch = (o[:, 5:8:2] - o[:, 4:8:2]).mean(1)
    features = torch.stack(
        (
            early,
            early * crouch,
            early * fast,
            early * (g[:, -1, 4] - 0.5) * 2,
            push,
            push * (height - 0.36) / 0.25,
            push * (finish - height) / 0.16,
            push * fast,
            (leg - 0.8) / 0.7,
            stretch / 18,
            o[:, 11] / 3,
            o[:, 13] * 5,
            o[:, :4].mean(1) * 3,
            o[:, 4:8].mean(1) / 6,
            goal[:, 0] / 2.7,
            o[:, 8:10].mean(1) / 42,
            base[:, 4:].mean(1) / 5,
            (base[:, 1:4:2] - base[:, 0:4:2]).mean(1) / 4,
        ),
        dim=1,
    ).clamp(-2, 2)
    y = (features[:, None] * weights.reshape(-1, 3, LEAP_FEATURES)).sum(2).tanh() * pulse[:, None]
    lean, extend, wheel = 0.46 * y[:, 0], 1.5 * y[:, 1], 2.0 * y[:, 2]
    return base + torch.stack((lean - extend, lean + extend, lean - extend, lean + extend, wheel, wheel), 1)


def flight_action(hist, goal, base, params):
    """Shape the flight of a forward jump through leg retraction and landing preparation."""
    # The five frames are causal after a J button event. The recovery ramp is
    # distinguishable from ordinary motion even though its phase is zero.
    h, phase, end = goal[:, 3], goal[:, 4], goal[:, 23]
    trend = end - h
    crouch = (1 - (phase * 2 - 1).abs()).clamp(0, 1)
    push = (phase * 2 - 1).clamp(0, 1)
    ramp = (trend / 0.004).clamp(0, 1) * (1 - 2 * phase).clamp(0, 1)
    cmd = goal[:, 0]
    active = (crouch + push + ramp).clamp(0, 1) * ((cmd - 0.35) / 1.10).clamp(0, 1)
    o = hist[:, -1]
    reach = (o[:, 1:4:2] - o[:, 0:4:2]).mean(1)
    extend = (o[:, 5:8:2] - o[:, 4:8:2]).mean(1)
    speed = (cmd - 2.2) / 0.65
    early = (trend / 0.075).clamp(0, 1) * push
    late = (-trend / 0.075).clamp(0, 1) * push
    crest = (push - early - late).clamp(0, 1)
    f = torch.stack(
        (
            crouch,
            crouch * (0.19 - h) / 0.06,
            crouch * (goal[:, 24] - 0.5) * 2,
            early,
            crest,
            late,
            ramp,
            ramp * (h - 0.175) / 0.04,
            speed * push,
            speed * ramp,
            speed * crouch,
            (reach - 0.8) / 0.75,
            extend / 18,
            o[:, 13] * 6,
            o[:, 11] / 3,
            o[:, :4].mean(1) * 3,
            o[:, 4:8].mean(1) / 5,
            (o[:, 8:10].mean(1) * 0.06 - cmd) / 1.2,
        ),
        1,
    ).clamp(-2, 2)
    y = (params.reshape(-1, 3, FLIGHT_FEATURES) * f[:, None]).sum(2).tanh() * active[:, None]
    lean, stretch, wheel = 0.46 * y[:, 0], 1.65 * y[:, 1], 2.4 * y[:, 2]
    return base + torch.stack((lean - stretch, lean + stretch, lean - stretch, lean + stretch, wheel, wheel), 1)


class FeedbackPolicy(network.Policy):
    """One H7 actor with a folded-posture feature and a small low-speed feedback layer."""

    def __init__(
        self,
        *args,
        feedback=False,
        terrain_head=False,
        slip=False,
        balanced=False,
        tracking=False,
        unload=False,
        recovery=False,
        leap=False,
        landing=False,
        flight=False,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.feedback = feedback
        self.terrain_head = terrain_head
        self.slip = slip
        self.balanced = balanced
        self.tracking = tracking
        self.unload = unload
        self.recovery = recovery
        self.leap = leap
        self.landing = landing
        self.flight = flight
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
        if tracking:
            self.register_buffer("response", torch.zeros(40))
        if unload:
            self.register_buffer("relief", torch.tensor([0.50, 0.92, 0.0, 0.0]))
        if recovery:
            self.register_buffer("righting", torch.zeros(3 * REC_FEATURES))
        if leap:
            self.register_buffer("launch", torch.zeros(3 * LEAP_FEATURES))
        if flight:
            self.register_buffer("air_control", torch.zeros(3 * FLIGHT_FEATURES))

    def forward(self, obs_hist, goal, amp_dtype=None):
        return self.control(obs_hist, goal, amp_dtype)

    def control(self, obs_hist, goal, amp_dtype=None, *, travel=None, response=None, controls=None, blend=None):
        if not self.feedback:
            return super().forward(obs_hist, goal, amp_dtype)
        h = obs_hist.reshape(-1, 8, 22)
        effective = receptive_goal(h, goal, self.support[0], self.support[1])
        if self.landing:
            air = landing_weight(goal)[:, None]
            effective = effective + air * (goal - effective)
        base = super().forward(h, effective, amp_dtype)
        raw = base
        base = steady_action(h, goal, base, self.steady)
        before = base
        if self.terrain_head:
            table = self.travel if travel is None else travel
            params = torch.where((goal[:, :1] < 0), table[..., 1, :], table[..., 0, :])
            base = terrain_action(h, goal, base, params)
        if self.slip:
            core = base.clamp(-6.8, 6.8)
            residual = self.adapter(slip_context(h, goal, core))
            gain = reverse_gain(h, goal, self.controls if controls is None else controls)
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
                profile = self.blend[None] if blend is None else blend
                residual = residual + profile[:, 0:1] * (corrected - residual)
                speed = -goal[:, :1]
                extra = (1 - (speed - profile[:, 1:2]).relu() / profile[:, 2:3]).clamp(0, 1)
                stress = terrain_features(h, goal, core)[0][:, None]
                gain = gain * extra * (1 - profile[:, 3:4] * (1 - stress))
            base = core + residual * gain
        if self.tracking:
            base = tracking_action(h, goal, base, self.response if response is None else response)
        if self.unload:
            # Do not reapply a driving correction while the tucked policy is unloading.
            fold = leg_posture(h)
            down = ((fold - self.relief[0]) / (self.relief[1] - self.relief[0])).clamp(0, 1)
            base = base + down[:, None] * (before.clamp(-6.8, 6.8) - base)
            tilt = ((h[:, :, 13].abs().mean(1) - 0.37) / 0.26).clamp(0, 1)
            overspeed = ((h[:, :, 8:10].abs().mean((1, 2)) - 37.0) / 18.0).clamp(0, 1)
            stuck = (1 - h[:, :, 11].abs().mean(1) / 1.5).clamp(0, 1)
            inhibit = (tilt * overspeed * stuck)[:, None]
            hips = base[:, :4] - self.relief[3] * inhibit * h[:, -1, 13:14]
            wheels = base[:, 4:] * (1 - self.relief[2] * inhibit)
            base = torch.cat((hips, wheels), 1)
        if self.recovery:
            base = righting_action(h, goal, base, self.righting)
        if self.landing:
            base = base + air * (raw.clamp(-6.8, 6.8) - base)
        if self.leap:
            base = leap_action(h, goal, base, self.launch)
        if self.flight:
            base = flight_action(h, goal, base, self.air_control)
        return base


def install():
    ev = import_module(f"{reference.PACKAGE}.eval")
    ev.POLICY_ARCHS[ARCH] = dict(reference.SETTINGS["h7"], feedback=True)
    ev.POLICY_ARCHS[SLOPE_ARCH] = dict(reference.SETTINGS["h7"], feedback=True, terrain_head=True)
    ev.POLICY_ARCHS[ADAPT_ARCH] = dict(reference.SETTINGS["h7"], feedback=True, terrain_head=True, slip=True)
    ev.POLICY_ARCHS[ROBUST_ARCH] = dict(
        reference.SETTINGS["h7"], feedback=True, terrain_head=True, slip=True, balanced=True
    )
    ev.POLICY_ARCHS[DRIVE_ARCH] = dict(ev.POLICY_ARCHS[ROBUST_ARCH], tracking=True)
    ev.POLICY_ARCHS[UNLOAD_ARCH] = dict(ev.POLICY_ARCHS[DRIVE_ARCH], unload=True)
    ev.POLICY_ARCHS[RECOVER_ARCH] = dict(ev.POLICY_ARCHS[UNLOAD_ARCH], recovery=True)
    ev.POLICY_ARCHS[LEAP_ARCH] = dict(ev.POLICY_ARCHS[RECOVER_ARCH], leap=True)
    ev.POLICY_ARCHS[LAND_ARCH] = dict(ev.POLICY_ARCHS[LEAP_ARCH], landing=True)
    ev.POLICY_ARCHS[FLIGHT_ARCH] = dict(ev.POLICY_ARCHS[LAND_ARCH], flight=True)
    ev.Policy = FeedbackPolicy
