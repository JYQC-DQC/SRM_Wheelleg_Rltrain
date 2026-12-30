import json
from importlib import import_module

import pytest

rank = import_module("shu_train.world_model.rank")


@pytest.fixture
def ideal_reports():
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
    return m, stairs, rise, online, sweep


def test_joint_selection_does_not_accept_missed_actions_or_missing_beam(ideal_reports):
    m, stairs, rise, online, sweep = ideal_reports
    assert rank.score(m, stairs, rise, online, sweep)["total"] == pytest.approx(100)
    for key in ("falls", "jump_misses", "landing_failures", "brake_misses"):
        assert not rank.score({**m, key: 1}, stairs, rise, online, sweep)["eligible"]
    assert not rank.score(m, stairs, rise, online, {**sweep, "passed_press_s": []})["eligible"]
    assert not rank.score(m, stairs, rise, {**online, "num_fell": 4}, sweep)["eligible"]
    assert rank.score(m, {**stairs, "up_passed": 0}, rise, online, sweep)["total"] == pytest.approx(92)
    with pytest.raises(ValueError):
        rank.score(m, stairs, rise, online, {**sweep, "vx_cmd_m_s": 1.8})


def test_rank_requires_uniform_stair_termination(tmp_path, ideal_reports):
    m, stairs, rise, online, sweep = ideal_reports
    for name in ("old", "candidate"):
        reports = dict(
            metrics=dict(summary=m),
            stair_eval=dict(summary=stairs, holdout=False, press_s=None, duration_s=5),
            rise_eval=dict(summary=rise),
            eval=dict(online, command_source="online"),
            tunnel_eval=sweep,
        )
        if name == "candidate":
            reports["stair_eval"]["stair_contact"] = True
        for key, report in reports.items():
            (tmp_path / f"{name}_{key}.json").write_text(json.dumps(dict(report, ckpt=name)), encoding="utf-8")
        if name == "old":
            assert not rank.rank(tmp_path)[0]["stair_contact"]
    with pytest.raises(ValueError, match="Mixed stair termination"):
        rank.rank(tmp_path)
    old = tmp_path / "old_stair_eval.json"
    old.write_text(json.dumps(dict(reports["stair_eval"], ckpt="old")), encoding="utf-8")
    result = rank.rank(tmp_path)
    assert len(result) == 2 and all(row["stair_contact"] and row["total"] == 100 for row in result)
    reports["stair_eval"]["duration_s"] = 10.0
    old.write_text(json.dumps(dict(reports["stair_eval"], ckpt="old")), encoding="utf-8")
    with pytest.raises(ValueError, match="durations"):
        rank.rank(tmp_path)
    new = tmp_path / "candidate_stair_eval.json"
    new.write_text(json.dumps(dict(reports["stair_eval"], ckpt="candidate")), encoding="utf-8")
    assert all(row["stair_duration_s"] == 10 for row in rank.rank(tmp_path))
    new.write_text(json.dumps(dict(reports["stair_eval"], ckpt="candidate", up_speed_m_s=1.0)), encoding="utf-8")
    with pytest.raises(ValueError, match="speeds"):
        rank.rank(tmp_path)
    new.write_text(json.dumps(dict(reports["stair_eval"], ckpt="candidate", approaches=True)), encoding="utf-8")
    with pytest.raises(ValueError, match="evaluation mode"):
        rank.rank(tmp_path)
