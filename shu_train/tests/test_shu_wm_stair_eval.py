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
