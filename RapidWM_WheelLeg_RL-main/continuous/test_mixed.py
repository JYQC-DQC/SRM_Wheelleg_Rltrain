from importlib import import_module
from types import SimpleNamespace

import mujoco
import numpy as np
import pytest
import torch

from shu_train.world_model import j001, stairs

mixed = import_module("RapidWM_WheelLeg_RL-main.continuous.mixed")
train = import_module("RapidWM_WheelLeg_RL-main.continuous.train")


def test_field_triangles_and_grid_match_mujoco_vertical_rays():
    atlas = mixed.geometry.build(mixed.EVAL_SEED)
    terrain = mixed.MixedTerrain(atlas, (), (), (), "cpu")
    xml = f'<asset>{atlas.asset_xml}</asset><worldbody><geom type="plane" size="80 80 0.1"/>'
    xml += atlas.world_xml + atlas.grid_xml + "</worldbody>"
    model = mujoco.MjModel.from_xml_string(f"<mujoco>{xml}</mujoco>")
    data = mujoco.MjData(model)
    mujoco.mj_forward(model, data)
    rng = np.random.default_rng(131)
    xy = [rng.uniform(-5.9, 5.9, (64, 2)) + c for c in atlas.rough_xy]
    xy.append([(b.x_center, b.y_center) for b in atlas.grid_boxes])
    points = np.vstack([*xy, atlas.grid_xy]).astype(np.float32)
    direction, geom = np.array([0.0, 0.0, -1.0]), np.array([-1], dtype=np.int32)
    measured = [1 - mujoco.mj_ray(model, data, np.array([x, y, 1.0]), direction, None, 1, -1, geom) for x, y in points]
    np.testing.assert_allclose(terrain.ground_height(*torch.tensor(points).T), measured, atol=1e-6, rtol=0)
    assert terrain.feat_dim == 9


def test_boundaries_native_queries_and_smooth_gradients():
    atlas = mixed.geometry.build(253)
    boxes, ramps, zones = mixed.geo.build_terrain_layout((0.18, 0.21), "all", 0.2225, 0.06)
    boxes += stairs.boxes()
    terrain = mixed.MixedTerrain(atlas, boxes, ramps, zones, "cpu")
    native = mixed.geo.ArenaTerrain(boxes, "cpu", ramps, zones)
    x = torch.tensor([b.x_center for b in boxes])
    y = torch.tensor([b.y_center for b in boxes])
    assert torch.equal(terrain.ground_height(x, y), native.ground_height(x, y))
    x = torch.tensor([[26.0, 38, 50, 62], [32.02, 44.07, 56.12, 0]], requires_grad=True)
    y = torch.full_like(x, -66.0)
    z = terrain.smooth_ground_height(x, y)
    assert z.shape == (2, 4) and z[1, -1] == 0
    assert torch.allclose(z[0], torch.full_like(z[0], float(atlas.rough[0, 0, 0])))
    assert torch.isfinite(torch.autograd.grad(z.sum(), x)[0]).all()
    invalid = torch.tensor([float("nan"), float("inf"), -1e10])
    assert not terrain.ground_height(invalid, invalid).any()


def test_commands_fit_one_episode_and_preserve_stair_and_release_slots():
    assert {r for seed in range(100) for r in mixed.training_rows(seed)} == set(range(17))
    clips = mixed.commands(173)
    assert len(clips) == mixed.N_CLIPS
    assert sum(c[0, 0] > 0 for c in clips) == mixed.N_CLIPS // 2
    for c in clips:
        assert len(c) < 1000 and (c[:, 3] >= 0.16).all() and (c[:, 3] <= 0.28).all()
        assert not c[:, [1, 4]].any() and not c[-60:, 0].any()
        assert 3.7 < (c[:, 0].cumsum(0) / 100).abs().max() < 4.4
    with pytest.raises(ValueError, match="Reserved"):
        mixed.install(mixed.EVAL_SEED, 0.3, 0.09, 0.05, 0.10)
    for overrides in (dict(grid_share=0), dict(rough_share=0), dict(stair_prob=0.85)):
        with pytest.raises(ValueError, match="P1 tiles"):
            train.prepare(dict(log_dir="log", resume="x", demo_path="demo", **overrides))


def test_sampling_preserves_other_obstacles_stairs_and_recovery():
    torch.manual_seed(731)
    n = 50000
    terrain = mixed.MixedTerrain(mixed.geometry.build(293), (), (), (), "cpu")
    original = 6 + 3 * stairs.PER_DIRECTION
    names = [f"aio{i}" for i in range(6)] + [f"stair{i}" for i in range(original - 6)]
    cmd = j001.OnlineCommands(torch.zeros(original * 10, 5), [10] * original, names=names)
    cmd.stair_start, cmd.stair_prob, cmd.lanes = 6, 0.3, torch.ones(1)
    cmd = mixed.add_commands(cmd, 98)
    assert cmd.names[:original] == names and cmd.names[original] == "mixed0"
    env = SimpleNamespace(
        device="cpu",
        N=n,
        cmd=cmd,
        terrain=terrain,
        _reset_z_table=torch.tensor([0.22]),
        _reset_q_table=torch.ones(1, 38),
    )
    # A synthetic balanced batch with 60% of locations eligible and 40% kept intact.
    incoming = torch.tensor([1, 2, 3, 4, 4, 1, 0, 5, 6, 77]).repeat(n // 10)
    f = cmd.clip_start[incoming]
    batch = (f, cmd.frame_bin[f], *(torch.zeros(n, k) for k in [3, 4, 3, 3, 38, 38]))
    result = mixed.reset_batch(env, batch, 0.60, 0.05, 0.10)
    changed = result[0] != f
    assert not changed[(incoming == 0) | (incoming >= 5)].any()
    for before, after in zip(batch, result, strict=True):
        assert torch.equal(before[~changed], after[~changed])
    pos = result[2]
    assert float(((pos[:, 1] + 66).abs() < 0.5).float().mean()) == pytest.approx(0.05, abs=0.004)
    assert float(((pos[:, 1] + 78).abs() < 0.5).float().mean()) == pytest.approx(0.10, abs=0.005)
    assert torch.equal(result[1], cmd.frame_bin[result[0]])
    assert (cmd.clip_id[result[0][changed]] >= original).all()
    assert (pos[changed, 2] >= 0.22).all() and result[6][changed].all()
    assert torch.allclose(result[3][changed].norm(dim=1), torch.ones(changed.sum()))
