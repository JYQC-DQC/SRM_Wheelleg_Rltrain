from importlib import import_module

import torch

root = "RapidWM_WheelLeg_RL-main.continuous."
fb = import_module(root + "feedback")
right = import_module(root + "righting_search")
tracking = import_module(root + "tracking_search")
leap = import_module(root + "leap_search")
probe = import_module(root + "tracking_probe")


def test_pose_feedback_is_quiet_at_rest_and_fades_for_jumps():
    h = torch.zeros(4, 8, 22)
    h[:, :, 15] = -1
    h[1:, :, :4] = 1.0
    g = torch.zeros(4, 25)
    g[:, 3::5] = 0.23
    g[2:, 4::5] = 0.5
    b = torch.zeros(4, 6)
    corrected = fb.righting_action(h, g, b, torch.ones(39))
    assert torch.equal(corrected[[0, 2, 3]], b[[0, 2, 3]])
    assert corrected[1].abs().sum() > 0
    assert torch.equal(fb.tracking_action(h, g, b, torch.ones(40)), b)


def test_landing_ramp_keeps_driving_head_out_of_flight():
    g = torch.zeros(4, 25)
    g[:, 3::5] = 0.22
    g[0, 4::5] = 0.5
    g[1, 4::5] = 1
    g[2, -2] = 0.225
    assert fb.landing_weight(g).tolist() == [1.0, 1.0, 1.0, 0.0]
    h = torch.zeros(4, 8, 22)
    u = fb.leap_action(h, g, torch.zeros(4, 6), torch.ones(54))
    assert not u[2:].any() and u[:2].abs().sum() > 0
    assert torch.equal(u[:, 0], u[:, 2]) and torch.equal(u[:, 1], u[:, 3]) and torch.equal(u[:, 4], u[:, 5])


def test_recovery_cases_keep_passive_and_moving_contacts():
    keys = torch.tensor([1] * 16 + [2] * 3 + [3] * 50 + [4] * 2)
    idx = right.mixture(keys, 24, torch.Generator().manual_seed(2))
    assert keys[idx].bincount().tolist() == [0, 8, 6, 8, 2]
    rows = tracking.scenarios(17)
    assert len(rows) == 18 and sum(r["kind"] == "flat" for r in rows) == 10
    assert {r["kind"] for r in rows} == {"flat", "up", "down"}


def test_sway_is_distinguished_from_drift():
    s = torch.zeros(1500, 2, 13)
    s[:, :, 2] = 0.225
    s[:, 0, 0] = 0.014 * torch.sin(torch.arange(1500) * 0.02)
    s[:, 1, 0] = torch.linspace(0, 0.10, 1500)
    s[:, 1, 10] = torch.sin(torch.arange(1500) * 1.2) * 0.3
    rows = probe.summarize(torch.zeros(1500, 2, 22), s, torch.zeros(1500, 2, dtype=torch.bool), [0.225, 0.225])
    assert rows[0]["path_mm"] > rows[1]["path_mm"]
    assert rows[0]["span_mm"] < 30 and rows[0]["peak_mm"] < 15
    assert rows[1]["angular_rms_deg_s"] > 10 and rows[1]["angular_change_deg_s"] > 5
