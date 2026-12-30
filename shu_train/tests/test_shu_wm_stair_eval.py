from importlib import import_module

import numpy as np
import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("mujoco")
stairs = import_module("shu_train.world_model.stair_eval")


@pytest.mark.parametrize("mode", ["up", "down", "reverse"])
def test_requires_both_wheels_and_continuous_landing(mode):
    case = next(c for c in stairs._cases(False, False) if c["direction"] == mode and c["lip"])
    trace = np.zeros((600, 8))
    sign = 1 if mode == "up" else -1
    trace[:, :2] = case["exit_x_m"] + sign * 0.1
    trace[:, 2:4] = case["spawn"][1]
    trace[:, 5] = 1
    trace[-75:, 7] = 1
    result = stairs._score(case, trace, False, 0.06)
    assert result["passed"] and result["steps_crossed"] == case["count"]
    assert result["settled_s"] == pytest.approx(1.2)
    assert not stairs._score(case, trace, True, 0.06)["passed"]
    trace[-5, 7] = 0
    assert not stairs._score(case, trace, False, 0.06)["passed"]
    trace[:, 7] = 1
    trace[:, 1] = case["exit_x_m"]
    result = stairs._score(case, trace, False, 0.06)
    assert result["stalled"] and not result["passed"] and result["steps_crossed"] == case["count"] - 1
    trace[:, 1] = trace[:, 0]
    trace[1, 2] += 2
    assert not stairs._score(case, trace, False, 0.06)["passed"]


def test_online_stair_commands_and_button_edge():
    automatic = stairs._cases(False, False)
    lib = stairs._commands(automatic, 5, {}, False)
    assert not lib.cmd[:, 4].any()
    assert all((row["vx_m_s"] < 0) == (row["direction"] == "reverse") for row in automatic)
    button = stairs._cases(True, True)
    assert all(c["direction"] == "up" for c in button)
    jump = dict(h_crouch=0.13, h_land=0.15, air_steps=16)
    lib = stairs._commands(button, 5, jump, True)
    f = lib.clip_start + stairs.PRESS
    assert not lib.goal(f - 1, 5).view(-1, 5, 5)[..., 4].any()
    assert (lib.goal(f, 5).view(-1, 5, 5)[..., 4] == 0.5).all()
    assert lib.cmd[:, 3].max().item() == pytest.approx(0.71)


def test_total_tilt_and_point_contact_audit_are_independent_of_survival():
    case = stairs._cases(False, False)[0]
    trace = np.zeros((500, 8))
    trace[:, :2] = case["exit_x_m"] + 1
    trace[:, 2:4] = case["spawn"][1]
    trace[:, 5] = 1
    trace[0, 5] = np.cos(np.deg2rad(27))
    trace[:, 7] = 1
    row = stairs._score(case, trace, False, 0.06)
    assert row["passed"] and row["peak_pitch_deg"] == 0
    assert row["peak_tilt_deg"] == pytest.approx(27)
    row.update(guide_contact_s=0.10, mount_contact_s=0.02, gimbal_contact_s=0.0, non_exempt_contact_s=0.03)
    crash = dict(row, passed=False, fell=True, guide_contact_s=0.0, gimbal_contact_s=0.02)
    summary = stairs._summary([row, crash])
    assert summary["passed"] == 1 and summary["gimbal_contact_cases"] == 1
    assert summary["passed_gimbal_contact_cases"] == 0 and summary["passed_guide_contact_cases"] == 1
    assert summary["non_exempt_contact_cases"] == 2 and summary["mount_contact_cases"] == 2


def test_incompatible_termination_modes_rejected_before_loading_checkpoint():
    with pytest.raises(ValueError, match="termination rule"):
        stairs.evaluate(None, physical=True, stair_contact=True)


def test_deadlines_recheck_exit_lane_and_first_terminal_tick():
    case = stairs._cases(False, False)[0]
    trace = np.zeros((10 * stairs.TICKS_PER_S, 8))
    trace[:, 2:4] = case["spawn"][1]
    trace[:, 5] = trace[:, 7] = 1
    trace[4000:, :2] = case["exit_x_m"] + 1
    late = stairs._trial_score(case, trace, -1, 0.06)
    assert late["settled_s"] == pytest.approx(8.15)
    assert late["passed"] and not late["passed_8s"] and not late["passed_5s"]
    early_stop = stairs._trial_score(case, trace, 10, 0.06)
    assert early_stop["fell"] and early_stop["steps_crossed"] == 0 and early_stop["settled_s"] is None
    trace[:, :2] = trace[-1, :2]
    stopped = stairs._trial_score(case, trace, 4000, 0.06)
    assert stopped["passed_5s"] and not stopped["passed_8s"] and not stopped["passed"]
    trace[4200, 3] += 2
    departed = stairs._trial_score(case, trace, -1, 0.06)
    assert departed["off_lane"] and departed["passed_8s"] and not departed["passed"]
    trace[4200, 3] -= 2
    trace[2499, 0] = case["exit_x_m"]
    retreat = stairs._trial_score(case, trace, -1, 0.06)
    assert not retreat["passed_5s"] and retreat["passed_8s"] and retreat["passed"]
    s = stairs._summary([late, early_stop, stopped, departed, retreat])
    assert (s["up_passed_5s"], s["up_passed_8s"], s["up_passed"]) == (2, 2, 2)


def test_stair_duration_preserves_prior_suites_and_extends_online_commands():
    assert stairs._duration_steps(False, False, None) == 500
    assert stairs._duration_steps(True, False, None) == 700
    assert stairs._duration_steps(False, True, None) == 800
    steps = stairs._duration_steps(True, False, 10)
    cases = stairs._approaches()
    lib = stairs._commands(cases, 5, {}, False, steps)
    last = lib.goal(lib.clip_start + 999, 5).view(len(cases), 5, 5)
    assert torch.allclose(last[:, :, 0], torch.tensor([c["vx_m_s"] for c in cases])[:, None])
    assert not last[:, :, 4].any()
    for value in (4, 11, 8.5):
        with pytest.raises(ValueError, match="seconds"):
            stairs._duration_steps(False, False, value)


@pytest.mark.parametrize("holdout", [True, False])
def test_slow_ascent_keeps_spawn_and_descent_conditions(holdout):
    original = stairs._cases(holdout, False)
    slow = stairs._cases(holdout, False, 1.0)
    for before, after in zip(original, slow, strict=True):
        assert after == (dict(before, vx_m_s=1.0) if before["direction"] == "up" else before)
    for speed in (float("nan"), 0.9, 2.1):
        with pytest.raises(ValueError, match="speed"):
            stairs._cases(holdout, False, speed)


def test_ascent_sweeps_use_the_same_entry_conditions_at_every_speed():
    for mode, count, speeds in (("speed", 4, [v / 10 for v in range(10, 21)]), ("entry", 27, [1.0, 1.2, 1.8])):
        cases = stairs._ascent_sweep(mode)
        assert len(cases) == count * len(speeds)
        assert all(r["direction"] == "up" and r["height_m"] == 0.30 for r in cases)
        entries = {(r["course"], r["spawn"]) for r in cases}
        assert len(entries) == count
        for vx in speeds:
            assert {(r["course"], r["spawn"]) for r in cases if r["vx_m_s"] == vx} == entries
