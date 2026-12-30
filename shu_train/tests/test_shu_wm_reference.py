from importlib import import_module

import pytest

torch = pytest.importorskip("torch")
mujoco = pytest.importorskip("mujoco")
ref = import_module("shu_train.world_model.reference")
networks = import_module(f"{ref.PACKAGE}.networks")
assets = import_module(f"{ref.PACKAGE}.assets")
robot = import_module(f"{ref.PACKAGE}.robot")
mdp = import_module(f"{ref.PACKAGE}.mdp")
fk = import_module(f"{ref.PACKAGE}.diff_fk")
cfg = ref.reference_robot("wheelbipe_v14_2")
task = ref.reference_task("all_in_one_blind")


def test_sequences_and_original_samplers(monkeypatch):
    modes = ref.training_modes()
    assert modes[1] is ref.continuous_mode and ref.command._aio_mode_spin_trans not in modes
    for index in (0, 2, 3, 4, 5):
        assert modes[index] is ref.command._AIO_MODE_FNS[index]
    monkeypatch.setattr(ref.command, "_AIO_MODE_FNS", modes)
    c, j = cfg.commands, cfg.jump
    lib = ref.command.CommandLib.random_all_in_one(
        "cpu", c.vx_range, c.wz_range, c.height_range, j.h_crouch, j.h_land, j.peak_range, num_clips=12, seed=2
    )
    assert lib.cmd[:, 1].count_nonzero() == 0
    for clip in lib.cmd.reshape(12, 800, 5)[1::6]:
        turn, brake, spin, takeoff = clip.view(4, 200, 5)
        assert turn[:, 0].abs().min() >= 2 and turn[:, 0].diff().count_nonzero() == 0
        assert turn[0, 2] == turn[-1, 2] == 0
        assert turn[:, 2].max() == -turn[:, 2].min() >= 2
        assert brake[0, 0] == -brake[-1, 0] != 0 and (brake[:, 0] == 0).sum() == 35
        assert spin[0, 0] != 0 and spin[170, 0] > 0
        for segment in (spin, takeoff):
            spinning = segment[:, 2].abs() > 5
            assert spinning.any() and segment[spinning, :2].count_nonzero() == 0
        assert takeoff[0, 2] != 0 and takeoff[55, 2] == 0
        assert takeoff[95, 0] > 0 and takeoff[95, 4] == 0
        assert (takeoff[:, 4] == 1).sum() == 16 and takeoff[-1, 2] != 0
        assert 0.46 <= takeoff[:, 3].max() <= 0.71


def test_h7_flash_estimate():
    standard = networks.POLICY_ARCHS["standard"]
    assert tuple(ref.SETTINGS["h7"]["enc_hidden"]) == standard["enc_hidden"]
    assert ref.SETTINGS["h7"]["z_dim"] == standard["z_dim"]
    assert ref.SETTINGS["h7"]["dec_hidden"] == [256, 128, 64]
    policy = networks.Policy(22, 25, 6, hist=8, **ref.SETTINGS["h7"])
    params = sum(p.numel() for p in policy.parameters())
    assert params == 138726
    # FP32 weights + per-channel normalization + leg defaults + int16 mirror.
    size = 4 * (params + 2 * (22 + 25) + 4) + 2 * (22 + 25 + 6)
    assert 1024**2 - (287668 - 158888) - size >= 128 * 1024
    assert policy(torch.zeros(2, 176), torch.zeros(2, 25)).shape == (2, 6)


def test_peak_and_wheel_clearance_gradients(tmp_path):
    assert cfg.jump.peak_range == (0.46, 0.71)
    assert task.reward.air_clear_cap == 0.40 and task.reward.w_leg_center_x == 0
    assert ref.config.load_robot_config(cfg.id).jump.peak_range == (0.46, 0.62)
    assert ref.config.load_task_config(task.name).reward.air_clear_cap == 0.36
    model = mujoco.MjModel.from_xml_path(assets.compile_robot_xml(cfg, cache_dir=str(tmp_path)))
    topo = robot.RobotTopology.from_mj_model(model, cfg)
    table = robot.calibrate_reset_table(model, cfg, topo, cache_dir=str(tmp_path))
    jump = cfg.resolved_jump(table.z_stand, topo.chassis_bottom_offset)
    c = cfg.commands
    takeoff = ref.sequences(c.vx_range[1], c.wz_range[1], c.height_range, jump, None)[-1]
    assert takeoff[:, 3].max().item() == pytest.approx(0.71)
    lib = ref.command.CommandLib(takeoff, [len(takeoff)])
    task_mdp = mdp.UniversalMDP(
        cfg, task, topo, fk.DiffFK.from_mj_model(model, topo), lib, table.q_default_leg, table.z_stand
    )
    pos = torch.tensor([[0, 0, table.z_stand + dz] for dz in (0.38, 0.43)], requires_grad=True)
    q = torch.tensor(table.q_stand, dtype=torch.float32).repeat(2, 1)
    body = (pos, torch.eye(3).repeat(2, 1, 1), torch.zeros(2, 3), torch.zeros(2, 3), q, torch.zeros_like(q))
    action = torch.zeros(2, 6)
    f = takeoff[:, 3].argmax().repeat(2)
    reward, parts = task_mdp.reward(body, f, action, action, terms=True, include_term=False)
    assert torch.allclose(pos[:, 2] - parts["e_height"], torch.full((2,), 0.71))
    clearance = parts["wheel_clear"]
    assert clearance[0] < 0.40 and clearance[1].item() == pytest.approx(0.40)
    gradient = torch.autograd.grad(clearance.sum(), pos, retain_graph=True)[0][:, 2]
    assert gradient.tolist() == [1, 0]
    assert torch.isfinite(torch.autograd.grad(reward.sum(), pos)[0]).all()
