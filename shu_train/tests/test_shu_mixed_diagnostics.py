from math import pi

import pytest
import torch

from shu_train.wheelleg.shu_mixed_diagnostics import FORWARD_DOWN, FORWARD_UP, FREE, REVERSE_DOWN, ShuMixedDiagnostics


def make_diagnostics(n, **window):
    return ShuMixedDiagnostics(
        n,
        "cpu",
        wheels=[2, 0],
        guides=[1],
        body_count=4,
        physics_dt=0.002,
        step_dt=0.01,
        contact_force_n=10.0,
        **window,
    )


def test_timeout_fractions_weight_all_ended_episodes_and_atlas_episodes():
    log = make_diagnostics(5)
    t = torch.tensor
    flags = dict(
        terminated=t([False, False, False, True, False]),
        timeout=t([True, True, True, False, False]),
        physical_failure=t([False, False, False, True, False]),
        numerical_failure=t([False] * 5),
        boundary_timeout=t([True, False, False, False, False]),
        normal_time_limit=t([False, True, True, False, False]),
        atlas=t([True, True, False, True, True]),
    )
    log.record_ended(t([0]), **flags)
    log.record_ended(t([1, 2, 3, 4]), **flags)
    stats = log.take()
    assert stats["Mixed/all/ended_episode_count"] == 4
    assert stats["Mixed/atlas/ended_episode_count"] == 3
    assert stats["Mixed/all/boundary_timeout_fraction"] == 1 / 4
    assert stats["Mixed/all/normal_time_limit_fraction"] == 2 / 4
    assert stats["Mixed/atlas/boundary_timeout_fraction"] == 1 / 3
    assert stats["Mixed/atlas/normal_time_limit_fraction"] == 1 / 3
    assert log.take() == {}


def births(diag, ids, route, yaw, *, lip=None, oblique=None, tick=0):
    diag.reset(
        torch.tensor(ids),
        route=torch.tensor(route),
        with_lip=torch.tensor(lip or [False] * len(ids)),
        oblique=torch.tensor(oblique or [False] * len(ids)),
        spawn_yaw_rad=torch.tensor(yaw, dtype=torch.float32),
        tick=tick,
    )


def step(diag, deltas, vx, *, complete=None, invalid=None):
    diag.step_route(
        torch.tensor(deltas, dtype=torch.float32),
        torch.tensor(vx, dtype=torch.float32),
        completed=torch.tensor(complete or [False] * len(vx)),
        invalid_motion=torch.tensor(invalid or [False] * len(vx)),
    )


def end_flags(*outcomes):
    return {
        "terminated": torch.tensor([x in ("fall", "numeric", "other") for x in outcomes]),
        "timeout": torch.tensor([x == "timeout" for x in outcomes]),
        "physical_failure": torch.tensor([x == "fall" for x in outcomes]),
        "numerical_failure": torch.tensor([x == "numeric" for x in outcomes]),
    }


def test_stall_projects_onto_signed_oblique_spawn_heading_and_requires_one_second():
    diag = make_diagnostics(6)
    births(
        diag,
        list(range(6)),
        [FORWARD_UP, REVERSE_DOWN, FORWARD_DOWN, FORWARD_UP, FREE, FORWARD_DOWN],
        [pi / 2, -pi / 2, pi / 2, pi / 2, 0, 0],
        oblique=[True] * 4 + [False, False],
    )
    # First two both advance +Y despite opposite chassis yaw and commands. The next
    # moves sideways, the fourth moves backwards, and the last is exactly at 5 cm.
    deltas = [[0, 0.001], [0, 0.001], [0.01, 0], [0, -0.001], [0, 0], [0.0005, 0]]
    vx = [1, -1, 1, 1, 1, 1]
    for _ in range(99):
        step(diag, deltas, vx)
    assert not diag.stuck_now.any()
    step(diag, deltas, vx)
    assert diag.stuck_now.tolist() == [False, False, True, True, False, False]
    assert diag.ever_stuck.tolist() == diag.stuck_now.tolist()


def test_stall_is_rolling_and_interrupted_by_zero_command_invalid_motion_or_reset():
    diag = make_diagnostics(3, window_s=0.025, distance_m=0.07)  # three 10 ms policy steps
    births(diag, [0, 1, 2], [FORWARD_UP] * 3, [0] * 3)
    still = [[0, 0]] * 3
    step(diag, [[0.08, 0]] * 3, [1] * 3)
    step(diag, still, [1] * 3)
    step(diag, still, [1] * 3)
    assert not diag.stuck_now.any()
    step(diag, still, [1, 0, 1], invalid=[False, False, True])
    assert diag.stuck_now.tolist() == [True, False, False]
    births(diag, [0], [FORWARD_DOWN], [0], tick=20)
    for _ in range(2):
        step(diag, still, [1] * 3)
    assert not diag.stuck_now.any()
    assert not diag.ever_stuck.any()
    step(diag, still, [1] * 3)
    assert diag.stuck_now.all()
    step(diag, [[0.08, 0]] * 3, [1] * 3, complete=[True, False, False])
    assert not diag.stuck_now.any()
    assert diag.ever_stuck.all()
    assert diag.completed.tolist() == [True, False, False]


def test_mixed_stall_windows_wrap_clear_and_restart_independently():
    diag = make_diagnostics(4, window_s=1.0, up_window_s=2.0)
    births(diag, range(4), [FORWARD_UP, FORWARD_UP, FORWARD_DOWN, REVERSE_DOWN], [0] * 4)
    vx = [2, 2, 2, -2]
    for _ in range(199):
        step(diag, [[0, 0], [0.00025, 0], [0, 0], [0, 0]], vx)
    assert diag.stuck_steps.tolist() == [0, 0, 100, 100]
    step(diag, [[0, 0], [0.00025, 0], [0, 0], [0, 0]], vx)
    assert diag.stuck_steps.tolist() == [1, 0, 101, 101]
    step(diag, [[0.08, 0], [0.08, 0], [0.08, 0], [-0.08, 0]], vx)
    assert not diag.stuck_steps.any()
    for _ in range(199):
        step(diag, [[0, 0]] * 4, vx)
    assert diag.stuck_steps.tolist() == [0, 0, 100, 100]
    step(diag, [[0, 0]] * 4, vx, complete=[False, True, False, False])
    assert diag.stuck_steps.tolist() == [1, 0, 101, 101]
    births(diag, [0, 2], [FORWARD_DOWN, FORWARD_UP], [0, 0])
    for _ in range(100):
        step(diag, [[0, 0]] * 4, vx)
    assert diag.stuck_steps.tolist() == [1, 0, 0, 201]


def test_500hz_world_fz_is_per_wheel_and_guide_proxy_uses_net_force_magnitude():
    diag = make_diagnostics(2)
    births(diag, [0, 1], [REVERSE_DOWN, FREE], [pi, 0], lip=[True, False], oblique=[True, False], tick=5)
    a = torch.tensor([[[300.0, 0, -40], [12, 0, 0], [200, 0, 50], [0, 0, 8]]] * 2)
    b = torch.tensor([[[0.0, 0, 70], [0, 0, 0], [0, 0, 10], [0, 0, 25]]] * 2)
    diag.sample_contacts(5, a * 100)  # stale birth sample
    diag.sample_contacts(6, a)
    diag.sample_contacts(6, a * 100)  # shared action/done hook at the same tick
    diag.sample_contacts(7, b)
    diag.sample_contacts(8, b * torch.nan)
    step(diag, [[0, 0]] * 2, [-1, 1], complete=[True, True])
    diag.sample_contacts(9, b * 100)  # after first completed crossing
    torch.testing.assert_close(diag.wheel_fz_peak_n, torch.tensor([[50.0, 70], [0, 0]]))
    torch.testing.assert_close(diag.wheel_fz_impulse_ns, torch.tensor([[0.12, 0.14], [0, 0]]))
    stats = diag.summarize(torch.arange(2), **end_flags("timeout", "timeout"))
    group = (REVERSE_DOWN, 1, 1)
    assert stats["episode_count"].sum().item() == 1
    assert stats["completed_count"][group] == stats["timeout_count"][group] == 1
    assert stats["bad_force_sample_count"][group] == 1
    assert stats["guide_contact_episode_count"][group] == stats["non_main_contact_episode_count"][group] == 1
    assert stats["non_main_peak_max_n"][group] == 25
    assert stats["guide_peak_max_n"][group] == 12
    assert stats["non_main_contact_s_sum"][group].item() == pytest.approx(0.004)
    assert stats["guide_contact_s_sum"][group].item() == pytest.approx(0.002)


def test_summary_separates_termination_causes_and_keeps_birth_strata():
    diag = make_diagnostics(7, window_s=0.01)
    births(
        diag,
        list(range(7)),
        [FORWARD_UP, FORWARD_UP, FORWARD_DOWN, REVERSE_DOWN, REVERSE_DOWN, FREE, FORWARD_DOWN],
        [0, 0.1, 0, pi, pi, 0, 0],
        lip=[False, True, False, False, True, False, False],
        oblique=[False, True, False, False, False, False, False],
    )
    step(diag, [[0, 0]] * 7, [1, 1, 1, -1, -1, 1, 1], complete=[True, False, False, False, False, True, False])
    stats = diag.summarize(torch.arange(7), **end_flags("fall", "fall", "timeout", "numeric", "other", "fall", None))
    assert stats["episode_count"].shape == (3, 2, 2)
    assert stats["episode_count"].sum() == 5
    assert stats["completed_count"][FORWARD_UP, 0, 0] == stats["fall_count"][FORWARD_UP, 0, 0] == 1
    assert stats["incomplete_count"][FORWARD_UP, 0, 0] == 0
    assert stats["fall_count"][FORWARD_UP, 1, 1] == stats["stuck_episode_count"][FORWARD_UP, 1, 1] == 1
    assert stats["timeout_count"][FORWARD_DOWN, 0, 0] == 1
    assert stats["numerical_failure_count"][REVERSE_DOWN, 0, 0] == 1
    assert stats["other_termination_count"][REVERSE_DOWN, 1, 0] == 1
    assert stats["fall_count"].sum() == 2


def test_rollout_drains_ended_groups_only_and_combines_counts_weighted_means_and_peaks():
    diag = make_diagnostics(2)
    assert diag.take() == {}
    with torch.inference_mode():
        births(diag, [0, 1], [FORWARD_UP, FORWARD_DOWN], [0, 0])
        sample = torch.zeros((2, 4, 3))
        # Forward-down stays alive through the first drain but already has a stall and a measured force.
        sample[1, 2, 2] = 25
        for tick in range(1, 101):
            sample[0, 2, 2] = 50 if tick == 100 else 0
            diag.sample_contacts(tick, sample)
            step(diag, [[0, 0]] * 2, [1, 1], complete=[tick == 100, False])
        diag.record_ended(torch.tensor([0]), **end_flags("timeout", None))
        births(diag, [0], [FORWARD_UP], [0], tick=100)
        sample[0, 2, 2] = 100
        diag.sample_contacts(101, sample)
        diag.record_ended(torch.tensor([0]), **end_flags("fall", None))
        births(diag, [0], [REVERSE_DOWN], [pi], lip=[True], tick=101)
        diag.record_ended(torch.tensor([0]), **end_flags("numeric", None))
    log = diag.take()  # runner can call outside inference_mode
    prefix = "Mixed/forward_up/plain/straight/"
    assert log[prefix + "episode_count"] == 2
    assert log[prefix + "completion_rate"] == log[prefix + "fall_rate"] == 0.5
    assert log[prefix + "left_fz_impulse_ns_mean"] == pytest.approx(0.15)
    assert log[prefix + "left_fz_peak_max_n"] == 100
    reverse = "Mixed/reverse_down/lip/straight/"
    assert log[reverse + "numerical_failure_count"] == 1
    assert reverse + "left_fz_peak_max_n" not in log
    assert not any(k.startswith("Mixed/forward_down/") for k in log)
    assert diag.take() == {}
    with torch.inference_mode():
        diag.record_ended(torch.tensor([1]), **end_flags(None, "timeout"))
    next_log = diag.take()
    down = "Mixed/forward_down/plain/straight/"
    assert next_log[down + "stuck_episode_count"] == 1
    assert next_log[down + "left_fz_impulse_ns_mean"] == pytest.approx(101 * 0.002 * 25)
    assert all(k.startswith(down) for k in next_log)


def staircase_diagnostics():
    geometry = dict(first_edge_x_m=1.1, step_width_m=0.6, platform_width_m=4.0)
    terrain = {
        "rows": 2,
        "profiles": {k: {"geometry": geometry} for k in ("pyramid_up", "pyramid_down")},
        "stair_lip": {"width_m": 0.1},
        "tile_size_m": (12, 12),
        "stair_levels": {k: [{"step_count": 1}, {"step_count": 3}] for k in ("up", "down")},
    }
    diag = make_diagnostics(5, terrain=terrain, wheel_radius_m=0.06, wheel_electrical_limit_nm=4.0)
    route = torch.tensor([FORWARD_UP, FORWARD_UP, REVERSE_DOWN, FREE, FREE])
    diag.reset(
        torch.arange(5),
        route=route,
        with_lip=torch.tensor([0, 0, 1, 0, 0], dtype=torch.bool),
        oblique=route == REVERSE_DOWN,
        spawn_yaw_rad=torch.zeros(5),
        tick=0,
        row=torch.tensor([0, 1, 1, 0, 1]),
        origin_xy=torch.tensor([[12.0, -6.0]] * 5),
        flat_replay=torch.tensor([0, 0, 0, 1, 0], dtype=torch.bool),
    )
    return diag


def stair_sample(diag, xy, contact=True, complete=False):
    state = dict(
        wheel_position_w=torch.tensor([12.0, -6.0, 0.0]) + torch.tensor([*xy, 0.0]).expand(5, 2, 3),
        wheel_contact=torch.full((5, 2), contact),
        velocity=torch.ones(5, 3),
        pitch=torch.zeros(5),
        angular_velocity=torch.zeros(5, 3),
        wheel_velocity=torch.ones(5, 2),
        torque=torch.ones(5, 6),
        wheel_torque=torch.ones(5, 2),
    )
    diag.step_route(
        torch.zeros(5, 2),
        torch.tensor([1.0, 1.0, -1.0, 1.0, 1.0]),
        completed=torch.full((5,), complete),
        invalid_motion=torch.zeros(5, dtype=torch.bool),
        state=state,
        legs=[0, 1, 3, 4],
    )


def test_milestones_require_double_support_use_per_step_denominators_and_latch_first_completion():
    diag = staircase_diagnostics()
    with torch.inference_mode():
        stair_sample(diag, (0.0, 1.96))
        stair_sample(diag, (0.0, 2.25), contact=False)
        assert diag.stairs.best.tolist() == [0] * 5
        for _ in range(5):
            stair_sample(diag, (0.0, 2.25))
        stair_sample(diag, (0.0, 3.23))
        # The reverse descent lip shifts the drop 10 cm outward.
        assert diag.stairs.best.tolist() == [1, 3, 2, 0, 0]
        stair_sample(diag, (0.0, 3.9), complete=True)
        stair_sample(diag, (0.0, 0.0))
        diag.record_ended(torch.arange(5), **end_flags("timeout", "fall", "timeout", "fall", "timeout"))
    out = diag.take()
    prefix = "Stairs/forward_up/"
    assert out[prefix + "step_1_attempts"] == 2
    assert out[prefix + "step_3_attempts"] == 1
    assert out[prefix + "step_3_success_rate"] == 1.0
    assert out[prefix + "fall_before_finish_rate"] == 0
    assert out[prefix + "completion_time_s"] == pytest.approx(0.09)
    assert out[prefix + "first_recovery_s"] == pytest.approx(0.07)
    assert out[prefix + "airborne_s_mean"] == pytest.approx(0.01)
    assert out["Stairs/reverse_down/approach_cmd_m_s"] == -1.0
    assert diag.take() == {}


def test_encoder_uses_matching_state_excludes_nonflat_free_and_drains_before_first_reset():
    diag = staircase_diagnostics()
    truth = torch.zeros(5)
    with torch.inference_mode():
        diag.record_encoder(torch.tensor([1.0, 2.0, torch.nan, 4.0, 5.0]), truth)
    log = diag.take()
    assert log["Encoder/flat_vx_mae_m_s"] == 4
    assert log["Encoder/stair_approach_vx_mae_m_s"] == 1.5
    assert log["Encoder/stair_approach_samples"] == 2
    with torch.inference_mode():
        stair_sample(diag, (1.95, 0.0), contact=False)
        diag.record_encoder(torch.ones(5), truth)
        stair_sample(diag, (2.23, 0.0))
        diag.record_encoder(3 * torch.ones(5), truth)
    log = diag.take()
    assert log["Encoder/stair_airborne_vx_mae_m_s"] == 1
    assert log["Encoder/stair_landing_vx_mae_m_s"] == 3
    assert log["Encoder/stair_impact_window_vx_mae_m_s"] == 2
    assert "Encoder/stair_approach_vx_mae_m_s" not in log
    assert diag.take() == {}


def test_motor_clip_counts_physics_ticks_not_number_of_joints_and_excludes_numerical():
    from shu_train.wheelleg.tensor_ops import motor_torque

    diag = staircase_diagnostics()
    q = torch.zeros(5, 6)
    target = q.clone()
    target[0, [2, 5]] = 4.5  # above electrical limit but below mechanical clamp
    target[1, 0] = 20.0
    args = q, q, q, target, q, torch.ones_like(q), torch.full((6,), 5.0), torch.tensor(6.0), torch.tensor(100.0), [2, 5]
    torch.testing.assert_close(motor_torque(*args, diagnostics=diag), motor_torque(*args))
    diag.record_motor_limits(q, q, [2, 5])
    diag.record_ended(torch.arange(5), **end_flags("timeout", "numeric", "fall", "timeout", "timeout"))
    log = diag.take()
    assert log["Stairs/forward_up/attempts"] == 1
    assert log["Stairs/forward_up/motor_clip_fraction"] == 0.5
    assert log["Stairs/reverse_down/motor_clip_fraction"] == 0
    assert log["Stairs/reverse_down/fall_before_finish_rate"] == 1
    assert "Stairs/forward_up/step_3_success_rate" not in log


def test_turning_stall_uses_current_yaw_and_each_issued_sign():
    diag = make_diagnostics(3)
    diag.bidirectional = True
    births(diag, [0, 1, 2], [FORWARD_UP, FORWARD_DOWN, FORWARD_UP], [0, 0, 0])
    no = torch.zeros(3, dtype=torch.bool)
    for i in range(100):
        yaw = torch.full((3,), i * pi / 99)
        vx = torch.tensor([1.0, -1.0, 1.0])
        delta = torch.stack((yaw.cos(), yaw.sin()), dim=1) * vx[:, None] * 0.01
        delta[-1] = 0
        diag.step_route(delta, vx, completed=no, invalid_motion=no, state={"yaw": yaw})
    assert diag.stuck_now.tolist() == [False, False, True]
