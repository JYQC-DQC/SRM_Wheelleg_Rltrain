import json
from importlib import import_module

import numpy as np
import pytest
import torch

pkg = "RapidWM_WheelLeg_RL-main.continuous."
continuation = import_module(pkg + "continuation")
feedback = import_module(pkg + "feedback")
descent = import_module(pkg + "descent_range")
pop = import_module(pkg + "population")


def test_crawling_when_pitch_keeps_axle_far_below_chassis_is_detected():
    s = np.zeros((300, 13))
    s[:, 0] = np.arange(len(s)) * 0.015
    s[:, 2] = 0.15
    o = np.zeros((300, 22))
    o[:, 8:10] = 25
    goals = np.zeros((300, 25))
    goals[:, 0] = 1.5
    goals[:, 3] = 0.23
    signals = np.zeros((300, 8))
    signals[:, 1:4] = [34, 0.06, 2]
    signals[:, 6:] = [25, 1.5]
    signals[52, 0] = 1
    r = continuation.score({"kind": "impact"}, s, o, goals, signals)
    assert r["folded"] and r["sustained_support"] and not r["resumed"]
    assert r["crawl_m"] > 4.45 and r["wheelspin_supported_s"] == 3
    assert r["initial_failure_s"] == 0.53


def test_recovery_does_not_erase_original_termination():
    st = np.zeros((500, 13))
    st[:, 2] = 0.23
    st[:100, 2] = 0.08
    o = np.zeros((500, 22))
    cmd = np.zeros((500, 25))
    cmd[:, 0] = 1.0
    cmd[:, 3] = 0.23
    x = np.zeros((500, 8))
    x[:100, 1] = 9
    x[39, 0] = 1
    x[:, 2:4] = [0.06, 2]
    x[160:, 7] = 1
    r = continuation.score(dict(kind="descent"), st, o, cmd, x)
    assert r["initial_failure_s"] == 0.4 and r["folded"] and r["resumed"]
    assert r["lifted_after_s"] == 1.0 and r["driving_after_s"] == 1.6
    assert continuation.summary([r])["descent"]["resumed_from_fold"] == 1
    json.dumps(r, allow_nan=False)
    x[-50:, 1] = 15
    assert not continuation.score(dict(kind="descent"), st, o, cmd, x)["resumed"]


def test_goal_modulation_on_folded_poses_uses_no_terrain_information():
    o = torch.zeros(4, 8, 22)
    o[1:, :, :4] = 1.3
    goal = torch.tensor([1.8, 0.0, 1.0, 0.27, 0.0]).repeat(4, 5)
    goal[2, 4::5] = 1
    goal[3, 4::5] = 0.5
    adjusted = feedback.receptive_goal(o, goal, 0.5, 1.0)
    assert torch.equal(adjusted[[0, 2, 3]], goal[[0, 2, 3]])
    assert adjusted[1, 0] == adjusted[1, 2] == 0 and adjusted[1, 3] == 0.2225
    assert goal[1, 0] == 1.8


def test_feedback_is_one_mirror_symmetric_correction_and_zero_is_identity():
    torch.manual_seed(82)
    h = torch.randn(6, 8, 22) * 0.03
    goal = torch.zeros(6, 25)
    goal[:, 3::5] = 0.24
    base = torch.randn(6, 6)
    no = feedback.steady_action(h, goal, base, torch.zeros(18))
    assert torch.equal(no, base)
    p = torch.randn(18)
    r = feedback.steady_action(h, goal, base, p)
    assert not torch.equal(r, base)
    assert ((r - base)[:, :4].abs() <= 0.03501).all()
    assert ((r - base)[:, 4:].abs() <= 0.08501).all()
    goal[:, 0::5] = 1
    assert torch.equal(feedback.steady_action(h, goal, base, p), base)
    goal[:, 4::5] = 1
    assert torch.equal(feedback.terrain_action(h * 32, goal, base, torch.randn(45)), base)


def test_envelope_sampling_reproducible_and_stratified():
    rows = descent.cases([0.75, 1.25], [0.24, 0.29], 4, 123)
    assert len(rows) == 32 and rows == descent.cases([0.75, 1.25], [0.24, 0.29], 4, 123)
    assert rows != descent.cases([0.75, 1.25], [0.24, 0.29], 4, 124)
    for r in rows:
        r.update(passed=True, peak_tilt_deg=15.0, gimbal=False, progress=1.0, peak_non_exempt_force_n=0)
    rows[0]["gimbal"] = True
    rows[1]["peak_tilt_deg"] = 45.0
    groups = descent.grouped(rows)
    assert len(groups) == 8 and groups[0]["passes"] == 4 and groups[0]["safe_tilt"] == 2


def test_population_keeps_baseline_and_is_seeded():
    center = torch.ones(18)
    width = torch.ones(18) * 0.1
    a = pop.sample_cem(center, width, 20, torch.Generator().manual_seed(6))
    b = pop.sample_cem(center, width, 20, torch.Generator().manual_seed(6))
    assert torch.equal(a, b) and not a[0].any() and torch.equal(a[1], center)
    new, std = pop.update_cem(a, torch.arange(len(a)), center, width, width * 0.10, 4)
    assert torch.isfinite(new).all() and (std >= width * 0.10).all()


def test_stair_deployment_requires_real_onnx_calls_and_restores_loader(monkeypatch):
    from pathlib import Path

    export = import_module(pkg + "tunnel_window")
    ev = import_module(descent.reference.PACKAGE + ".eval")
    ckpt = Path("fixture.pt")

    def fake_loader(path):
        return torch.nn.Identity(), None, None

    monkeypatch.setattr(ev, "load_policy_bundle", fake_loader)
    monkeypatch.setattr(export, "OrtActor", lambda name: lambda a, b: a + b)
    with pytest.raises(RuntimeError, match="Only 0 ONNX"):
        with descent.deployment("test", ckpt):
            pass
    assert ev.load_policy_bundle is fake_loader
    with descent.deployment("test", ckpt):
        model, _, _ = ev.load_policy_bundle(str(ckpt))
        for _ in range(800):
            assert model(1, 2) == 3
    assert ev.load_policy_bundle is fake_loader
