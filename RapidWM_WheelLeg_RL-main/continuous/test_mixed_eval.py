import json
import math
from importlib import import_module
from types import SimpleNamespace

import numpy as np
import torch

probe = import_module("RapidWM_WheelLeg_RL-main.continuous.mixed_eval")


def _routes():
    atlas = SimpleNamespace(
        rough_xy=np.array([[30, -66], [42, -66], [54, -66]]),
        rough_z=np.array([0.042, 0.046, 0.05]),
        grid_xy=np.array([[30, -78], [42, -78], [54, -78]]),
    )
    cases = probe._cases(atlas)
    trace = torch.zeros(probe.STEPS, len(cases), 13)
    trace[..., 3] = 1
    commands = torch.zeros_like(trace[..., 0])
    failures = torch.zeros_like(commands, dtype=torch.bool)
    for i, case in enumerate(cases):
        x, y, _ = case["spawn"]
        speed = case["vx_cmd_m_s"]
        commands[: math.ceil(490 / abs(speed)), i] = speed
        trace[:, i, 7] = commands[:, i]
        trace[:, i, 0] = x + commands[:, i].cumsum(0) / probe.HZ
        trace[:, i, 1] = y
    return cases, trace, failures, commands


def test_diagnostic_covers_both_directions_and_all_selected_tiles():
    cases, trace, failed, commanded = _routes()
    assert len(cases) == 24
    for kind in ("rough", "grid"):
        for row in (0, 8, 16):
            subset = [c for c in cases if (c["terrain"], c["row"]) == (kind, row)]
            assert {c["vx_cmd_m_s"] for c in subset} == {-1.8, -1.0, 1.0, 1.8}
            assert all((c["floor_m"] > 0) == (kind == "rough") for c in subset)
    report = probe._report(cases, trace, failed, commanded)
    json.dumps(report, allow_nan=False)
    s = report["summary"]
    assert s["passed"] == 24 and s["grid_passed"] == s["rough_passed"] == 12
    assert s["falls"] == s["tilt_p95_deg"] == s["vx_mae_m_s"] == 0
    assert report["scenarios"][0]["brake_s"] == 4.9


def test_reject_overshoot_drift_wrong_direction_and_late_failures():
    cases, trace, failed, commanded = _routes()
    trace[600, 0, 0] = cases[0]["spawn"][0] + 6.1
    trace[100, 1, 1] += 1.1
    trace[-1, 2, 7] = 0.11
    trace[-1, 3, 0] = cases[3]["spawn"][0] + 4.9
    trace[-1, 4, 3:5] = torch.tensor([math.cos(0.2), math.sin(0.2)])
    failed[-1, 12] = True
    failed[0, 13] = True
    trace[:, 13] = float("nan")
    report = probe._report(cases, trace, failed, commanded)
    json.dumps(report, allow_nan=False)
    s = report["summary"]
    assert s["rough_passed"] == 7 and s["grid_passed"] == 10 and s["grid_falls"] == 2
    rows = report["scenarios"]
    assert rows[0]["left_lane"] and rows[1]["left_lane"]
    assert rows[12]["failure_s"] == probe.STEPS / probe.HZ
    assert rows[13]["vx_mae_m_s"] is None and rows[13]["tilt_p95_deg"] is None
