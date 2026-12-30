from importlib import import_module

import pytest

torch = pytest.importorskip("torch")
mj = pytest.importorskip("mujoco")
stairs = import_module("shu_train.world_model.stairs")
focus = import_module("shu_train.world_model.focus")
j001 = import_module("shu_train.world_model.j001")


def test_stair_probes_match_physics_on_every_tread_and_lip():
    cfg = j001.asset.load_robot("shu_j001_1129")
    flat = mj.MjModel.from_xml_path(stairs.geo.compile_robot_xml(cfg))
    topo = j001.asset.robot.RobotTopology.from_mj_model(flat, cfg)
    table = j001.asset.make_reset_table(flat, cfg, topo)
    terrain, xml = stairs.arena(cfg, topo, table)
    model = mj.MjModel.from_xml_path(xml)
    sections = stairs.boxes()
    xy = torch.tensor([(s.x_center, s.y_center) for s in sections])
    heights = terrain.ground_height(*xy.T).tolist()
    assert terrain.feat_dim == 9
    for s, h in zip(sections, heights, strict=True):
        obj = model.geom(s.name)
        assert obj.pos[:2].tolist() == pytest.approx([s.x_center, s.y_center])
        assert h == pytest.approx(obj.pos[2] + obj.size[2], abs=1e-6)
        assert h == pytest.approx(s.height)
    lip = stairs.COURSES[-1]
    assert lip.top == pytest.approx(0.90)
    assert terrain.ground_height(
        torch.tensor([-0.05, 0.06, 0.45]), torch.full((3,), float(lip.y))
    ).tolist() == pytest.approx([0.2, 0.15, 0.35])


def test_stair_sequences_no_button_and_restart():
    up, down, reverse = stairs.commands(31).chunk(3)
    assert (up[..., 0] >= 1).all() and (up[..., 0] <= 2).all()
    assert (up[..., 3] >= 0.285).all() and (up[..., 3] <= 0.3148).all()
    assert not stairs.commands(31)[..., [1, 4]].any()
    for clip, sign in ((down, 1), (reverse, -1)):
        assert (clip[:, 0, 0] * sign >= 1.5).all()
        assert not clip[::4, 125:180, 0].any()
        assert (clip[:, 180, 0] == clip[:, 0, 0]).all()


def test_replay_focus_retains_uniform_rows_and_uses_only_entry_state():
    s = torch.zeros(18, 13)
    s[7, 0] = -70
    s[12, 1] = 52
    s[12, 7] = 1
    pick = focus.indices(s, 6, 2)
    assert pick[:4].tolist() == list(range(4))
    assert set(pick[4:].tolist()) == {7, 12}
