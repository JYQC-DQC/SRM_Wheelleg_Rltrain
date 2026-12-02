"""The legacy playback terrain must preserve its geometry and physically support both J001 models."""

from pathlib import Path

import numpy as np
import pytest
import yaml

mj = pytest.importorskip("mujoco")

from shu_train.tools.mj_scut_map import (  # noqa: E402
    SCUT_TERRAIN_GROUP,
    apply_scut_map,
    scut_tiles,
    select_spawn,
    write_scut_scene,
)

SHU = Path(__file__).resolve().parents[1]


def ray_down(model, data, x: float, y: float) -> tuple[str, float]:
    hit = np.empty(1, dtype=np.int32)
    groups = np.zeros(6, dtype=np.uint8)
    groups[SCUT_TERRAIN_GROUP] = 1
    dist = mj.mj_ray(model, data, np.array([x, y, 1.0]), np.array([0.0, 0.0, -1.0]), groups, True, -1, hit)
    assert dist >= 0
    return model.geom(hit[0]).name, 1.0 - dist


def test_legacy_spawn_selection():
    tiles = scut_tiles()
    assert len({(tile.profile, tile.row) for tile in tiles}) == 88
    assert {tile.row for tile in tiles} == set(range(1, 9))
    assert len({tile.profile for tile in tiles}) == 11
    assert select_spawn() == (9.8, 13.0, 0.0)
    assert select_spawn("down_two", 2) == (9.8, 58.0, 0.1225)
    with pytest.raises(ValueError, match="rows: 1..8"):
        select_spawn("up_one", 0)
    with pytest.raises(ValueError, match="profile='unknown'"):
        select_spawn("unknown", 2)


@pytest.mark.parametrize(
    ("variant", "config"),
    [("1127_chassis", "robot.yaml"), ("1129_fixed_gimbal", "robot_1129_fixed_gimbal.yaml")],
)
def test_archived_map_loads_and_collides_with_j001(tmp_path, variant, config):
    source = SHU / "assets" / "mujoco_j001" / variant / "demo_J001.xml"
    spec = mj.MjSpec.from_file(str(source))
    flat = spec.compile()
    apply_scut_map(spec)
    attached = spec.compile()
    output = write_scut_scene(source, tmp_path / "separate directory" / "course.xml")
    written = mj.MjModel.from_xml_path(str(output))

    for model in (attached, written):
        assert (model.nbody, model.nq, model.nv, model.neq, model.nu) == (
            flat.nbody,
            flat.nq,
            flat.nv,
            flat.neq,
            flat.nu,
        )
        np.testing.assert_array_equal(model.qpos0, flat.qpos0)
        np.testing.assert_array_equal(model.body_mass, flat.body_mass)
        np.testing.assert_array_equal(model.actuator_gear, flat.actuator_gear)
        assert model.opt.timestep == flat.opt.timestep
        assert model.ngeom == flat.ngeom - 1 + 937
        assert model.nhfield == 16
        world = model.geom_bodyid == 0
        assert np.all(model.geom_contype[world] == 2)
        assert np.all(model.geom_conaffinity[world] == 1)
        assert np.all(model.geom_group[world] == SCUT_TERRAIN_GROUP)

        data = mj.MjData(model)
        mj.mj_forward(model, data)
        for tile in scut_tiles():
            x, y, z = tile.spawn_xyz_m
            name, hit_z = ray_down(model, data, x, y)
            prefix = f"course_{tile.profile}_{tile.row - 1}"
            assert name == prefix or name.startswith(prefix + "_")
            assert hit_z == pytest.approx(z, abs=1e-8)
        assert ray_down(model, data, 11.3, 13.0)[1] == pytest.approx(0.0)
        assert ray_down(model, data, 11.5, 13.0)[1] == pytest.approx(0.06125)
        assert ray_down(model, data, 10.0, 8.5) == ("ground", pytest.approx(-0.1))
        assert ray_down(model, data, 13.2, 94.0) == ("course_rough_1", pytest.approx(-0.000973913, abs=1e-7))

    settings = yaml.safe_load((SHU / "config" / config).read_text(encoding="utf-8"))
    attached.opt.timestep = 1 / settings["control_hz"]
    asset = settings["asset"]
    root = attached.joint("floating_base").qposadr[0]
    for profile, floor in [("down_two", "course_down_two_1_0"), ("rough", "course_rough_1")]:
        data = mj.MjData(attached)
        x, y, z = select_spawn(profile)
        data.qpos[root : root + 3] = [x, y, asset["initial_root_position_m"][2] + z]
        for name, position in asset["initial_joint_positions_rad"].items():
            data.qpos[attached.joint(name).qposadr[0]] = position
        mj.mj_forward(attached, data)
        assert data.ncon == 0
        wheels = set()
        for _ in range(round(0.08 / attached.opt.timestep)):
            mj.mj_step(attached, data)
            for contact in data.contact:
                names = {attached.geom(idx).name for idx in contact.geom}
                if floor in names:
                    wheels.update(names - {floor})
        assert {"left_drive_wheel_contact", "right_drive_wheel_contact"} <= wheels
        assert np.isfinite(data.qpos).all()
        assert not data.warning.number.any()
