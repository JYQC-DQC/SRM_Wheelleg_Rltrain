from importlib import import_module
from itertools import combinations
from pathlib import Path

import mujoco
import numpy as np
import pytest
import yaml

mix = import_module("RapidWM_WheelLeg_RL-main.continuous.mixed_geometry")


def test_matches_p1_snapshot_and_replay_tiles():
    policy = Path(__file__).resolve().parents[2] / "shu_train/config/policies/p1/policy_meta.yaml"
    if not policy.is_file():
        pytest.skip("The cloud build only uses the P1 geometry snapshot")
    from shu_train.tools.mj_training_stairs import StairCourse

    p1 = yaml.safe_load(policy.read_text(encoding="utf-8"))
    course = StairCourse(p1, mixed=True)
    for key in ("tile_size_m", "rows"):
        assert mix.SPEC[key] == course.terrain[key]
    for kind in ("rough", "grid"):
        assert mix.SPEC[kind] == course.terrain["profiles"][kind]["geometry"]
    atlas = mix.build(p1["training"]["seed"], tuple(course.rows))
    lift = atlas.rough[0, 0, 0]
    for i, row in enumerate(atlas.rows):
        np.testing.assert_allclose(atlas.rough[i] - lift, course.free["rough", row], atol=1e-12)
        assert atlas.rough_z[i] - lift == pytest.approx(course.spawn("rough", row)[2])
        bars = [b for b in atlas.grid_boxes if b.name.startswith(f"p1_grid_{row}_")]
        x, y = atlas.grid_xy[i] - np.array(mix.SIZE) / 2
        edges = [(b.x_min - x, b.x_max - x, b.y_min - y, b.y_max - y) for b in bars]
        np.testing.assert_allclose(edges, course.free["grid", row], atol=1e-12, rtol=0)
        assert all(b.height == course.spawn("grid", row)[2] for b in bars)


def test_static_mjcf_matches_probes_without_transposition_or_bar_overlap():
    atlas = mix.build(42)
    xml = f"<asset>{atlas.asset_xml}</asset><worldbody>{atlas.world_xml}{atlas.grid_xml}</worldbody>"
    model = mujoco.MjModel.from_xml_string(f"<mujoco>{xml}</mujoco>")
    assert model.nhfield == 3 and model.ngeom == len(atlas.grid_boxes) + 3
    for i, row in enumerate(atlas.rows):
        name = f"p1_rough_{row}"
        hid = model.hfield(name).id
        pos = model.geom(name).pos
        np.testing.assert_allclose(pos[:2], atlas.rough_xy[i])
        start = model.hfield_adr[hid]
        w, h = model.hfield_ncol[hid], model.hfield_nrow[hid]
        samples = model.hfield_data[start : start + w * h].reshape(h, w).T
        np.testing.assert_allclose(pos[2] + model.hfield_size[hid, 2] * samples, atlas.rough[i], atol=1e-8, rtol=0)
    for bar in atlas.grid_boxes:
        geom = model.geom(bar.name)
        np.testing.assert_allclose(geom.pos, (bar.x_center, bar.y_center, bar.height / 2), atol=1e-9, rtol=0)
        np.testing.assert_allclose(geom.size, (bar.half_x, bar.half_y, bar.height / 2), atol=1e-9, rtol=0)
    for a, b in combinations(atlas.grid_boxes, 2):
        dx = min(a.x_max, b.x_max) - max(a.x_min, b.x_min)
        dy = min(a.y_max, b.y_max) - max(a.y_min, b.y_min)
        assert min(dx, dy) < 1e-10


@pytest.mark.parametrize("seed", [0, 42, 2401, 4501, 999999])
def test_seeded_rows_stay_reproducible_and_above_floor(seed):
    # 2401 and 4501 have a spline cliff in the first draw and require a tile redraw.
    a, b = mix.build(seed), mix.build(seed, (16, 8, 0))
    assert a.rough.shape == (3, 121, 121)
    assert a.rough.min() > 0.003
    assert a.rough.max() > a.rough.min() + 0.03
    np.testing.assert_array_equal(a.rough[:-1, -1], a.rough[1:, 0])
    np.testing.assert_array_equal(a.rough, b.rough[::-1])
    diffs = np.diff(a.rough, axis=1), np.diff(a.rough, axis=2), a.rough[:, 1:, 1:] - a.rough[:, :-1, :-1]
    assert max(abs(d).max() for d in diffs) <= 0.05 + 1e-9
    assert all(0.01 <= bar.height <= 0.03 for bar in a.grid_boxes)


@pytest.mark.parametrize("bad", [(), (1, 1), (-1,), (17,)])
def test_invalid_row_numbers(bad):
    with pytest.raises(ValueError):
        mix.build(42, bad)
