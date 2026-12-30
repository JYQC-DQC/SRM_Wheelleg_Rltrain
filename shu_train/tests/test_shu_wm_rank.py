from importlib import import_module

import pytest

rank = import_module("shu_train.world_model.rank")


def test_joint_selection_does_not_accept_missed_actions_or_missing_beam():
    m = dict(
        cases=22,
        jump_count=5,
        falls=0,
        jump_misses=0,
        landing_failures=0,
        brake_misses=0,
        forward_mae_m_s=0,
        reverse_mae_m_s=0,
        turn_mae_rad_s=0,
        spin_mae_rad_s=0,
        height_mae_m=0,
        tilt_p95_deg=0,
        brake_distance_m=0,
        brake_time_s=0,
        idle_peak_m=0,
        idle_nominal_m=0,
        jump_latency_s=0,
        jump_mae_m=0,
        jump_high_m=0.71,
    )
    stairs = dict(cases=30, up_passed=10, down_passed=10, reverse_passed=10)
    rise = dict(cases=12, passed=12, BB=3, FF=3, BF=3, FB=3)
    online = dict(num_scenarios=28, num_fell=0)
    sweep = dict(beam_top_m=0.3, vx_cmd_m_s=2.5, passed_press_s=[1.10, 1.15])
    assert rank.score(m, stairs, rise, online, sweep)["total"] == pytest.approx(100)
    for key in ("falls", "jump_misses", "landing_failures", "brake_misses"):
        assert not rank.score({**m, key: 1}, stairs, rise, online, sweep)["eligible"]
    assert not rank.score(m, stairs, rise, online, {**sweep, "passed_press_s": []})["eligible"]
    assert not rank.score(m, stairs, rise, {**online, "num_fell": 4}, sweep)["eligible"]
    assert rank.score(m, {**stairs, "up_passed": 0}, rise, online, sweep)["total"] == pytest.approx(92)
    with pytest.raises(ValueError):
        rank.score(m, stairs, rise, online, {**sweep, "vx_cmd_m_s": 1.8})
