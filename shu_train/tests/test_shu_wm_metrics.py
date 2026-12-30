import json
from importlib import import_module

import numpy as np
import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("mujoco")
metrics = import_module("shu_train.world_model.metrics")


def test_button_to_takeoff_and_support_are_measured_separately():
    samples = np.zeros((1000, 6))
    samples[:, 0] = 0.22
    samples[:, 3:] = 1
    # A short bounce at 0.04 s, then sustained takeoff at 0.28 s and touchdown at 0.78 s.
    for start, end in ((20, 24), (140, 390)):
        samples[start:end, 1:5] = [0.8, 0.02, 0, 0]
    samples[200, 0] = 0.57
    samples[500, 0] = 0.61  # secondary rebound must not inflate the first flight
    result = metrics._jump(samples, 0.71, False)
    assert result["jump_latency_s"] == pytest.approx(0.28)
    assert result["jump_mae_m"] == pytest.approx(0.14)
    assert result["rise_m"] == pytest.approx(0.35)
    assert result["settled_after_press_s"] == pytest.approx(0.93)
    assert not result["landing_failed"]
    samples[390:, 4] = 0
    assert metrics._jump(samples, 0.71, False)["landing_failed"]
    samples[:, 2] = 0
    missed = metrics._jump(samples, 0.71, False)
    assert missed["jump_missed"] and missed["landing_failed"] and missed["peak_m"] == 0
    json.dumps([result, missed], allow_nan=False)


def test_brake_measures_from_command_edge_and_requires_sustained_stop():
    state = np.zeros((301, 13))
    assert metrics._brake(state, False)["brake_missed"]
    state[:50, 7] = -2.0
    state[10:15, 7] = 0.0
    state[:, 0] = 3.0 + np.cumsum(state[:, 7]) / 100
    result = metrics._brake(state, False)
    assert result["brake_time_s"] == pytest.approx(0.5)
    assert result["brake_distance_m"] == pytest.approx(0.88)
    assert metrics._brake(state, True)["brake_missed"]


def test_aggregate_uses_signed_heading_velocity_and_keeps_misses():
    cfg = metrics.j001.asset.load_robot("shu_j001_1129")
    cases = metrics._suite(cfg, 0.2225, cfg.resolved_jump(0.2225, 0.0))
    trace = torch.zeros(metrics.STEPS, len(cases), 13)
    trace[:, :, 3] = trace[:, :, 6] = 0.5**0.5  # +90 degrees: heading x points along world y
    jumps = {}
    for i, clip in enumerate(cases.values()):
        trace[:, i, 8] = clip[:, 0]
        trace[:, i, 12] = clip[:, 2]
        trace[:, i, 2] = clip[:, 3]
        if clip[:, 4].any():
            jumps[i] = (120, np.zeros((1000, 6)))
    failed = torch.zeros(metrics.STEPS, len(cases), dtype=torch.bool)
    report = metrics._report(cases, trace, failed, jumps)
    summary = report["summary"]
    assert summary["jump_count"] == summary["jump_misses"] == summary["landing_failures"] == 5
    assert summary["forward_mae_m_s"] == summary["reverse_mae_m_s"] == 0
    assert summary["turn_mae_rad_s"] == summary["spin_mae_rad_s"] == pytest.approx(0, abs=1e-5)
    assert summary["brake_misses"] == 0
    assert "brake_time_s" not in report["scenarios"]["brake_reverse"]
    json.dumps(report, allow_nan=False)
