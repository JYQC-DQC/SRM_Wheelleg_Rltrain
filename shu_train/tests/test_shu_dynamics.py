from pathlib import Path

import pytest
import torch

from shu_train.wheelleg.direct_asset import USD_NAME
from shu_train.wheelleg.dynamics import IdentifiedDynamics
from shu_train.wheelleg.training import load_training, mutable

ROOT = Path(__file__).resolve().parents[1] / "config"


def chassis(n):
    cfg = load_training("p1-flat", ROOT / "robot.yaml", ROOT / "policies/p1/policy_meta.yaml")
    shared = mutable(cfg.shared)
    shared["wheel_rim_sign"] = [1, -1]
    shared["identified_1127"]["hip_asset_to_firmware_sign"] = [-1, -1, 1, 1]
    shared["spring"].update(reference_q_m=[0.04, -0.01], direction=[-1, 1], force_limit_n=[1000, 1000])
    return IdentifiedDynamics(shared, cfg.robot, n, "cpu")


def test_partial_reset_preserves_other_chassis_and_initializes_direction_at_spawn():
    m = chassis(2)
    q = torch.ones(2, 6)
    ids = torch.arange(2)
    m.configure_chassis(randomize=False)
    m.reset(ids, q, randomize=False)
    q[:, 0] -= 0.006
    q[:, 3] -= 0.006
    motor_cmd = torch.full_like(q, 2)
    on = torch.zeros(2, dtype=torch.bool)
    effort = m.effort(motor_cmd, q, q * 0, on)
    torch.testing.assert_close(m.z, torch.tensor([[1.0, -1.0]]).expand(2, -1))
    u = m.bias_nm + m.amplitude_nm * m.z
    tau = torch.tensor([0.013, 0.015, 0.013, 0.015])
    mean = 2 * (1 + tau / 0.002 * torch.expm1(-0.002 / tau))
    torch.testing.assert_close(effort[:, m.legs] - mean, torch.stack((u[:, 0], -u[:, 0], -u[:, 1], u[:, 1]), 1))
    torch.testing.assert_close(
        m.motor_nm[:, m.legs], 2 * (1 - torch.exp(-0.002 / torch.tensor([0.013, 0.015, 0.013, 0.015]))).expand(2, -1)
    )
    before = m.motor_nm.clone()
    m.reset(ids[:1], q[:1], randomize=False)
    torch.testing.assert_close(m.motor_nm[1], before[1])
    assert m.motor_nm[0].eq(0).all()
    m.effort(motor_cmd, q, q * 0, on)
    torch.testing.assert_close(m.z, torch.tensor([[0.0, 0.0], [1.0, -1.0]]))
    slider = m.reference + torch.tensor([0.010, -0.010])  # 30 mm extension, opposite USD axes
    torch.testing.assert_close(
        m.spring_force(slider, slider * 0), torch.tensor([430.46 - 26.2075, -(445.34 - 31.72)]).expand(2, -1)
    )


def test_correlated_wheels_directional_solver_bounds_and_episode_dr():
    torch.manual_seed(1127)
    m = chassis(128)
    ids, q = torch.arange(128), torch.zeros(128, 6)
    ts, fc, b = m.configure_chassis(randomize=True)
    m.reset(ids, q, randomize=True)
    pairs = torch.stack((m.bias_nm[:, 1], m.amplitude_nm[:, 1]), -1)
    scenarios = pairs.new_tensor(m.cfg["right_direction_scenarios"])
    matches = torch.isclose(pairs[:, None], scenarios).all(-1)
    assert matches.any(1).all() and matches.any(0).all()
    wheels = m.wheels
    # Recover the original +/- resisting magnitudes from solver half-width and signed centre.
    ts_pos = ts[:, wheels] - m.static_bias * m.rim_sign
    ts_neg = ts[:, wheels] + m.static_bias * m.rim_sign
    fc_pos = fc[:, wheels] - m.moving_bias * m.rim_sign
    fc_neg = fc[:, wheels] + m.moving_bias * m.rim_sign
    assert (ts_pos >= fc_pos - 1e-6).all() and (ts_neg >= fc_neg - 1e-6).all()
    tau = -m.dt / torch.log1p(-m.alpha)
    reconstructed = torch.stack((fc_pos, fc_neg, b[:, wheels], tau[:, wheels]), -1)
    matched = torch.isclose(reconstructed[:, None], m.tables).all(-1).all(-1)
    assert matched.any(1).all() and matched.any(0).all()
    for side, thresholds in enumerate((ts_pos[:, 0], ts_neg[:, 0], ts_pos[:, 1], ts_neg[:, 1])):
        samples = q.new_tensor(m.cfg["wheel_breakaway_events_a"][side]) * m.cfg["wheel_torque_nm_per_a"]
        floor = (fc_pos, fc_neg)[side % 2][:, side // 2]
        assert torch.isclose(thresholds[:, None], torch.maximum(floor[:, None], samples)).any(1).all()
    assert ((m.f20_bias / m.f20).abs() <= 0.05).all()
    assert ((m.stiffness / m.k - 1).abs() <= 0.10).all()
    alpha, bias, stiffness, f20 = (v.clone() for v in (m.alpha, m.static_bias, m.stiffness, m.f20_bias))
    m.reset(ids[::2], q[::2], randomize=True)
    assert torch.equal(m.alpha, alpha) and torch.equal(m.static_bias, bias) and torch.equal(m.stiffness, stiffness)
    assert torch.equal(m.f20_bias[1::2], f20[1::2]) and not torch.equal(m.f20_bias[::2], f20[::2])
    ts, fc, b = m.configure_chassis(randomize=False)
    m.reset(ids, q, randomize=False)
    torch.testing.assert_close(
        ts[:, wheels] - m.static_bias * m.rim_sign, q.new_tensor([0.1647, 0.181]).expand(len(ids), -1)
    )
    torch.testing.assert_close(
        ts[:, wheels] + m.static_bias * m.rim_sign, q.new_tensor([0.1602, 0.1266]).expand(len(ids), -1)
    )
    assert m.f20_bias.eq(0).all()


def test_unloaded_42_rad_s_plateaus_against_kp080_bench():
    m = chassis(2)
    ids, q = torch.arange(2), torch.zeros(2, 6)
    _, fc, b = m.configure_chassis(randomize=False)
    m.reset(ids, q, randomize=False)
    spin = torch.tensor([[1.0], [-1.0]]) * m.rim_sign
    velocity = 32 * spin
    inertia = q.new_tensor(m.cfg["wheel_total_inertia_kg_m2"])
    gain = m.cfg["wheel_torque_nm_per_a"] * m.cfg["wheel_speed_kp_a_per_rad_s"]
    # Excite both physical directions at 500 Hz. Independent free-axis mechanics.
    for _ in range(100):
        cmd, qd = torch.zeros_like(q), torch.zeros_like(q)
        qd[:, m.wheels] = velocity
        cmd[:, m.wheels] = gain * (42 * spin - velocity)
        effort = m.effort(cmd, q, qd, torch.zeros(2, dtype=torch.bool))[:, m.wheels]
        velocity += m.dt * (effort - fc[:, m.wheels] * velocity.sign() - b[:, m.wheels] * velocity) / inertia
    # Measured +/- final speed magnitudes, 新旧速度环实测阶跃.csv; tolerance in rad/s.
    assert velocity.abs().tolist()[0] == pytest.approx([40.6291, 39.9408], abs=0.2)
    assert velocity.abs().tolist()[1] == pytest.approx([40.4241, 39.7751], abs=0.2)


def test_direction_memory_crosses_wrapped_encoder_in_both_directions():
    m = chassis(2)
    ids, q = torch.arange(2), torch.zeros(2, 6)
    # Opposite crossings in the left front and right rear coordinates; both increase d in row 0.
    sign = torch.tensor([1.0, -1.0])
    q[:, 0] = q[:, 4] = sign * (-torch.pi + 0.0005)
    m.configure_chassis(randomize=False)
    m.reset(ids, q, randomize=False)
    q[:, 0] = q[:, 4] = sign * (torch.pi - 0.0005)
    zero = torch.zeros_like(q)
    off = torch.ones(2, dtype=torch.bool)
    m.effort(zero, q, zero, off)
    torch.testing.assert_close(m.z, sign[:, None].expand(-1, 2) * 0.2, atol=1e-4, rtol=0)
    held = m.z.clone()
    m.effort(zero, q, zero, off)
    torch.testing.assert_close(m.z, held)
    q[:, 0] = q[:, 4] = sign * (-torch.pi + 0.0005)
    m.effort(zero, q, zero, off)
    torch.testing.assert_close(m.z, torch.zeros_like(m.z), atol=1e-4, rtol=0)


def test_j001_asset_mapping():
    cfg = load_training("p2-spin", ROOT / "robot.yaml", ROOT / "policies/p2/policy_meta.yaml")
    assert cfg.asset["base_body_name"] == "base_link"
    assert cfg.asset["active_joint_names"] == tuple(
        f"{side}_{joint}_joint" for side in ("left", "right") for joint in ("hip", "crank", "drive_wheel")
    )
    assert cfg.shared["wheel_rim_sign"] == (1, 1)
    assert cfg.shared["identified_1127"]["hip_asset_to_firmware_sign"] == (-1,) * 4
    assert cfg.shared["spring"]["direction"] == (-1, -1)
    assert cfg.shared["spring"]["reference_q_m"] == (0.02, 0.02)
    assert cfg.asset["model_id"] == "shu_1127_direct_j001"
    assert Path(cfg.asset["usd_path"]).name == USD_NAME
