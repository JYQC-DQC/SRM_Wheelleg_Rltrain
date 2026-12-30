from importlib import import_module

import numpy as np
import pytest

torch = pytest.importorskip("torch")
mj = pytest.importorskip("mujoco")
asset = import_module("shu_train.world_model.j001_asset")
j001 = import_module("shu_train.world_model.j001")
stationary = import_module("shu_train.world_model.stationary")
assets = import_module(f"{asset.ref.PACKAGE}.assets")


def test_fixed_gimbal_uses_closed_chain_height_table(tmp_path):
    cfg = asset.load_robot("shu_j001_1129")
    model = mj.MjModel.from_xml_path(assets.compile_robot_xml(cfg, cache_dir=str(tmp_path)))
    topo = asset.robot.RobotTopology.from_mj_model(model, cfg)
    assert model.geom("gimbal_envelope").id >= 0
    assert model.body_mass.sum() == pytest.approx(18.991048828)
    table = asset.make_reset_table(model, cfg, topo)
    assert len(table.heights) == 17
    assert table.heights[[0, 8, -1]].tolist() == pytest.approx([0.1302, 0.2225, 0.3148])
    extension = np.diff(table.q_table[:, topo.act_leg_idx], axis=0)
    assert (np.sign(extension) == [-1, 1, -1, 1]).all()
    with pytest.raises(ValueError, match="Wrong asset"):
        asset.make_reset_table(model, asset.load_robot("shu_j001"), topo)


def test_stop_penalty_gradient_and_command_gate():
    v = torch.tensor([[0.04, -0.08, 1.3]] * 5, requires_grad=True)
    cmd = torch.zeros(5, 5)
    cmd[1:, (0, 1, 2, 4)] = torch.eye(4) * torch.tensor([1, 1, 6, 0.5])
    cost = stationary.stop_cost(v, cmd)
    assert cost[0] > 0 and (cost[1:] < 1e-8).all()
    cost.sum().backward()
    assert torch.isfinite(v.grad).all()
    assert v.grad[0, 0] > 0 and v.grad[0, 1] < 0 and v.grad[0, 2] == 0
    assert stationary.stop_cost(torch.zeros_like(v), cmd).count_nonzero() == 0


def test_online_goals_hide_future_steering_and_button():
    c = torch.zeros(220, 5)
    c[:, 3] = 0.22
    c[10:, 0] = 1.8
    c[16:, 2] = 2
    c[15:35, 4] = 0.5
    c[35:67, 4] = 1.0
    c[100:110, 4] = 0.5
    lib = j001.OnlineCommands(c, [110, 110])
    out = lib.goal(torch.tensor([8, 9, 14, 32, 109, 110]), 10).view(6, 10, 5)
    assert out[0, :, 0].count_nonzero() == 0
    assert out[1, :, 4].count_nonzero() == 0
    assert (out[2, :, 4] == 0.5).all() and out[2, :, 2].count_nonzero() == 0
    assert out[3, :, 4].tolist() == [0.5, 0.5] + [1.0] * 8
    # A clip's last frame clamps to itself. A new clip may not inherit that jump.
    assert (out[4, :, 4] == 0.5).all()
    assert out[5, :, 4].count_nonzero() == 0


def test_only_flat_clips_can_be_replaced():
    source = asset.ref.command.CommandLib(torch.ones(12 * 1600, 5), [1600] * 12)
    result = stationary.stop_library(
        lambda **kw: source, 2, seed=1, height=(0.13, 0.31), lin_vel_x=(-3, 3), ang_vel_z=(-12, 12)
    )
    clips = result.cmd.view(12, 2, 800, 5)
    assert (clips[[0, 1, 2, 3, 5, 6, 7, 8, 9, 11]] == 1).all()
    assert clips[[4, 10], :, 200:, :3].count_nonzero() == 0
    assert clips[[4, 10], :, :, [4]].count_nonzero() == 0
    assert clips[4, 1, 0, 0] != 0 and clips[10, 0, 0, 2] != 0
