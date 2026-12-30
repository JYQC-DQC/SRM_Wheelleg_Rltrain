import json
from importlib import import_module

import pytest
import torch

drive = import_module("RapidWM_WheelLeg_RL-main.continuous.drive")


def test_native_clips_preserve_spin_sign_and_exact_half_second_steps():
    trainer = import_module(f"{drive.ref.PACKAGE}.train")
    original, mdp = drive.ref.command._AIO_MODE_FNS, trainer.UniversalMDP
    try:
        drive.ref.command._AIO_MODE_FNS = drive.ref.training_modes()
        drive.install_now(trainer)
        kwargs = dict(
            device="cpu",
            control_dt=0.01,
            lin_vel_x=(-3, 3),
            ang_vel_z=(-12, 12),
            height=(0.1302, 0.3148),
            h_crouch=0.13,
            h_land=0.15,
            jump_peak_range=(0.46, 0.71),
            num_clips=120,
            seed=157,
        )
        lib = drive.j001.train_clips(drive.ref.command.CommandLib.random_all_in_one, online_goals=True, **kwargs)
    finally:
        drive.ref.command._AIO_MODE_FNS, trainer.UniversalMDP = original, mdp
    clips = lib.cmd.view(120, 1600, 5)
    spins, agile = clips[2::6], clips[4::6]
    assert not spins[..., [0, 1, 4]].any()
    assert agile[..., 2].abs().max() <= 4
    assert not clips[..., 1].any()
    rates = spins[..., 2]
    assert (rates.min(dim=1).values * rates.max(dim=1).values >= 0).all()
    assert rates.max() == 12 and rates.min() == -12
    variable = rates[((rates.abs() >= 7) & (rates.abs() <= 11)).all(1) & (rates[:, 0] != rates[:, 50])]
    assert len(variable) >= 2
    chunks = variable.reshape(-1, 32, 50)
    assert (chunks == chunks[:, :, :1]).all() and (chunks[:, 1:, 0] != chunks[:, :-1, 0]).all()


def test_cost_gradients_drive_towards_target_and_reduce_spin_translation():
    p = torch.tensor([[0.0, 0.0, 0.20]], requires_grad=True)
    v = torch.tensor([[0.1, 0.0, 0.0]], requires_grad=True)
    w = torch.tensor([[0.0, 0.0, 11.6]], requires_grad=True)
    state = p, torch.eye(3)[None], v, w
    spin, moving = drive._costs(state, torch.tensor([[1.0, 0, 12, 0.23, 0]]))
    dv, dw = torch.autograd.grad(spin, (v, w), retain_graph=True)
    assert dv[0, 0] > 0 and dw[0, 2] < 0
    dp, dv = torch.autograd.grad(moving, (p, v))
    assert dv[0, 0] < 0 and dp[0, 2] < 0


def test_response_and_steady_rate_reject_reversals_and_transient_peaks():
    cases = drive._suite(0.2225)
    clips = torch.stack(list(cases.values()), dim=1)
    trace = torch.zeros(drive.STEPS, len(cases), 13)
    trace[..., 3] = 1
    trace[..., 2] = clips[..., 3]
    trace[..., 7] = clips[..., 0]
    trace[..., 12] = clips[..., 2]
    failed = torch.zeros_like(trace[..., 0], dtype=torch.bool)
    report = drive._report(cases, trace, failed)
    json.dumps(report, allow_nan=False)
    stats = report["summary"]
    assert stats["spin_min_rad_s"] == 12 and stats["variable_mae_rad_s"] == 0
    assert stats["accel_time_s"] == pytest.approx(0.01) and stats["height_time_s"] == pytest.approx(0.01)
    assert stats["brake_time_s"] == pytest.approx(0.01)
    assert not stats["falls"] and not stats["drive_mae_m_s"] and not stats["brake_misses"]
    trace[drive.START + drive.HZ :, 0, 12] = 11.0
    trace[drive.START + 10, 0, 0] = 0.60
    trace[drive.START + 10, 0, 1] = 0.80
    failed[-1, list(cases).index("accel_1.5")] = True
    failed[-1, list(cases).index("turn_-1.8")] = True
    stats = drive._report(cases, trace, failed)["summary"]
    assert stats["spin_min_rad_s"] == -11 and stats["spin_drift_m"] == pytest.approx(1 / 6)
    assert stats["turn_falls"] == stats["brake_misses"] == stats["accel_misses"] == 1
