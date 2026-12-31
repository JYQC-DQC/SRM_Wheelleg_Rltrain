from importlib import import_module

import torch

root = "RapidWM_WheelLeg_RL-main.continuous."
fb = import_module(root + "feedback")
right = import_module(root + "righting_search")
tracking = import_module(root + "tracking_search")
leap = import_module(root + "leap_search")
probe = import_module(root + "tracking_probe")
transfer = import_module(root + "transfer_search")


def test_transfer_population_uses_the_same_parameters_as_individual_exports():
    torch.manual_seed(19)
    pi = fb.FeedbackPolicy(
        22,
        25,
        6,
        feedback=True,
        terrain_head=True,
        slip=True,
        balanced=True,
        tracking=True,
        unload=True,
        recovery=True,
        leap=True,
        landing=True,
    )
    for k, n in (("obs", 22), ("act", 6), ("goal", 25)):
        pi.register_buffer("m_" + k + "_perm", torch.arange(n))
        pi.register_buffer("m_" + k + "_sign", torch.ones(n))
    h = torch.randn(7, 8, 22) * 0.2
    g = torch.zeros(7, 25)
    g[:, 0::5] = torch.tensor([1.0, -1.0, -1.3, -1.7, 0, 2.5, 1.5])[:, None]
    g[:, 3::5] = 0.24
    g[-1, 4::5] = 1.0
    z = torch.randn(7, transfer.D) * 0.1
    z[0].zero_()
    projected = transfer.project(pi, z)
    together = pi.control(h, g, **projected)
    torch.testing.assert_close(together[0], pi(h, g)[0])
    for i in range(len(h)):
        for key, batch in projected.items():
            getattr(pi, key).copy_(batch[i])
        torch.testing.assert_close(together[i], pi(h[i : i + 1], g[i : i + 1])[0])


def test_joint_routes_keep_flat_braking_and_both_lip_directions_separate():
    rows = transfer.routes(3521, 5)
    assert rows == transfer.routes(3521, 5) and rows != transfer.routes(3521, 6)
    assert len(rows) == transfer.COUNT
    assert [r["kind"] for r in rows] == ["flat"] * 8 + ["down"] * 12 + ["up"] * 3
    assert all(r["vx_m_s"] > 0 for r in rows[8:14] + rows[20:])
    assert all(r["vx_m_s"] < 0 for r in rows[14:20])
    assert sum(bool(r["turn"]) for r in rows) == 2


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
