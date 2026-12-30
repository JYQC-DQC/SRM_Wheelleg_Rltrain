from importlib import import_module
from pathlib import Path

import numpy as np
import pytest
import yaml

torch = pytest.importorskip("torch")
mj = pytest.importorskip("mujoco")
drive_module = import_module("shu_train.world_model.j001_actuator")
ROOT = Path(__file__).parents[1]
TRAINING = yaml.safe_load((ROOT / "world_model/wheelleg_rl_parameters.yaml").read_text(encoding="utf-8-sig"))[
    "training"
]
SHU = yaml.safe_load((ROOT / "config/robot.yaml").read_text(encoding="utf-8-sig"))


def test_j001_exact_lag_hysteresis_and_masked_reset():
    shared = SHU["training"]
    sign = torch.tensor(shared["identified_1127"]["hip_asset_to_firmware_sign"])
    q0 = torch.tensor(SHU["q_default_rad"])[SHU["leg_indices"]]
    drive = drive_module.IdentifiedDrive(TRAINING, 2, "cpu", q0, sign, shared)
    q = torch.zeros(2, 6)
    q[:, :4] = q0
    v = torch.zeros_like(q)
    a = torch.full_like(q, 0.2)
    a[:, 4:] = torch.tensor([6.0, -6.0])
    hip, spring, wheel = TRAINING["hip"], TRAINING["spring"], TRAINING["wheel"]
    slide = torch.full((2, 2), spring["reference_extension_m"])
    drive.reset(torch.ones(2, dtype=torch.bool), q[:, :4])
    torque, force = drive.step(a, q, v, slide, torch.zeros_like(slide))
    # Independent first-tick response: integrate 1-exp(-t/tau) only after delay.
    dt = TRAINING["timing"]["physics_dt_s"]
    active = dt - np.array(hip["hip_delay_s"])
    tau = np.array(hip["hip_tau_s"])
    command = TRAINING["policy"]["kp"][0] * TRAINING["policy"]["action_scales"][0] * 0.2
    mean = command * (active + tau * np.expm1(-active / tau)) / dt
    u = np.array(spring["direction_bias_nm"])
    expected = mean + np.stack((-u, u), axis=-1).flatten() * sign.numpy()
    np.testing.assert_allclose(torque[0, :4], expected, atol=1e-5)
    np.testing.assert_allclose(force[0], spring["f20_n"], atol=1e-4)
    fc = np.array(wheel["wheel_coulomb_pos_neg_nm"])
    np.testing.assert_allclose(
        torque[0, 4:], wheel["current_limited_torque_nm"] * np.array([1, -1]) + (fc[:, 1] - fc[:, 0]) / 2, atol=1e-6
    )
    q[:, 0] -= 2 * spring["direction_width_rad"]
    v[:, :4] = torch.tensor(hip["hip_stribeck_speed_rad_s"])
    drive.step(a, q, v, slide, torch.zeros_like(slide))
    np.testing.assert_allclose(
        drive.hip_friction[0], hip["hip_coulomb_nm"] + np.array(hip["hip_stribeck_delta_nm"]) / np.e
    )
    drive.reset(torch.tensor([True, False]), q[:, :4])
    assert drive.z.tolist() == [[0, 0], [1, 0]]
    assert torch.count_nonzero(drive.filtered[0]) == 0 and drive.filtered[1].abs().sum() > 0
    drive.step(a, q, v, slide, torch.zeros_like(slide))
    assert drive.z.tolist() == [[0, 0], [1, 0]]


def test_j001_replaces_xml_solver_parameters():
    m = mj.MjModel.from_xml_path(str(ROOT / "assets/mujoco_j001/1127_chassis/robot_J001.xml"))
    drive_module.configure_losses(m, TRAINING)
    dofs = np.array([m.joint(name).dofadr[0] for name in SHU["asset"]["active_joint_names"]])
    assert m.opt.timestep == TRAINING["timing"]["physics_dt_s"]
    assert not m.actuator_ctrllimited.any() and not m.actuator_forcelimited.any()
    assert (m.dof_frictionloss[dofs] > 0).all()
    np.testing.assert_allclose(m.dof_armature[dofs[SHU["leg_indices"]]], TRAINING["hip"]["hip_armature_kg_m2"])
    np.testing.assert_allclose(
        m.dof_armature[dofs[SHU["wheel_indices"]]]
        + SHU["training"]["identified_1127"]["wheel_body_axial_inertia_kg_m2"],
        TRAINING["wheel"]["wheel_total_inertia_kg_m2"],
    )
