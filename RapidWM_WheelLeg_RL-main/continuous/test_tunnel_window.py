from importlib import import_module

import pytest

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
