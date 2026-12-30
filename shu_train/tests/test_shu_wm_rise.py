from importlib import import_module
from types import SimpleNamespace

import pytest

mj = pytest.importorskip("mujoco")
torch = pytest.importorskip("torch")
j001 = import_module("shu_train.world_model.j001")
rise = import_module("shu_train.world_model.rise")
ev = import_module(f"{j001.ref.PACKAGE}.eval")


def test_prone_release_and_masked_reset(monkeypatch):
    monkeypatch.setattr(j001.cpu, "prepare_mj_model", j001.prepare)
    cfg = j001.asset.load_robot("shu_j001_1129")
    xml = ev.compile_robot_xml(cfg)
    model = mj.MjModel.from_xml_path(xml)
    topo = ev.RobotTopology.from_mj_model(model, cfg)
    table = j001.asset.make_reset_table(model, cfg, topo)
    cmd = torch.zeros(5, 600, 5)
    cmd[..., 3] = table.z_stand
    lib = j001.OnlineCommands(cmd.flatten(0, 1), [600] * 5)
    task = j001.ref.reference_task("all_in_one_blind")
    fk = ev.DiffFK.from_mj_model(model, topo, device="cpu")
    trainer = SimpleNamespace(UniversalMDP=ev.UniversalMDP)
    rise.install(trainer)
    mdp = trainer.UniversalMDP(cfg, task, topo, fk, lib, table.q_default_leg, table.z_stand)
    env = j001.J001CPU(5, cfg, xml, topo, table, lib, mdp, eval_mode=True, randomize=False)
    rise.force(env, torch.tensor([0, 1, 2, 3, -1]))
    state = env.state()
    assert env.rising.tolist() == [True] * 4 + [False]
    assert (state[0][:4, 2] < cfg.commands.height_range[0]).all()
    assert state[0][4, 2].item() == pytest.approx(table.z_stand)
    assert env.drive.filtered.count_nonzero() == env.a_prev.count_nonzero() == 0
    assert env.drive.z[:4].abs().sum() > 0
    assert mdp.termination(state)[:4].any()
    normal = mdp.soft_termination(state)
    state[0][:, 0] = rise._X_M
    assert mdp.soft_termination(state)[:4].max() < normal[:4].max()
    out = env.step_core(torch.zeros(5, 6))
    assert not out["term"].any()
    assert torch.isfinite(out["s1"]).all()
    env.reset_masked(torch.tensor([True, False, False, False, False]))
    assert env.rising.tolist() == [False, True, True, True, False]
    env.ep_step[1] = rise._GRACE_STEPS
    state = env.state()
    state[1][2, 2, 2] = -1
    test_hit = torch.ones(5, dtype=torch.bool)
    _, _, hit = rise.protect(env, state, torch.zeros(5), test_hit, test_hit)
    assert hit.tolist() == [True, True, True, False, True]


def test_release_seed_is_independent_of_suite_size():
    q, qd = rise._poses(4, 11291)
    q2, qd2 = rise._poses(12, 11291)
    assert torch.equal(q, q2[:4]) and torch.equal(qd, qd2[:4])
    assert not torch.equal(q, rise._poses(4, 11290)[0])
