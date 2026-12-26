"""Probe the compiled MuJoCo atlas independently of its renderer and SHU robot."""

from copy import deepcopy
from math import radians, tan
from pathlib import Path

import numpy as np
import pytest
import yaml

mj = pytest.importorskip("mujoco")
from shu_train.tools.mj_training_stairs import StairCourse  # noqa: E402


@pytest.fixture(scope="module")
def meta():
    path = Path(__file__).resolve().parents[1] / "config/policies/p1/policy_meta.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def compile_atlas(course):
    spec = mj.MjSpec()
    spec.worldbody.add_geom(name="ground", type=mj.mjtGeom.mjGEOM_PLANE, size=[0, 0, 0.05])
    course.apply(spec)
    model = spec.compile()
    data = mj.MjData(model)
    mj.mj_forward(model, data)

    def surface(x, y, start=5.0):
        distance = mj.mj_ray(model, data, [x, y, start], [0, 0, -1], None, True, -1, None)
        assert distance >= 0, (x, y, start)
        return start - distance

    return surface


@pytest.fixture(scope="module")
def atlas(meta):
    original = deepcopy(meta)
    state = np.random.get_state()
    course = StairCourse(meta, mixed=True)
    after = np.random.get_state()
    np.testing.assert_array_equal(after[1], state[1])
    assert after[2:] == state[2:]
    surface = compile_atlas(course)
    assert meta == original
    return course, surface


def test_profiles_spawn_grid_and_independent_flat_replay(meta, atlas):
    course, surface = atlas
    stairs = ("pyramid_up", "pyramid_down", "pyramid_up_lip", "pyramid_down_lip")
    columns = ("flat", "rough", "grid", "slope", *stairs, "slope_inverted")
    assert set(course.profiles) == {*columns, "flat_replay"}
    assert set(StairCourse(meta).profiles) == set(stairs)
    for col, name in enumerate(columns):
        count = 9 if name.startswith("pyramid_up") else 17
        assert list(course.valid_rows(name)) == list(range(count))
        for row in course.valid_rows(name):
            x, y, z = course.spawn(name, row)
            assert (x, y) == ((row - 8) * 12, (col - 4) * 12)
            lo, hi = course.height_ranges[name, row]
            assert 0 < lo <= hi
            # Grid and rough place the origin above the centre to clear nearby features.
            if name not in ("grid", "rough"):
                assert surface(x, y) == pytest.approx(z, abs=2e-6)
    assert list(course.valid_rows("flat_replay")) == [0]
    x, y, z = course.spawn("flat_replay", 0)
    assert z == -32
    assert surface(x, y, start=-20) == pytest.approx(z)
    assert surface(0, -48) == pytest.approx(0)
    assert surface(96, 0) == pytest.approx(6 * 0.21)  # Padded physical descent row.


def test_both_slope_signs_have_the_same_difficulty_and_four_faces(atlas):
    course, surface = atlas
    # Seed 42, 17 difficulty draws per column, shared across the paired slopes.
    for row, angle in ((0, 0), (8, 11.933132), (16, 25)):
        for name, sign in (("slope", 1), ("slope_inverted", -1)):
            x, y, z = course.spawn(name, row)
            assert z == pytest.approx(sign * 4.5 * tan(radians(angle)), abs=2e-6)
            for dx, dy in ((1.48, -1.48), (3.5, 0.7), (-2.1, 1.9), (3.2, -4.5), (-4.1, 4.4)):
                expected = sign * (6 - max(1.5, abs(dx), abs(dy))) * tan(radians(angle))
                assert surface(x + dx, y + dy) == pytest.approx(expected, abs=2e-5)


def test_rough_axis_order_negative_samples_and_grid_draws(meta, atlas):
    course, surface = atlas
    # Frozen Isaac Lab 2.3.2 samples at unambiguous 10 cm lattice nodes, X index first.
    x, y, origin = course.spawn("rough", 16)
    assert origin == pytest.approx(0.040)
    for i, j, z in ((10, 11, 0), (11, 11, 0.025), (20, 35, 0.010), (35, 20, -0.005), (60, 60, 0.010)):
        assert surface(x - 6 + i / 10, y - 6 + j / 10) == pytest.approx(z, abs=2e-6)

    # Seventeen rough fields precede the independently drawn bar widths and counts.
    x, y, z = course.spawn("grid", 8)
    assert z == pytest.approx(0.0202356, abs=1e-7)
    assert surface(x, y) == pytest.approx(0)
    width = 0.051706
    for dx, dy, count in ((1, 0, 4), (0, 1, 2)):
        gap = (12 - count * width) / (count + 1)
        for bar in range(count):
            center = -6 + gap + width / 2 + bar * (width + gap)
            for offset, expected in ((0, z), (width / 2 - 0.001, z), (width / 2 + 0.001, 0)):
                d = center + offset
                assert surface(x + d * dx, y + d * dy) == pytest.approx(expected, abs=2e-6)
    other = deepcopy(meta)
    other["training"]["seed"] += 1
    assert StairCourse(other, mixed=True).spawn("grid", 8)[2] != z
    assert StairCourse(meta, mixed=True).spawn("grid", 8)[2] == z


def test_riser_positions_and_lip_footprint(atlas):
    course, surface = atlas
    for name, row, sign in (("pyramid_down", 14, -1), ("pyramid_up", 7, 1)):
        x, y, z = course.spawn(name, row)
        assert z == pytest.approx(sign * 1.2)
        assert surface(x + 1.99, y) == pytest.approx(z)
        assert surface(x + 2.01, y) == pytest.approx(z - sign * 0.20)
        x, y, z = course.spawn(name + "_lip", row)
        assert z == pytest.approx(sign * 0.9)
        assert surface(x, y + 1.99) == pytest.approx(z)
        assert surface(x, y + 2.05) == pytest.approx(z + (0.05 if sign > 0 else 0.20))
        assert surface(x, y + 2.11) == pytest.approx(z - sign * 0.15)


def test_flush_tile_boundaries_and_five_metre_border(atlas):
    _, surface = atlas
    for delta in (-1e-4, 1e-4):
        for x in (-102, -6, 6, 90, 102):
            for y in range(-48, 49, 12):
                # Avoid a grazing ray precisely along a rough height-field triangle edge.
                assert surface(x + delta, y + 0.037) == pytest.approx(0, abs=1e-4)
        for y in range(-54, 55, 12):
            assert surface(96, y + delta) == pytest.approx(0, abs=1e-4)
    for x, y in ((-106.9, 0), (106.9, 58.9), (0, -58.9), (0, 58.9)):
        assert surface(x, y) == pytest.approx(0)


def test_archived_height_only_course_uses_saved_row_count(meta):
    old = deepcopy(meta)
    terrain = old["stages"]["stairs"]["terrain"]
    terrain.pop("stair_levels")
    terrain["rows"] = 10
    for name, profile in terrain["profiles"].items():
        profile["row_range"] = [0, 9]
        if name.startswith("pyramid"):
            profile["geometry"].update(step_width_m=0.3, step_height_range_m=[0.10, 0.21])
    mixed = StairCourse(old, mixed=True)
    dedicated = StairCourse(old)
    for name in dedicated.profiles:
        assert list(mixed.valid_rows(name)) == list(range(10))
        for row in (0, 5, 9):
            assert mixed.spawn(name, row) == dedicated.spawn(name, row)
            assert mixed.height_ranges[name, row] == dedicated.height_ranges[name, row]
