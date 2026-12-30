"""Stateless, batched SHU P1 continuous rewards. Events are scored by the caller."""

from collections.abc import Mapping
from math import radians, sin

import torch

from .tensor_ops import heading_forward_velocity

DRIVE, AIR, CATCH, RISE, RELEASE = range(5)
_LEGS = (0, 1, 3, 4)  # LF, LR, LW, RF, RR, RW (docs/INTERFACE.md)


def air_wheel_height_reward(relative_wheel_z, wheel_radius, height_cmd, bias, ceiling, reward_phase, dt):
    """SCUT tight kernel in world vertical, only before first touch; no absolute altitude or leg IK target."""
    actual = wheel_radius - relative_wheel_z.amax(dim=-1)
    target = (height_cmd + bias).clamp_max(ceiling)
    return torch.where(reward_phase == AIR, torch.exp(-(actual - target).square() / 0.001) * dt, 0.0)


def motion_bonus(target, error, maximum, knee):
    speed = target.abs()
    relative = error / torch.where(speed > 0, speed, 1.0)
    return torch.where(speed > 0, torch.exp(-(relative * ((knee + speed) / maximum)).square()), 0.0)


def _yaw_tolerance(speed, p):
    return p["wz_tol_max"] * speed / (p["wz_tol_knee"] + speed)


def yaw_motion_bonus(target: torch.Tensor, error: torch.Tensor, p: Mapping) -> torch.Tensor:
    # Widen the reward kernel, not the issued target or its signed error.
    speed = target.abs().clamp_min(p["wz_tol_reference_rad_s"])
    return torch.where(target != 0, torch.exp(-(error / _yaw_tolerance(speed, p)).square()), 0.0)


def zero_yaw_cost(wz: torch.Tensor, p: Mapping) -> torch.Tensor:
    return -torch.expm1(-(wz / _yaw_tolerance(p["wz_tol_reference_rad_s"], p)).square())


def stair_velocity_rates(vx_body, vx_cmd, settings):
    """Fudan Upstairs v2. Both terms are clipped separately by paid(), before dt."""
    exponent = -(vx_body - vx_cmd).square() / settings["tracking_sigma"]
    scale = settings["tracking_scale"]
    return scale * torch.exp(exponent), scale * torch.expm1(exponent / 10.0)


def motion_height_factor(h_error, shape):
    u = ((h_error.abs() - 0.02) / 0.06).clamp(0.0, 1.0)
    k = torch.as_tensor(shape, device=u.device, dtype=u.dtype)
    factor = torch.exp(-k * u.square()) * torch.expm1(-k * (1 - u.square())) / torch.expm1(-k)
    return torch.where(h_error.abs() >= 0.08, 0.0, factor)


def flat_angular_xy_cost(roll_rate: torch.Tensor, pitch_rate: torch.Tensor) -> torch.Tensor:
    """P1 flat and P2 share a single clip after combining both body rates (rad/s)."""
    return 0.20 * roll_rate.square() + 0.05 * pitch_rate.square()


def joint_costs(s, lo, hi, dt, *, stairs=None, stair_rewards=None):
    q = s["joint_pos"][:, _LEGS]
    margin = 0.015 * (hi - lo)
    excess = ((lo + margin - q).clamp_min(0.0) + (q - (hi - margin)).clamp_min(0.0)).sum(-1)
    qd = s["joint_vel"]
    qdd = (qd - s["previous_joint_vel"]) / dt
    da = s["action"] - s["previous_action"]
    dda = da - (s["previous_action"] - s["previous_previous_action"])

    def weighted(name, squared, default):
        magnitude = squared.sum(-1)
        cost = default * magnitude
        if stairs is None or stair_rewards is None or name not in stair_rewards:
            return cost
        # Apply the per-surface rate before paid() clips. Fudan v2 smooths legs only.
        return torch.where(stairs, stair_rewards[name] * magnitude, cost)

    return dict(
        leg_joint_vel=weighted("leg_joint_vel", qd[:, _LEGS].square(), 5e-5),
        joint_acc=weighted("joint_acc", qdd.square(), 2.5e-7),
        action_rate=0.01 * da.square().sum(-1),
        action_smoothness_leg=weighted("action_smoothness_leg", dda[:, _LEGS].square(), 0.03),
        action_smoothness_wheel=weighted("action_smoothness_wheel", dda[:, [2, 5]].square(), 0.01),
        joint_torque=1e-4 * s["torque"].square().sum(-1),
        leg_soft_limits=excess,
    )


def shu_reward_terms(
    state: Mapping[str, torch.Tensor],
    phase: torch.Tensor,
    parameters: Mapping[str, float | torch.Tensor],
    dt: float,
    *,
    terrain_masks: tuple[torch.Tensor, torch.Tensor] | None = None,
    fork_threshold_m: float = 0.03,
    guide_contact_scale: float = 1.0,
    stair_rewards: Mapping[str, float] | None = None,
    diagnostics: dict | None = None,
) -> dict[str, torch.Tensor]:
    """Return weighted, individually clipped (where applicable), per-step terms of shape (N,).

    ``phase`` is (N,) int: DRIVE=0, AIR=1 (before any first touch), CATCH=2 (through
    rebounds, until driving is handed back), RISE=3 (after drive takeover), RELEASE=4.
    Use the landing module's reward_phase for the interval just sampled: a first-touch
    interval is CATCH, even though the action at its start was computed in AIR.
    Supply finite same-device inputs for the whole batch; use zeros for unused inputs.
    Rewards do not validate physics: check the raw state for immediate faults independently,
    including during RELEASE when every continuous payoff is zero.
    ``dt`` is the positive policy-step interval in seconds. Sum the returned values and
    add event payments separately; do not apply dt, weights or aggregate clipping again.

    For P1 mixed only, ``terrain_masks`` is (nonflat, pyramid), a pair of (N,) bool
    masks for the current surface, not the birth column or route flag. Pyramid is a
    subset of nonflat. The mixed path also requires state["velocity"] (N,3), true
    body root linear velocity [m/s]. Without masks use legacy flat/landing shaping.
    With stair_rewards, stair_route and stair_ascent are per-environment bool labels.
    Only a stair route currently on a pyramid receives the direction-specific rates.

    State (all tensors; scalar-per-env fields are (N,), not (N,1)):
        velocity_w, angular_velocity, gravity: (N,3), true world root linear velocity
            [m/s], body angular velocity [rad/s], and body unit gravity projection.
        yaw: current world yaw [rad] for horizontal velocity projection.
        vx_cmd, wz_cmd: signed issued translation and turn commands after limits.
        vx_active, wz_active: bool masks for requested translation and turn segments.
        height_error, height_target_rate: actual root height above ground minus issued
            target [m], and issued target derivative [m/s] (used only while driving).
        wheel_x_b, wheel_heading_x: (N,2) wheel-center offsets from root [m], projected onto
            body X (fork) and yaw-only heading X (air centering), respectively.
        wheel_rim_speed: (N,2) signed rolling speeds [m/s], positive for forward ground
            motion, computed by the adapter from joint speed, calibrated radius and sign.
        fork_threshold_enabled: bool, fixed per episode. True for standalone flat and
            ordinary births; false for landing air/preset births, including after handoff.
        leg_or_guide_contact, other_undesired_contact: bool, any effective contact during
            this policy step in each penalty group (main wheels excluded from both).
        joint_pos, joint_vel, previous_joint_vel, torque, action, previous_action,
            previous_previous_action: (N,6), all in INTERFACE order. Angles are actual
            asset coordinates; torque is applied drive effort [Nm]; actions are policy
            outputs before actuator mapping. Caller updates history every policy step.

    Parameters (no hardware or undecided tuning defaults):
        leg_lower_rad, leg_upper_rad: (4,) tensors, actual hard angle limits in LF/LR/RF/RR order.
        height_fraction: scalar or (N,) tensor, flat height curriculum fraction; landing inherits it.
        height_wide_weight: initial wide-kernel weight >= 0; height_gate_shape: positive exponent shape.
        vx_tol_max, vx_tol_knee, wz_tol_max, wz_tol_knee: positive active tracking tolerance
            parameters in the axis units, for tol(|cmd|) = max * |cmd| / (knee + |cmd|).
        wz_tol_reference_rad_s: speed at which to evaluate the yaw tolerance floor and zero-yaw tight width.
        vx_error_sigma, wz_error_sigma: positive broad error-kernel denominators (axis units squared).
    """
    drive, air, catch, rise = (phase == value for value in (DRIVE, AIR, CATCH, RISE))
    drop = air | catch
    controlled = drive | drop | rise
    on_ground_terms = drive | catch | rise  # CATCH does not revert to AIR on a bounce.
    p = parameters
    s = state

    vx_active, wz_active = s["vx_active"], s["wz_active"]
    yaw = s["yaw"]

    vx_w, vy_w, vz_w = s["velocity_w"].unbind(-1)
    cy, sy = yaw.cos(), yaw.sin()
    forward = heading_forward_velocity(s["velocity_w"], yaw)
    # L1 depends on axes: use current yaw axes, not world XYZ or full tilted body axes.
    horizontal_l1 = forward.abs() + (vy_w * cy - vx_w * sy).abs()
    vx_error = forward - s["vx_cmd"]
    wx, wy, wz = s["angular_velocity"].unbind(-1)
    wz_target = torch.where(wz_active & ~rise, s["wz_cmd"], 0.0)
    wz_error = wz - wz_target
    one = torch.ones_like(vz_w)
    steady_scale = torch.where(rise, 0.5, one)

    h_error = s["height_error"]
    # Clamp the annealing fraction before multiplying by the initial weight.
    fraction = torch.as_tensor(p["height_fraction"], device=h_error.device, dtype=h_error.dtype)
    wide_weight = p["height_wide_weight"] * ((0.8 - fraction) / 0.2).clamp(0.0, 1.0)
    tight_height = torch.exp(-h_error.square() / 0.001)
    wide_height = torch.exp(-h_error.square() / 0.025)
    height = (tight_height + wide_weight * wide_height) / (1.0 + wide_weight)
    height_gate = motion_height_factor(h_error, p["height_gate_shape"])

    gx, gy = s["gravity"][:, :2].unbind(-1)
    tilt_sq = torch.where(air, 0.0, gx.square()) + gy.square()
    tilt = -100.0 * tilt_sq
    tilt_floor = -one
    angular_xy_sq = wx.square() + wy.square()
    angular_xy_rate = -flat_angular_xy_cost(wx, wy)
    # Only driving follows the height target derivative; AIR/CATCH penalize raw world vz.
    vz_error = vz_w - torch.where(drive, s["height_target_rate"], 0.0)
    vertical_rate = -vz_error.square()
    fork_threshold = s["fork_threshold_enabled"]
    if terrain_masks is not None:
        nonflat, pyramid = terrain_masks
        # A scan median can jump at a riser; don't use its change as a velocity target
        # or let a pyramid riser suppress otherwise correct motion tracking.
        vertical_rate = torch.where(nonflat, -0.10 * s["velocity"][:, 2].square(), vertical_rate)
        angular_xy_rate = torch.where(nonflat, -0.05 * angular_xy_sq, angular_xy_rate)
        tilt = torch.where(nonflat, -20.0 * tilt_sq, tilt)
        height_gate = torch.where(pyramid, 1.0, height_gate)
        fork_threshold = fork_threshold & ~pyramid

    vx_bonus = motion_bonus(s["vx_cmd"], vx_error, p["vx_tol_max"], p["vx_tol_knee"]) * height_gate
    vx_cost = torch.expm1(-vx_error.square() / p["vx_error_sigma"])
    yaw_cost = -zero_yaw_cost(wz, p)
    stairs = None
    if stair_rewards is not None and terrain_masks is not None:
        # A free driver crossing a tower, and a stair driver reaching rough ground,
        # retain their original surface rewards. Reverse descent is a descent.
        stairs = terrain_masks[1] & s["stair_route"] & drive
        ascent = s["stair_ascent"]

        def stair_penalty(name, squared_error, original):
            coefficient = torch.where(ascent, stair_rewards["up_" + name], stair_rewards["down_" + name])
            return torch.where(stairs, -coefficient * squared_error, original)

        k = torch.where(ascent, stair_rewards["up_orientation"], stair_rewards["down_orientation"])
        stair_tilt = k * tilt_sq
        if "pitch_clip_deg" in stair_rewards:
            # gx² = sin²(pitch). Keep the original roll cap and small-angle response.
            cap = torch.where(ascent, stair_rewards["up_orientation_clip"], stair_rewards["down_orientation_clip"])
            knee = k.reciprocal()
            end = sin(radians(stair_rewards["pitch_clip_deg"])) ** 2
            extra = (gx.square() - knee).clamp_min(0.0) * (cap - 1.0) / (end - knee)
            stair_tilt = stair_tilt.clamp_max(1.0) + extra
            tilt_floor = torch.where(stairs, -cap, tilt_floor)
        tilt = torch.where(stairs, -stair_tilt, tilt)
        angular_xy_rate = stair_penalty("angular_xy", angular_xy_sq, angular_xy_rate)
        vertical_rate = stair_penalty("vertical_velocity", s["velocity"][:, 2].square(), vertical_rate)
        bonus, cost = stair_velocity_rates(s["velocity"][:, 0], s["vx_cmd"], stair_rewards)
        vx_bonus = torch.where(stairs, bonus, vx_bonus)
        vx_cost = torch.where(stairs, cost, vx_cost)
        yaw_cost = torch.where(stairs, torch.expm1(-(wz / stair_rewards["zero_yaw_sigma_rad_s"]).square()), yaw_cost)

    dx = s["wheel_x_b"][:, 0] - s["wheel_x_b"][:, 1]
    leg_contact, other_contact = s["leg_or_guide_contact"], s["other_undesired_contact"]
    contact_rate = torch.where(
        other_contact | (leg_contact & ~rise), -2.0, torch.where(leg_contact, -1.0, torch.zeros_like(vz_w))
    )

    if terrain_masks is not None and guide_contact_scale != 1.0:
        # The entire 10 ms interval must be clear of leg and chassis strikes.
        guide_only = terrain_masks[1] & drive & leg_contact & ~s["leg_contact"] & ~other_contact
        contact_rate = torch.where(guide_only, contact_rate * guide_contact_scale, contact_rate)

    costs = joint_costs(s, p["leg_lower_rad"], p["leg_upper_rad"], dt, stairs=stairs, stair_rewards=stair_rewards)
    smooth_scale = torch.where(drop, 0.4, one)

    def paid(name, rate, enabled, lower=-1.0, upper=1.0, scale=1.0):
        clipped = rate.clamp(lower, upper)
        if diagnostics is not None:
            diagnostics[name] = (rate * scale, clipped * scale, enabled, (rate < lower) | (rate > upper))
        return torch.where(enabled, clipped * dt, 0.0) * scale

    center_error_sq = s["wheel_heading_x"].square()
    rim_error_sq = (s["wheel_rim_speed"] - forward[:, None]).square()
    if diagnostics is not None:
        for name, value in (
            ("height_tight_kernel", tight_height),
            ("height_wide_kernel", wide_height),
            ("height_wide_weight", wide_weight.expand_as(height)),
            ("height_abs_error_m", h_error.abs()),
        ):
            diagnostics[name] = (value, value, drive, torch.zeros_like(drive))
    return {
        "track_lin_vel": paid("track_lin_vel", vx_bonus, drive & vx_active),
        "lin_vel_error": paid("lin_vel_error", vx_cost, drive & vx_active),
        "track_ang_vel": paid(
            "track_ang_vel", yaw_motion_bonus(wz_target, wz_error, p) * height_gate, drive & wz_active
        ),
        "ang_vel_error": paid(
            "ang_vel_error", torch.expm1(-wz_error.square() / p["wz_error_sigma"]), drive | rise, scale=steady_scale
        ),
        "zero_yaw_error": paid("zero_yaw_error", yaw_cost, drive & (wz_target == 0)),
        "stand_still": paid("stand_still", -horizontal_l1, (drive & ~vx_active) | rise, scale=steady_scale),
        "track_height": paid("track_height", height, drive),
        "vertical_velocity": paid("vertical_velocity", vertical_rate, drive | drop),
        "angular_xy": paid("angular_xy", angular_xy_rate, controlled),
        "orientation": paid("orientation", tilt, controlled, tilt_floor, one, scale=torch.where(rise, 0.6, one)),
        "no_fork_square": paid("no_fork_square", -(5.0 * dx).square(), on_ground_terms),
        "no_fork": paid("no_fork", -(dx.abs() > fork_threshold_m).to(dx.dtype), drive & fork_threshold),
        "undesired_contact": paid("undesired_contact", contact_rate, on_ground_terms, -2.0, 0.0),
        **{
            name: paid(name, -cost * (1 if name in ("joint_torque", "leg_soft_limits") else smooth_scale), controlled)
            for name, cost in costs.items()
        },
        "air_wheel_center": paid(
            "air_wheel_center", 4.0 * torch.expm1(-center_error_sq / 0.02).mean(-1), air, -4.0, 0.0
        ),
        "air_wheel_speed": paid("air_wheel_speed", 6.0 * torch.expm1(-rim_error_sq.mean(-1) / 1.0), air, -6.0, 0.0),
    }
