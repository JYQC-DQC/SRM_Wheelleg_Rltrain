"""CPU only. Command bounds, durations and success predicates here are synthetic test inputs."""

from math import pi
from pathlib import Path

import pytest
import torch
import yaml

from shu_train.wheelleg.shu_commands import ShuCommands
from shu_train.wheelleg.shu_curriculum import (
    BRAKE_REVERSE,
    COMBINED,
    DASH,
    STAND,
    STRAIGHT,
    TURN,
    FlatCommandCurriculum,
)


def settings(kind=STRAIGHT, **overrides):
    cfg = dict(
        segment_probabilities=[float(i == kind) for i in range(6)],
        segment_duration_s=(0.03, 0.03),
        height_duration_s=(0.02, 0.02),
        vx_range_m_s=(-4, 4),
        wz_range_rad_s=(-5, 5),
        dash_speed_abs_m_s=(2.0, 3.0),
        height_range_m=(0.16, 0.36),
        combined_wz_limit_rad_s=2.0,
        linear_slew_m_s2=2.0,
        angular_slew_rad_s2=10.0,
    )
    return dict(cfg, **overrides)


def ordinary(c):
    z = torch.zeros_like(c.kind, dtype=torch.bool)
    c.prepare(~z, z, z, c.steps)


def observed(c):
    return torch.stack((c.value[:, 0], c.value[:, 2], c.height[:, 0]), -1)


def test_wide_height_kernel_uses_rollout_bucket_snapshot_after_midbatch_promotion():
    fractions = [0.25] * 6
    fractions[STRAIGHT], fractions[TURN] = 0.65, 0.35
    flat = FlatCommandCurriculum(fractions, 1, "cpu")
    commands = ShuCommands(settings(), 2, "cpu", flat=flat)
    ids = torch.arange(2)
    commands.reset(ids)
    commands.begin_rollout()
    yes = torch.tensor([True])
    straight = torch.tensor([STRAIGHT])
    flat.record(straight, flat.fraction[straight], yes, yes, ~yes, ~yes)
    commands.reset(ids[:1])  # a brand-new segment already uses the promoted command range
    commands.kind[1] = TURN
    assert commands.fraction.tolist() == pytest.approx([0.75, 0.65])
    assert commands.reward_height_fraction.tolist() == pytest.approx([0.65, 0.35])
    commands.begin_rollout()
    assert commands.reward_height_fraction.tolist() == pytest.approx([0.75, 0.35])
    commands.kind[1] = STRAIGHT  # recurrent segments use the new batch's level too
    assert commands.reward_height_fraction.tolist() == pytest.approx([0.75, 0.75])


@pytest.mark.parametrize("fraction", [0.25, 1.0])
def test_dash_targets_use_two_signed_bands(fraction):
    torch.manual_seed(21)
    ids = torch.arange(2048)
    c = ShuCommands(settings(DASH), len(ids), "cpu", flat=FlatCommandCurriculum(fraction, 512, "cpu"))
    c.reset(ids)
    vx = c.target[:, 0]
    assert ((vx.abs() >= 2 * fraction) & (vx.abs() <= 3 * fraction)).all()
    assert 0.45 < (vx > 0).float().mean() < 0.55


def test_resampled_height_is_issued_in_one_tick():
    ids = torch.arange(4)
    c = ShuCommands.for_mixed(settings(height_duration_s=(2, 2)), len(ids), "cpu")
    c.reset(ids)
    c.height.fill_(0.1)
    c.height_remaining.zero_()
    ordinary(c)
    torch.testing.assert_close(c.height, c.height_target, rtol=0, atol=0)
    torch.testing.assert_close(c.height_rate, (c.height[:, 0] - 0.1) / 0.01)
    ordinary(c)
    assert not c.height_rate.any()


def test_motion_bucket_change_does_not_restart_independent_height_clock():
    courses = [1.0] * 6
    courses[TURN] = 0.25
    c = ShuCommands(settings(TURN), 1, "cpu", flat=FlatCommandCurriculum(courses, 512, "cpu"))
    c.reset(torch.tensor([0]))
    c.kind.fill_(STRAIGHT)
    c.fraction.fill_(1.0)
    c.height.fill_(0.35)
    c.height_target.copy_(c.height)
    c.height_remaining.fill_(1)
    c.remaining.zero_()
    ordinary(c)
    assert c.kind.item() == TURN and c.fraction.item() == 0.25
    assert c.height.item() == pytest.approx(0.35)
    assert c.height_remaining.item() == 1
    c.height_remaining.zero_()
    ordinary(c)
    assert 0.235 <= c.height.item() <= 0.285


def test_exact_100hz_segments_and_actual_issued_errors_not_endpoint_or_raw_target():
    c = ShuCommands(settings(vx_range_m_s=(1.5, 1.5)), 1, "cpu", flat=FlatCommandCurriculum(0.4, 5, "cpu"))
    c.reset(torch.tensor([0]))
    z = torch.tensor([False])
    received = []

    def criterion(kind, mae, mag):
        received.append((kind.clone(), mae.clone(), mag.clone()))
        return (mae[:, 0] < 0.1) & (mae[:, 2] < 0.01)

    for tick in range(3):
        ordinary(c)
        assert c.value[0, 0].item() == pytest.approx((tick + 1) * 0.02)
        actual = observed(c)
        actual[0, 0] += 0.18 if tick == 0 else 0.03
        c.finish(actual, z, z, criterion)
        assert len(received) == int(tick == 2)
    kind, mae, mag = received[0]
    assert kind.item() == STRAIGHT and mae[0].tolist() == pytest.approx([0.08, 0, 0])
    assert mag[0, 0].item() == pytest.approx(0.04) and c.flat.successes[STRAIGHT] == 1
    ordinary(c)
    assert c.steps.item() == 0 and c.remaining.item() == 3


def test_falls_win_on_last_tick_and_early_interrupt_not_a_success():
    n = 5
    flat = FlatCommandCurriculum(0.5, 10, "cpu")
    c = ShuCommands(settings(), n, "cpu", flat=flat)
    ids = torch.arange(n)
    c.reset(ids)
    seen = []

    def criterion(k, mae, mag):
        seen.extend(k.tolist())
        return torch.ones_like(k, dtype=torch.bool)

    for tick in range(3):
        ordinary(c)
        fell = ((ids == 0) & (tick == 0)) | ((ids == 1) & (tick == 2))
        cut = ((ids == 2) & (tick == 1)) | ((ids == 3) & (tick == 2))
        c.finish(observed(c), fell, cut, criterion)
        if tick < 2:
            c.reset(ids[fell | cut])
    # id0/id2 started new segments and haven't finished. id1 final-tick fall is not a success.
    assert flat.completed[STRAIGHT] == 2 and flat.successes[STRAIGHT] == 2 and flat.attempts[STRAIGHT] == 4
    assert flat.falls[STRAIGHT] == 2 and flat.interruptions[STRAIGHT] == 1 and seen == [STRAIGHT, STRAIGHT]


def test_air_handoff_keeps_straight_zero_and_active_turn_signed():
    c = ShuCommands.for_mixed(settings(vx_range_m_s=(1.5, 1.5), segment_duration_s=(1.0, 1.0)), 2, "cpu")
    ids = torch.arange(2)
    c.reset(ids)
    c.kind[1] = TURN
    c.target[1] = torch.tensor([0.0, 0.0, -1.0])
    air = torch.ones(2, dtype=torch.bool)
    z = ~air
    c.prepare(z, z, air, ids * 0)
    expected = torch.tensor([[1.5, 0.0, 0.0], [0.0, 0.0, -1.0]])
    torch.testing.assert_close(c.value, expected, rtol=0, atol=0)
    c.handoff(air)
    torch.testing.assert_close(c.value, expected, rtol=0, atol=0)
    c.finish(observed(c), z, z)
    c.prepare(air, z, air, ids * 0 + 1)
    torch.testing.assert_close(c.value, expected, rtol=0, atol=0)
    assert c.vx_active.tolist() == [True, False]
    assert c.wz_active.tolist() == [False, True]


@pytest.mark.parametrize("fraction", [1.0, 0.4])
def test_p1_active_turn_range_scales_with_its_bucket(fraction):
    policy = Path(__file__).resolve().parents[1] / "config/policies/p1/policy_meta.yaml"
    commands = yaml.safe_load(policy.read_text(encoding="utf-8"))["training"]["commands"]
    assert {"heading_kp", "heading_max_wz"}.isdisjoint(commands)
    assert commands["wz_range_rad_s"] == [-2 * pi, 2 * pi]
    commands.update(height_range_m=(0.2, 0.3), segment_probabilities=[float(i == TURN) for i in range(6)])
    torch.manual_seed(29)
    c = ShuCommands(commands, 512, "cpu", flat=FlatCommandCurriculum(fraction, 512, "cpu"))
    c.reset(torch.arange(512))
    ordinary(c)
    assert c.wz_active.all()
    turn = c.value[:, 2]
    assert -2 * pi * fraction <= turn.min().item() < -1.9 * pi * fraction
    assert 1.9 * pi * fraction < turn.max().item() <= 2 * pi * fraction


@pytest.mark.parametrize("kind", [STRAIGHT, DASH, BRAKE_REVERSE, STAND])
def test_zero_wz_segments_clear_previous_turn_on_first_tick(kind):
    c = ShuCommands.for_mixed(settings(TURN, wz_range_rad_s=(-1.0, -1.0)), 1, "cpu")
    c.reset(torch.tensor([0]))
    ordinary(c)
    assert c.value[0, 2] == pytest.approx(-0.1) and c.wz_active.item()
    c.kind.fill_(kind)
    c.target[0] = torch.tensor([0.0 if kind == STAND else -1.0, 0.0, 0.0])
    ordinary(c)
    assert c.value[0, 2] == 0 and not c.wz_active.item()
    assert c.value[0, 0].item() == pytest.approx(0.0 if kind == STAND else -0.02)


@pytest.mark.parametrize("rate", ["step", 200.0])
def test_turn_issues_exact_tiny_positive_target_after_negative_turn(rate):
    c = ShuCommands.for_mixed(settings(TURN, wz_range_rad_s=(-1.0, -1.0), angular_slew_rad_s2=rate), 1, "cpu")
    c.reset(torch.tensor([0]))
    ordinary(c)
    assert c.value[0, 2].item() == -1.0
    c.target[0, 2] = 1e-9
    ordinary(c)
    assert c.wz_active.item() and c.value[0, 2] == c.target[0, 2] > 0


def test_air_limit_by_birth_age_not_contact_or_drive_no_freeze_other_groups():
    c = ShuCommands.for_mixed(
        settings(
            COMBINED,
            segment_duration_s=(4, 4),
            combined_wz_limit_rad_s=5.0,
            linear_slew_m_s2=1000,
            angular_slew_rad_s2=1000,
        ),
        4,
        "cpu",
    )
    ids = torch.arange(4)
    c.reset(ids)
    c.target[:] = torch.tensor([4.0, 0.0, -4.0])
    air = ids < 2
    rise = ids == 2
    c.prepare(~rise, rise, air, torch.tensor([299, 300, 0, 123]))
    assert c.value[:, 0].tolist() == pytest.approx([2.5, 4, 0, 4])
    assert c.value[:, 2].tolist() == pytest.approx([-pi / 2, -4, 0, -4])
    c.finish(observed(c), ids < 0, ids < 0)
    c.target[0, 0] = -0.23
    c.prepare(ids == 3, rise, air, ids * 0 + 1)
    assert c.value[0, 0].item() == pytest.approx(-0.23)


def test_preset_holds_height_and_zero_motion_through_handoff_no_partial_flat_score():
    c = ShuCommands(settings(height_duration_s=(0.01, 0.01)), 2, "cpu", flat=FlatCommandCurriculum(1.0, 100, "cpu"))
    ids = torch.arange(2)
    rise = ids == 0
    z = ids < 0
    c.reset(ids)
    initial = c.height[0, 0].item()
    torch.manual_seed(17)
    for tick in range(8):  # many height boundaries and two motion changes in ordinary env 1
        c.prepare(~rise, rise, z, ids * 0 + tick)
        assert c.height[0, 0] == initial and c.height_target[0, 0] == initial and c.height_rate[0] == 0
        assert c.value[0].eq(0).all() and c.zero_translation[0]
        if tick == 7:
            c.handoff(rise)
            assert c.vx_active[0] and not c.wz_active[0] and c.value[0, 2] == 0
        c.finish(observed(c), z, z, lambda k, e, m: e.sum(-1) == 0)
    assert c.height_remaining[0] == 1 and c.height[0, 0] == initial
    for tick in range(2):
        ordinary(c)
        c.finish(observed(c), z, z, lambda k, e, m: e.sum(-1) == 0)
    assert c.flat.completed[STRAIGHT] == 3  # no credit for recovery/handoff fragment
    assert c.height[0, 0].item() != initial


def test_tiny_nonzero_semantics_and_brake_reverse_depend_on_previous_effective_vx():
    torch.manual_seed(22)
    c = ShuCommands.for_mixed(settings(BRAKE_REVERSE, segment_duration_s=(0.01, 0.01)), 100, "cpu")
    ids = torch.arange(100)
    c.reset(ids)
    ordinary(c)
    assert (c.kind == STRAIGHT).all() and not c.zero_translation.any()
    z = ids < 0
    c.finish(observed(c), z, z)
    c.value[:, 0] = 0.00003
    ordinary(c)
    assert (c.kind == BRAKE_REVERSE).all()
    assert (
        (c.target[:, 0] == 0).any()
        and (c.target[:, 0] == -0.00003).any()
        and torch.equal(c.zero_translation, c.target[:, 0] == 0)
    )
    assert not c.wz_active.any() and not c.value[:, 2].any()


def test_per_bucket_ranges_stand_height_expands_landing_gate_mixed_factory_and_reserved_vy():
    n = 2000
    torch.manual_seed(9)
    p = settings(STAND)
    flat = FlatCommandCurriculum([0.2, 1, 1, 1, 1, 1], 10, "cpu")
    c = ShuCommands(p, n, "cpu", flat=flat)
    c.reset(torch.arange(n))
    assert c.height.min() >= 0.239999 and c.height.max() <= 0.280001 and c.target.eq(0).all()
    meta = c.transfer_metadata()
    assert not meta["all_full"]
    for bad in (meta, dict(meta, all_full=True), {}, dict(meta, fractions=[1.0] * 6, all_full=1)):
        with pytest.raises(ValueError, match="landing"):
            ShuCommands(p, n, "cpu", landing_metadata=bad)
    flat.fraction.fill_(1.0)
    meta = c.transfer_metadata()
    with pytest.raises(ValueError, match="same final"):
        ShuCommands(dict(p, height_range_m=[0.16, 0.35]), n, "cpu", landing_metadata=meta)
    for driver in [ShuCommands(p, n, "cpu", landing_metadata=meta), ShuCommands.for_mixed(p, n, "cpu")]:
        ids = torch.arange(n)
        driver.reset(ids)
        assert driver.flat is None and (driver.fraction == 1).all()
        assert driver.height.min() < 0.17 and driver.height.max() > 0.35
        assert not driver.value[:, 1].any()  # vy_cmd reserved
        with pytest.raises(ValueError):
            driver.transfer_metadata()


def test_brake_only_profile_completes_real_transition_from_rest_for_curriculum():
    torch.manual_seed(993)
    n = 124
    flat = FlatCommandCurriculum(0.4, 1000, "cpu")
    c = ShuCommands(settings(BRAKE_REVERSE, segment_duration_s=(0.02, 0.02)), n, "cpu", flat=flat)
    ids = torch.arange(n)
    c.reset(ids)
    z = ids < 0
    for _ in range(2):
        ordinary(c)
        c.finish(observed(c), z, z, lambda k, e, m: e.sum(-1) == 0)
    incoming = c.value[:, 0].clone()
    assert incoming.ne(0).all() and flat.completed[BRAKE_REVERSE] == 0
    ordinary(c)
    assert (c.kind == BRAKE_REVERSE).all() and c.zero_translation.any() and (~c.zero_translation).any()
    torch.testing.assert_close(c.target[~c.zero_translation, 0], -incoming[~c.zero_translation])
    c.finish(observed(c), z, z, lambda k, e, m: e.sum(-1) == 0)
    ordinary(c)
    c.finish(observed(c), z, z, lambda k, e, m: e.sum(-1) == 0)
    assert flat.completed[BRAKE_REVERSE] == n and flat.successes[BRAKE_REVERSE] == n


def test_true_air_reset_starts_at_capped_target_but_a_later_air_segment_still_slews():
    c = ShuCommands.for_mixed(settings(COMBINED, segment_duration_s=(0.01, 0.01)), 2, "cpu")
    ids = torch.arange(2)
    air = ids == 0
    z = ids < 0
    c.reset(ids)
    c.target[:] = torch.tensor([3.0, 0.0, -4.0])
    c.prepare(~air, z, air, ids * 0)
    torch.testing.assert_close(c.value[0], torch.tensor([2.5, 0, -pi / 2]))
    torch.testing.assert_close(c.value[1], torch.tensor([0.02, 0.0, -0.1]))
    c.finish(observed(c), z, z)
    c.prepare(~air, z, air, ids * 0 + 1)
    assert 2.48 - 1e-6 <= c.value[0, 0] <= 2.5 and -pi / 2 - 1e-6 <= c.value[0, 2] <= -pi / 2 + 0.1 + 1e-6
    c.reset(ids[:1])
    c.target[0] = torch.tensor([-1.4, 0.0, 0.43])
    c.prepare(~air, z, air, ids * 0)
    torch.testing.assert_close(c.value[0], torch.tensor([-1.4, 0.0, 0.43]))


def test_bad_sample_cannot_win_on_exact_segment_boundary_even_if_criterion_accepts():
    c = ShuCommands(settings(segment_duration_s=(0.01, 0.01)), 3, "cpu", flat=FlatCommandCurriculum(0.4, 100, "cpu"))
    ids = torch.arange(3)
    c.reset(ids)
    ordinary(c)
    observed_state = observed(c)
    observed_state[1, 2] = float("nan")
    c.finish(observed_state, ids < 0, ids >= 0, lambda k, e, m: k >= 0, invalid=ids == 0)
    assert c.flat.interruptions[STRAIGHT] == 2 and c.flat.attempts[STRAIGHT] == 1 and c.flat.successes[STRAIGHT] == 1


def test_mixed_route_uses_own_speed_and_zero_wz_while_free_turns():
    c = ShuCommands.for_mixed(
        settings(TURN, wz_range_rad_s=(1.0, 1.0)),
        2,
        "cpu",
        route=dict(vx_range_m_s=(0.5, 0.5)),
    )
    ids = torch.arange(2)
    open_route = torch.tensor([False, True])
    no = torch.zeros(2, dtype=torch.bool)
    c.reset(ids, route=open_route)
    assert c.kind.tolist() == [TURN, STRAIGHT]
    torch.testing.assert_close(c.target, torch.tensor([[0.0, 0.0, 1.0], [0.5, 0.0, 0.0]]))
    for _ in range(30):
        c.prepare(~no, no, no, c.steps, route_open=open_route)
        c.finish(observed(c), no, no)
    torch.testing.assert_close(c.value, torch.tensor([[0.0, 0.0, 1.0], [0.5, 0.0, 0.0]]))
    assert c.wz_active.tolist() == [True, False] and c.vx_active.tolist() == [False, True]
    c.prepare(~no, no, no, c.steps, route_open=no)
    assert not c.value[1].any() and not c.vx_active[1]
    assert c.value[0, 2] == 1.0
    c.reset(ids[1:], route=no[1:])
    assert not c.route.any() and c.kind.tolist() == [TURN, TURN]


def test_prepare_reset_rows_isolates_survivors_keeps_route_gate_and_matches_first_full_prepare():
    from copy import deepcopy

    torch.manual_seed(19)
    n = 7
    ids = torch.arange(n)
    born = torch.tensor([5, 1, 3, 2, 6])  # nonconsecutive, non-sorted global IDs
    keep = torch.tensor([0, 4])
    z = ids < 0
    route = (ids == 1) | (ids == 4) | (ids == 6)
    c = ShuCommands.for_mixed(
        settings(vx_range_m_s=(3.8, 3.8), segment_duration_s=(0.05, 0.05)),
        n,
        "cpu",
        route=dict(vx_range_m_s=(0.5, 0.5)),
    )
    c.reset(ids, route=route)
    c.prepare(~z, z, z, ids * 0, route_open=route)
    c.finish(observed(c), z, z)
    # This observation tick has already advanced both slew axes for survivors.
    c.height_target[keep] = c.height[keep] + 0.01
    c.prepare(~z, z, z, ids * 0 + 1, route_open=route)
    before_h = c.height[keep].clone()
    assert (c.height_rate[keep] > 0).all()
    c.reset(born, route=route[born])
    air, rise = ids == 3, ids == 2
    new_gate = ids == 6  # request a changed gate for survivor 4 too; subset path must ignore it
    args = (~(air | rise), rise, air, ids * 0)
    oracle = deepcopy(c)
    oracle.prepare(*args, route_open=new_gate)
    # No resampling/promotion or extra interval clock on either a subset issue or a repeated read.
    rng = torch.get_rng_state().clone()
    remaining = c.remaining.clone()

    def rows(sel):
        return {k: v[sel].clone() for k, v in vars(c).items() if torch.is_tensor(v) and v.ndim and v.size(0) == n}

    survivors = rows(keep)
    c.prepare_reset_rows(born, *args, route_open=new_gate)
    for name, old in survivors.items():
        assert torch.equal(getattr(c, name)[keep], old), name
    assert torch.equal(c.height[keep], before_h)
    for name in rows(born):
        assert torch.equal(getattr(c, name)[born], getattr(oracle, name)[born]), name
    assert c.value[3, 0] == 2.5 and c.value[2].eq(0).all() and c.value[1].eq(0).all()
    assert c.value[5, 0].item() == pytest.approx(0.02) and c.value[5, 2] == 0
    assert c.value[6, 0] > 0 and c.value[6, 2] == 0 and c._route_open[4]
    first = rows(ids)
    c.prepare_reset_rows(born, *args, route_open=z)
    c.prepare_reset_rows(born[:0], *args)
    for name, old in first.items():
        assert torch.equal(getattr(c, name), old), name
    assert torch.equal(c.remaining, remaining) and torch.equal(torch.get_rng_state(), rng)


def test_up_height_holds_down_height_resamples_within_bounds_even_across_motion_segments():
    torch.manual_seed(454)
    c = ShuCommands.for_mixed(
        settings(height_duration_s=(0.01, 0.01)),
        3,
        "cpu",
        route=dict(vx_range_m_s=(1, 2)),
    )
    ids = torch.arange(3)
    route = torch.tensor([True, True, False])
    bounds = torch.tensor([[0.31, 0.33], [0.21, 0.23], [0.16, 0.36]])
    c.reset(ids, route=route, upstairs=ids == 0, birth_height_bounds=bounds)
    born = c.height.clone()
    assert ((born[:, 0] >= bounds[:, 0]) & (born[:, 0] <= bounds[:, 1])).all()
    no = torch.zeros_like(route)
    for i in range(8):
        c.prepare(~no, no, no, c.steps, route_open=route if i < 3 else no)
        torch.testing.assert_close(c.height[0], born[0], rtol=0, atol=0)
        assert c.height_rate[0] == 0
        assert bounds[1, 0] <= c.height[1, 0] <= bounds[1, 1]
        if i > 0:
            assert c.height_rate[1] != 0
        c.finish(observed(c), no, no)
    assert c.height[2] != born[2]


def test_pyramid_keeps_episode_direction_and_zero_turn_across_resampling():
    torch.manual_seed(745)
    c = ShuCommands.for_mixed(
        settings(segment_duration_s=(0.02, 0.02), height_duration_s=(0.02, 0.02)),
        2,
        "cpu",
        route=dict(vx_range_m_s=(0.5, 2.5)),
    )
    ids = torch.arange(2)
    yes = ids >= 0
    no = ~yes
    reverse = ids == 1
    c.reset(ids, route=yes, reverse_descent=reverse, birth_height_bounds=torch.tensor([[0.21, 0.24]] * 2))
    birth_target, birth_height = c.target.clone(), c.height.clone()
    for step in range(8):
        c.prepare(yes, no, no, c.steps, route_open=yes)
        assert ((c.target[:, 0].abs() >= 0.5) & (c.target[:, 0].abs() <= 2.5)).all()
        assert c.target[0, 0] > 0 > c.target[1, 0] and c.value[0, 0] > 0 > c.value[1, 0]
        assert c.vx_active.all() and not c.wz_active.any()
        assert not c.value[:, 1:].any()
        assert ((c.height >= 0.21) & (c.height <= 0.24)).all()
        if step == 0:
            torch.testing.assert_close(c.value[:, 0], torch.tensor([0.02, -0.02]))
        if step == 2:
            assert not torch.equal(c.target, birth_target) and not torch.equal(c.height, birth_height)
        c.finish(observed(c), no, no)
    c.prepare(yes, no, no, c.steps, route_open=~reverse)
    assert c.vx_active.tolist() == [True, False] and not c.value[1].any()
    # Recycling a reverse row into a forward route must not carry its sign over.
    c.reset(ids[1:], route=yes[1:])
    c.prepare_reset_rows(ids[1:], yes, no, no, c.steps, route_open=yes)
    assert c.value[1, 0] > 0 and not c.value[1, 1:].any()


def test_stairs_share_one_500_tick_boundary_and_free_driving_keeps_both_clocks():
    torch.manual_seed(431)
    c = ShuCommands.for_mixed(
        settings(
            TURN,
            segment_duration_s=(4.0, 4.0),
            height_duration_s=(2.0, 2.0),
            linear_slew_m_s2="step",
            angular_slew_rad_s2="step",
        ),
        4,
        "cpu",
        route=dict(vx_range_m_s=(1.5, 2.5), resampling_time_s=5.0),
    )
    ids = torch.arange(4)
    route = ids < 3
    no = ids < 0
    bounds = torch.tensor([[0.27, 0.31], [0.18, 0.27], [0.24, 0.30], [0.16, 0.36]])
    c.reset(ids, route=route, reverse_descent=ids == 2, birth_height_bounds=bounds)
    ordinary(c)
    birth = observed(c)
    assert c.remaining.tolist() == [500, 500, 500, 400]
    assert c.height_remaining.tolist() == [500, 500, 500, 200]
    assert c.wz_active.tolist() == [False, False, False, True]
    for tick in range(1, 501):
        c.finish(observed(c), no, no)
        ordinary(c)
        if tick == 200:
            assert c.height[3, 0] != birth[3, 2] and c.remaining[3] == 200
        elif tick == 400:
            assert c.remaining[3] == 400 and c.height_remaining[3] == 200
        if tick < 500:
            assert torch.equal(observed(c)[route], birth[route])
    assert c.remaining.tolist() == [500, 500, 500, 300]
    assert c.height_remaining.tolist() == [500, 500, 500, 100]
    assert (c.value[route, 0] != birth[route, 0]).all() and (c.height[route, 0] != birth[route, 2]).all()
    assert ((c.value[route, 0].abs() >= 1.5) & (c.value[route, 0].abs() <= 2.5)).all()
    assert ((c.height[route, 0] >= bounds[route, 0]) & (c.height[route, 0] <= bounds[route, 1])).all()
    assert (c.value[:2, 0] > 0).all() and c.value[2, 0] < 0
    assert not c.value[route, 1:].any()
    torch.testing.assert_close(c.value[route], c.target[route])


def test_step_velocity_command_jumps_to_target_without_changing_body_state():
    cfg = settings(COMBINED, linear_slew_m_s2="step", angular_slew_rad_s2="step")
    c = ShuCommands.for_mixed(cfg, 1, "cpu")
    c.reset(torch.tensor([0]))
    for sign in (1, -1):
        c.target[0] = torch.tensor([2.0, 0.0, 1.0]) * sign
        ordinary(c)
        torch.testing.assert_close(c.value, c.target)


def test_brake_and_reverse_grade_last_100_vx_samples_while_stand_uses_all_500():
    flat = FlatCommandCurriculum(0.55, 512, "cpu")
    c = ShuCommands(settings(segment_duration_s=(5, 5)), 3, "cpu", flat=flat)
    c.reset(torch.arange(3))
    c.kind[:] = torch.tensor([BRAKE_REVERSE, BRAKE_REVERSE, STAND])
    c.target[:, 0] = torch.tensor([0.0, -1.0, 0.0])
    c._issued[:, 0] = c.target[:, 0]
    c._whole_drive[:] = True
    seen = []

    def capture(kind, error, magnitude):
        seen.append(error.clone())
        return torch.ones_like(kind, dtype=torch.bool)

    flags = torch.zeros(3, dtype=torch.bool)
    for t in range(500):
        actual = c._issued.clone()
        actual[:, 0] += 2.0 if t < 400 else 0.125
        actual[:, 1:] += 0.1 if t < 400 else 0.0
        c.finish(actual, flags, flags, capture)
    assert len(seen) == 1
    torch.testing.assert_close(seen[0][:, 0], torch.tensor([0.125, 0.125, 1.625]))
    torch.testing.assert_close(seen[0][:, 1:], torch.full((3, 2), 0.08))


@pytest.mark.parametrize("standalone", [False, True])
def test_shipped_driver_clocks_and_bidirectional_stair_targets(standalone):
    raw = yaml.safe_load((Path(__file__).parents[1] / "config/policies/p1/policy_meta.yaml").read_text(encoding="utf8"))
    params = raw["training"]["commands"]
    terrain = raw["stages"]["stairs"]["terrain"]
    n = 128
    torch.manual_seed(245)
    ids = torch.arange(n)
    no = ids < 0
    if standalone:
        flat = FlatCommandCurriculum(0.25, 512, "cpu")
        c = ShuCommands(params, n, "cpu", flat=flat)
        c.reset(ids)
    else:
        c = ShuCommands.for_mixed(params, n, "cpu", route=terrain["route"])
        bounds = torch.tensor([terrain["stair_levels"]["up" if i % 2 else "down"][6]["height_range_m"] for i in ids])
        c.reset(ids, route=ids < 64, birth_height_bounds=bounds)
    ordinary(c)
    first = observed(c)
    height_ticks = c.height_remaining.clone()
    assert (c.remaining == 500).all()
    free = ~c.route
    assert height_ticks[free].min() >= 200 and height_ticks[free].max() <= 600
    assert (height_ticks[free] < 500).any() and (height_ticks[free] > 500).any()
    for tick in range(1, 501):
        c.finish(observed(c), no, no, lambda k, e, m: torch.ones_like(k, dtype=torch.bool))
        ordinary(c)
        if tick < 500:
            assert torch.equal(observed(c)[:, :2], first[:, :2])
            assert torch.equal(observed(c)[c.route], first[c.route])
        due = free & (height_ticks == tick)
        if due.any():
            assert (c.height[due, 0] != first[due, 2]).all()
    assert (c.remaining == 500).all()
    assert (observed(c)[free, :2] != first[free, :2]).any()
    if not standalone:
        mask = c.route
        assert (c.height_remaining[mask] == 500).all()
        assert c.wz_active[mask].all() and c.vx_active[mask].all()
        assert not c.value[mask, 1].any()
        torch.testing.assert_close(c.value[mask], c.target[mask])
        assert (observed(c)[mask] != first[mask]).all()
        for j, limit in [(0, 2.0), (1, 4.0)]:
            assert observed(c)[mask, j].abs().max() <= limit
            assert (first[mask, j] * observed(c)[mask, j] < 0).any()
        assert (c.height[mask, 0] >= bounds[mask, 0]).all()
        assert (c.height[mask, 0] <= bounds[mask, 1]).all()
