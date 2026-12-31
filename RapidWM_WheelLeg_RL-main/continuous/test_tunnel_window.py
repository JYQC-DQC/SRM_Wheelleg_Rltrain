from importlib import import_module

import pytest
import torch

search = import_module("RapidWM_WheelLeg_RL-main.continuous.window_search")

beam = import_module("RapidWM_WheelLeg_RL-main.continuous.tunnel_window")


def test_no_time_credit_for_an_isolated_sample_or_holes():
    assert beam.bands([101, 106, 102, 105, 103, 105], 1) == [[101, 103], [105, 106]]
    assert beam.bands([90, 94, 96, 102], 2) == [[94, 96], [90, 90], [102, 102]]
    assert beam.bands([], 1) == []


def test_requires_whole_body_behind_a_solid_beam_with_wheel_only_landing():
    touch = dict(wheels_only=True, rear_x_m=0.351)
    row = dict(first_touch=touch, over_beam=True, settled_s=2.5, beam_hit=False, rail_hit=False, fell=False)
    assert beam.accepted(row)
    for key in ("beam_hit", "rail_hit", "fell"):
        assert not beam.accepted(dict(row, **{key: True}))
    assert not beam.accepted(dict(row, first_touch=dict(touch, rear_x_m=0.35)))
    assert not beam.accepted(dict(row, first_touch=dict(touch, wheels_only=False)))
    assert not beam.accepted(dict(row, settled_s=None))


def test_pairing_over_distances_keeps_cliff_and_reports_a_tested_middle():
    cases = beam.scenes(2.5, "confirm", 38)
    assert len(cases) == 10 and cases == beam.scenes(2.5, "confirm", 38)
    assert cases != beam.scenes(2.5, "confirm", 39)
    rows = [
        dict(
            button=i,
            passed=(i != 100 or j > 0),
            distance_at_press_m=i / 100,
            tilt_deg=12.0,
            takeoff_s=1.3,
            press_s=1.0,
            first_touch={"rear_x_m": 0.42},
        )
        for j in range(10)
        for i in range(90, 114, 2)
    ]
    s = beam.summarize(rows, 2, "cm")
    assert s["all_pass"] == [[102, 112], [90, 98]]
    assert s["width"] == 10 and s["middle"] == 106 and s["nine_in_ten"] == [[90, 112]]
    assert s["launch_ms"] == [300, 300] and s["min_landing_margin_m"] == 0.07
    with pytest.raises(ValueError):
        beam.summarize(rows[1:], 2, "cm")


def test_round_wheel_has_a_reduced_chord_while_crossing_the_top_edge():
    center = torch.tensor([[[1.0, 0.0, 0.336], [1.0, 0.0, 0.37], [0.7, 0.0, 0.30]]])
    radius = torch.tensor([0.06, 0.06, 0.05])
    radii = torch.ones_like(center) * 0.09
    mat = torch.eye(3).repeat(1, 3, 1, 1)
    mask = torch.tensor([True, True, False])
    low, half = search.circular_bounds(center, radii, mat, radius, torch.zeros(3), mask, 0.30)
    assert low.tolist() == [[True, False, True]]
    torch.testing.assert_close(half, torch.tensor([[0.048, 0.0, 0.09]]))


def test_training_approaches_pair_noise_and_keep_reference_starts():
    r = search.approach_variations(23, 16)
    assert r == search.approach_variations(23, 16) and r != search.approach_variations(24, 16)
    assert r[:5] == [(0.0, 0.0, 0.0, 0.0)] * 5
    assert all(x == 0.0 and abs(y) <= 0.04 and abs(yaw) <= 0.024 and 0.08 <= eps <= 0.5 for x, y, yaw, eps in r[5:])
    assert min(x[2] for x in r) < 0 < max(x[2] for x in r)


def test_flight_optimization_cannot_change_driving_standing_or_reversing():
    torch.manual_seed(58)
    h = torch.randn(8, 8, 22)
    base = torch.randn(8, 6)
    goal = torch.zeros(8, 25)
    goal[:, 0::5] = torch.tensor([0.0, -2.5, 2.5, 2.5, 2.0, 1.8, 0.0, -2.0])[:, None]
    goal[:, 3::5] = 0.22
    goal[[0, 1, 3], 4::5] = 0.5
    goal[4, 4::5] = 1.0
    goal[5:, -2] = 0.228
    params = torch.randn(8, 54)
    u = search.feedback.flight_action(h, goal, base, params)
    unchanged = [0, 1, 2, 6, 7]
    assert torch.equal(base[unchanged], u[unchanged])
    assert ((base[3:6] - u[3:6]).abs().amax(1) > 0.01).all()
    assert torch.equal(base, search.feedback.flight_action(h, goal, base, torch.zeros(54)))
    for i in range(8):
        torch.testing.assert_close(
            u[i], search.feedback.flight_action(h[i : i + 1], goal[i : i + 1], base[i : i + 1], params[i])[0]
        )
