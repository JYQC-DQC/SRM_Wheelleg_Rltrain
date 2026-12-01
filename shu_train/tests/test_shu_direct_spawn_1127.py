"""J001 reset coordinate, replay and MuJoCo geometry regressions."""

import json
import os
from pathlib import Path

import numpy as np
import pytest
import torch
import yaml

from shu_train.wheelleg.direct_spawn import (
    DIRECT_JOINT_NAMES,
    LOOKUP_PATH,
    SIDES,
    direct_coordinates,
    direct_length_range,
)


def ids(link):
    return [DIRECT_JOINT_NAMES.index(f"{side}_{link}_joint") for side in SIDES]


@pytest.mark.parametrize(
    "device",
    ["cpu", pytest.param("cuda", marks=pytest.mark.skipif(not torch.cuda.is_available(), reason="CUDA unavailable"))],
)
def test_active_rates_and_full_tree(device):
    low, high = direct_length_range()
    length = torch.linspace(low, high, 48, device=device).reshape(2, 12, 2)
    angle = torch.sin(length * 20)
    rates = torch.cos(length * 20)
    wheel_q, wheel_qd = angle * 6, rates * -12
    q, qd = direct_coordinates(length, angle, rates, angle, wheel_q=wheel_q, wheel_qd=wheel_qd)
    active = torch.stack((qd[..., ids("hip")], qd[..., ids("crank")]), dim=-1)
    q2, qd2 = direct_coordinates(length, angle, active_qd=active, wheel_q=wheel_q, wheel_qd=wheel_qd)
    assert q.shape == (2, 12, 38) and q.device.type == device
    torch.testing.assert_close(q, q2)
    torch.testing.assert_close(qd, qd2, rtol=2e-5, atol=2e-6)
    assert len(set(DIRECT_JOINT_NAMES)) == 38
    assert torch.count_nonzero(q[..., :20]) == torch.count_nonzero(qd[..., :20]) == 0
    torch.testing.assert_close(q[..., ids("drive_wheel")], wheel_q)
    torch.testing.assert_close(qd[..., ids("drive_wheel")], wheel_qd)
    assert direct_coordinates(length[:0], angle[:0])[0].shape == (0, 12, 38)


def test_defaults_common_swing_and_velocity_derivative():
    length = torch.tensor([[0.18123, 0.35217], [0.32184, 0.21154]], dtype=torch.float64)
    angle = torch.tensor([[1.22, -0.73], [-1.47, 0.86]], dtype=length.dtype)
    base, stationary = direct_coordinates(length, torch.zeros_like(length))
    swing, _ = direct_coordinates(length, angle)
    base[..., ids("hip")] += angle
    base[..., ids("crank")] += angle
    torch.testing.assert_close(swing, base)
    assert not stationary.any()
    radial, angular = angle / 5, -angle * 2
    q, qd = direct_coordinates(length, angle, radial, angular)
    delta = 1e-6
    plus = direct_coordinates(length + delta * radial, angle + delta * angular)[0]
    minus = direct_coordinates(length - delta * radial, angle - delta * angular)[0]
    torch.testing.assert_close(qd, (plus - minus) / (2 * delta), atol=2e-8, rtol=1e-7)
    assert torch.isfinite(q).all()


def test_reject_invalid_inputs():
    length = torch.tensor([[0.23, 0.26]])
    angle = torch.zeros_like(length)
    for outside in [0.16, 0.365, float("nan")]:
        with pytest.raises(ValueError, match="sagittal length"):
            direct_coordinates(torch.full_like(length, outside), angle)
    with pytest.raises(ValueError, match="mutually exclusive"):
        direct_coordinates(length, angle, angle_rate=angle, active_qd=angle[..., None].expand(-1, -1, 2))
    with pytest.raises(ValueError, match="active_qd"):
        direct_coordinates(length, angle, active_qd=angle)
    with pytest.raises(ValueError, match="nonfinite"):
        direct_coordinates(length, angle, wheel_qd=torch.full_like(length, float("nan")))


@pytest.fixture(scope="module")
def model_path():
    pytest.importorskip("mujoco")
    from shu_train.tools.direct_spawn_lookup import MODEL_PATH

    path = Path(os.environ.get("SHU_DIRECT_SPAWN_XML", MODEL_PATH))
    if not path.is_file():
        pytest.skip("set SHU_DIRECT_SPAWN_XML to the source simple.xml for the MuJoCo tests")
    return path


def test_regenerated_lookup(model_path):
    from shu_train.tools.direct_spawn_lookup import generate_lookup

    table = generate_lookup(model_path)
    stored = yaml.safe_load(LOOKUP_PATH.read_text(encoding="utf-8"))
    for field in ("q", "dq_dlength"):
        np.testing.assert_allclose(table.pop(field), stored.pop(field), atol=5e-11, rtol=0)
    assert table == stored


@pytest.mark.parametrize("dtype", [torch.float32, torch.float64])
def test_off_axis_mujoco_pins_and_wheel_velocity(model_path, dtype):
    import mujoco as mj

    model = mj.MjModel.from_xml_path(str(model_path))
    model.opt.jacobian = mj.mjtJacobian.mjJAC_DENSE
    data = mj.MjData(model)
    joints = [model.joint(name).id for name in DIRECT_JOINT_NAMES]
    low, high = direct_length_range()
    rng = np.random.default_rng(1127)
    # Include both limits, every segment interior, and independent left/right swing.
    knots = np.linspace(low, high, 65)
    left = np.r_[low, rng.uniform(knots[:-1], knots[1:]), high]
    length = torch.tensor(np.stack((left, rng.permutation(left)), axis=-1), dtype=dtype)
    angle, ld, ad = [torch.tensor(rng.uniform(-bound, bound, length.shape), dtype=dtype) for bound in (2.8, 0.5, 3.0)]
    q, qd = direct_coordinates(length, angle, ld, ad, wheel_q=angle, wheel_qd=ad)
    data.qpos[:3] = [0.4, -0.2, 1.3]
    data.qpos[3:7] = np.array([0.7, -0.35, 0.52, 0.4]) / np.linalg.norm([0.7, -0.35, 0.52, 0.4])
    limited = np.flatnonzero(model.jnt_limited)
    lower, upper = model.jnt_range[limited].T
    jac = np.empty((3, model.nv))
    for row in range(len(length)):
        data.qpos[model.jnt_qposadr[joints]] = q[row].numpy()
        data.qvel[model.jnt_dofadr[joints]] = qd[row].numpy()
        mj.mj_forward(model, data)
        limited_q = data.qpos[model.jnt_qposadr[limited]]
        assert np.all((limited_q >= lower) & (limited_q <= upper))
        eq = data.efc_type == mj.mjtConstraint.mjCNSTR_EQUALITY
        assert eq.sum() == 18
        np.testing.assert_allclose(data.efc_pos[eq], 0, atol=1e-7)
        np.testing.assert_allclose(data.efc_J.reshape(-1, model.nv)[eq] @ data.qvel, 0, atol=4e-6)
        body_rotation = data.body("base_link").xmat.reshape(3, 3)
        for col, side in enumerate(SIDES):
            hip, wheel = (model.body(f"{side}_{link}").id for link in ("hip", "drive_wheel"))
            relative = body_rotation.T @ (data.xpos[wheel] - data.xpos[hip])
            mj.mj_jacBody(model, data, jac, None, wheel)
            relative_vel = body_rotation.T @ (jac @ data.qvel)
            radius, a, dl, da = (float(t[row, col]) for t in (length, angle, ld, ad))
            s, c = np.sin(a), np.cos(a)
            np.testing.assert_allclose(
                relative, [-radius * s, 0.048 if col == 0 else -0.048, -radius * c], atol=1e-7, rtol=0
            )
            np.testing.assert_allclose(
                relative_vel, [-s * dl - radius * c * da, 0, -c * dl + radius * s * da], atol=4e-6, rtol=0
            )


def test_j001_replay_pose_round_trip(model_path):
    import mujoco as mj

    experiment = model_path.parents[1]
    report = experiment / "isaac/validation_J001.json"
    if not report.is_file():
        pytest.skip("J001 replay fixtures are external to SHU-Train")
    assert tuple(json.loads(report.read_text(encoding="utf-8"))["dof_names"]) == DIRECT_JOINT_NAMES
    model = mj.MjModel.from_xml_path(str(model_path))
    data = mj.MjData(model)
    expected_q = np.zeros(38)
    expected_qd = np.zeros(38)
    for name in ("left_independent", "right_trial14"):
        path = experiment / "mj/J001" / f"{name}_initial_pose.json"
        replay = json.loads(path.read_text(encoding="utf-8"))
        for joint, q, qd in zip(replay["joint_names"], replay["qpos_cad"], replay["qvel_cad"], strict=True):
            data.qpos[model.joint(joint).qposadr] = q
            idx = DIRECT_JOINT_NAMES.index(joint)
            expected_q[idx], expected_qd[idx] = q, qd
    mj.mj_forward(model, data)
    vectors = np.stack([data.body(f"{s}_drive_wheel").xpos - data.body(f"{s}_hip").xpos for s in SIDES])
    length = torch.from_numpy(np.hypot(vectors[:, 0], vectors[:, 2]))
    angle = torch.from_numpy(np.arctan2(-vectors[:, 0], -vectors[:, 2]))
    active = torch.from_numpy(np.stack([expected_qd[ids(link)] for link in ("hip", "crank")], axis=-1))
    q, qd = direct_coordinates(length, angle, active_qd=active)
    np.testing.assert_allclose(q.numpy(), expected_q, atol=5e-8)
    np.testing.assert_allclose(qd.numpy(), expected_qd, atol=1e-10)
