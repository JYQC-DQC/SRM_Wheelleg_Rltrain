from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import torch
import yaml
from test_shu_mixed_variants import terrain_module as terrain_module

from shu_train.wheelleg.shu_terrain import (
    STAIR_PROFILES,
    MixedTerrainRuntime,
    mixed_columns,
    natural_pyramid_layout,
    stair_geometry,
    stair_lip_dimensions,
)


@pytest.fixture
def p1_terrain():
    path = Path(__file__).resolve().parents[1] / "config/policies/p1/policy_meta.yaml"
    settings = yaml.safe_load(path.read_text(encoding="utf-8"))["stages"]["stairs"]["terrain"]
    assert settings["route"]["clearance_m"] == 0.50
    for name, profile in settings["profiles"].items():
        if name in STAIR_PROFILES:
            assert "ground_thickness_m" not in profile["geometry"]
    return settings


def test_shipped_p1_mix_keeps_direction_shares_and_uses_initial_lip_probabilities(p1_terrain):
    columns = mixed_columns(p1_terrain)
    ids = torch.arange(16_000)
    zeros = torch.zeros_like(ids)
    terrain = SimpleNamespace(
        terrain_origins=torch.zeros(p1_terrain["rows"], len(columns), 3),
        terrain_types=zeros.clone(),
        terrain_levels=zeros.clone(),
        env_origins=torch.zeros(len(ids), 3),
    )
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(11)
        mix = MixedTerrainRuntime(p1_terrain, len(ids), "cpu")
        mix.reset(terrain, ids, zeros.bool(), zeros.bool(), evaluation=False)
    profile, lip, pyramid = torch.tensor(
        [
            (STAIR_PROFILES.index(name) if name in STAIR_PROFILES else -1, raised, tower)
            for name, raised, tower in columns
        ]
    )[terrain.terrain_types].unbind(-1)
    stair = profile >= 0
    assert torch.equal(stair, pyramid.bool())
    assert stair.float().mean().item() == pytest.approx(0.45, abs=0.02)
    raised = profile == STAIR_PROFILES.index("pyramid_up")
    assert not (mix.reverse_descent & ~raised).any()
    # Check exact allocation as well as realized samples. No change to the free terrain mix.
    weights = mix.draw_weights.view(3, -1)
    torch.testing.assert_close(weights[0, :4], torch.tensor([0.30, 0.05, 0.10, 0.10]))
    torch.testing.assert_close(weights[1, 4:6], torch.tensor([0.20, 0.25]))
    assert not weights[2].any() and not mix.reverse_descent.any()
    straight = mix.straight_min_vx != 0
    assert not (mix.up_gentle & (~stair | raised | straight)).any()
    assert not (mix.down_gentle & (~raised | straight)).any()
    assert not (mix.lip_static & ~mix.lip_replay).any()
    for task, share, direction in (
        (stair & ~raised, 0.25, "up"),
        (raised, 0.20, "down"),
    ):
        assert task.float().mean().item() == pytest.approx(share, abs=0.015)
        assert (mix.task_ids[task] == int(direction == "down")).all()
        if direction == "up":
            assert (mix.straight_min_vx[task & straight] == 1.0).all()
            for mask, fraction in ((straight, 0.70), (mix.up_gentle, 0.20), (~(straight | mix.up_gentle), 0.10)):
                assert mask[task].float().mean().item() == pytest.approx(fraction, abs=0.03)
        else:
            for mask, fraction in (
                ((mix.straight_min_vx == 1.5) & ~mix.lip_replay, 0.30),
                (mix.straight_min_vx == -1.5, 0.10),
                (mix.lip_replay, 0.20),
                (mix.down_gentle, 0.20),
                (~(straight | mix.down_gentle), 0.20),
            ):
                assert mask[task].float().mean().item() == pytest.approx(fraction, abs=0.03)
            replay_rows = terrain.terrain_levels[mix.lip_replay]
            assert set(replay_rows.tolist()) == {3, 7, 8}
            for level, weight in ((3, 0.25), (7, 0.5), (8, 0.25)):
                assert (replay_rows == level).float().mean().item() == pytest.approx(weight, abs=0.06)
            assert mix.lip_static[mix.lip_replay].float().mean().item() == pytest.approx(0.30, abs=0.06)
            assert lip[mix.lip_replay].all() and (mix.straight_min_vx[mix.lip_replay] == 1.5).all()
        assert not (mix.lip_replay & ~raised).any()
        assert not straight[~stair].any()
        task = task & ~mix.lip_replay
        levels = terrain.terrain_levels[task]
        assert set(levels.tolist()) == set(range(6))
        probs = torch.tensor([row["lip_probability"] for row in p1_terrain["stair_levels"][direction]])
        assert not lip[task][probs[levels] == 0].any()
        assert lip[task].float().mean().item() == pytest.approx(probs[levels].mean().item(), abs=0.035)


def test_archived_combined_stair_share_keeps_even_split(p1_terrain):
    p1_terrain["groups"] = dict(rough=0.05, grid=0.10, slope=0.10, stairs=0.45)
    weights = MixedTerrainRuntime(p1_terrain, 8, "cpu").draw_weights.view(3, -1)
    torch.testing.assert_close(weights[1, 4:6], torch.tensor([0.225, 0.225]))


@pytest.mark.parametrize(
    "shares",
    [
        {"stairs_up": 0.45},
        {"stairs_up": 0.25, "stairs_down": 0.25},
        {"stairs_up": 0.45, "stairs_down": 0.0},
        {"stairs_up": 0.25, "stairs_down": None},
        {"stairs_up": 0.25, "stairs_down": 0.10, "stairs": 0.10},
    ],
)
def test_reject_invalid_direction_shares_before_sim_launch(tmp_path, shares):
    from shu_train.wheelleg.training import load_training

    config = Path(__file__).resolve().parents[1] / "config"
    policy = yaml.safe_load((config / "policies/p1/policy_meta.yaml").read_text(encoding="utf-8"))
    policy["stages"]["stairs"]["terrain"]["groups"] = dict(rough=0.05, grid=0.10, slope=0.10, **shares)
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(policy), encoding="utf-8")
    with pytest.raises(ValueError, match="terrain.groups"):
        load_training("p1-stairs", config / "robot.yaml", path)


def test_shipped_p1_tower_grid_keeps_every_raised_ring(terrain_module, p1_terrain):  # noqa: F811 (shared fixture)
    sx, sy = p1_terrain["tile_size_m"]
    lift, depth = stair_lip_dimensions(p1_terrain)
    assert (lift, depth) == pytest.approx((0.05, 0.10))
    generator = terrain_module.MixedTerrainGenerator()
    generator.cfg = SimpleNamespace(
        difficulty_range=(0, 1),
        num_rows=p1_terrain["rows"],
        sub_terrains={
            (name, raised): SimpleNamespace(
                size=(sx, sy),
                profile=name,
                parameters=p1_terrain["profiles"][name]["geometry"],
                row_geometries=[stair_geometry(p1_terrain, name, row) for row in range(p1_terrain["rows"])],
                stair_lip=(lift, depth) if raised else None,
                pyramid=True,
            )
            for name, raised, pyramid in mixed_columns(p1_terrain)
            if pyramid
        },
    )
    assert len(generator.cfg.sub_terrains) == 4
    assert generator.cfg.num_rows == 17
    generator.np_rng = np.random.default_rng(42)

    def get_mesh(difficulty, cfg):
        (mesh,), center_origin = terrain_module.mixed_terrain(difficulty, cfg)
        return mesh, (difficulty, center_origin)

    generator._get_terrain_mesh = get_mesh
    heights = {}

    def check_row(mesh, origin_and_difficulty, row, _col, cfg):
        difficulty, origin = origin_and_difficulty
        assert tuple(origin[:2]) == (sx / 2, sy / 2)
        np.testing.assert_array_equal(mesh.triangles[-2:, :, 2], origin[2])
        assert (origin[2] > 0) if cfg.profile == "pyramid_up" else (origin[2] < 0)
        top = mesh.face_normals[:, 2] > 0.999
        centers = mesh.triangles_center[top]
        z = centers[:, 2]
        xy = np.abs(centers[:, :2] - (sx / 2, sy / 2))
        area = mesh.area_faces[top]
        levels = p1_terrain["stair_levels"]["up" if cfg.profile == "pyramid_down" else "down"]
        level = levels[min(row, len(levels) - 1)]
        height = cfg.parameters["step_height_m"]
        assert height == level["step_height_m"]
        key = (cfg.profile, row)
        assert height == heights.setdefault(key, height)
        direction = cfg.profile.split("_")[-1]
        tread = cfg.parameters["step_width_m"]
        assert tread == level["step_width_m"] and cfg.parameters["platform_width_m"] == pytest.approx(4.0)
        # Count vertical riser faces independently on a ray parallel to the X axis, facing +X.
        normals = mesh.face_normals
        wall = (
            (np.abs(normals[:, 0]) > 0.999)
            & (mesh.triangles_center[:, 0] > 0.001)
            & (mesh.triangles_center[:, 0] < sx / 2)
        )
        positions = np.unique(np.round(mesh.triangles_center[wall, 0], 8))
        expected_normal = -1 if direction == "up" else 1
        principal = np.unique(np.round(mesh.triangles_center[wall & (normals[:, 0] * expected_normal > 0.999), 0], 8))
        count = len(principal)
        assert cfg.parameters["first_edge_x_m"] == pytest.approx(1.10)
        assert count == level["step_count"]
        outer_obstruction_x = principal[0] - (depth if cfg.stair_lip is not None and direction == "down" else 0)
        apron = sx / 2 - 2.0 - (count - 1) * tread - (depth if cfg.stair_lip is not None else 0)
        assert outer_obstruction_x == pytest.approx(apron)
        assert apron >= 1.10
        np.testing.assert_allclose(mesh.vertices[:4, 2], 0.0)
        assert area.sum() == pytest.approx(sx * sy)

        assert count >= 1 and len(positions) == count * (2 if cfg.stair_lip is not None else 1)
        np.testing.assert_allclose(np.diff(principal), tread, atol=1e-6)
        start = principal[0]
        assert start >= cfg.parameters["first_edge_x_m"] - 1e-6
        if cfg.stair_lip is None:
            sign = 1 if direction == "up" else -1
            assert np.unique(np.round(z, 8)) == pytest.approx(sorted(sign * height * i for i in range(count + 1)))
            return
        # Check the whole horizontal crest area, not just a cross-section that could miss gaps around the rim.
        for i in range(count):
            x = sx / 2 - start - i * tread
            y = min(sx, sy) / 2 - start - i * tread
            if direction == "up":
                crest = i * (height - lift) + height
                inner, outer = (x - depth, y - depth), (x, y)
            else:
                crest = -i * (height - lift) + lift
                inner, outer = (x, y), (x + depth, y + depth)
            # At the lowest row a neighbouring deck can share this Z; restrict to this ring's footprint.
            ring = (xy <= outer).all(axis=1) & (xy >= inner).any(axis=1)
            expected = 4 * (np.prod(outer) - np.prod(inner))
            assert area[ring & np.isclose(z, crest)].sum() == pytest.approx(expected), (cfg.profile, row, i)

    generator._add_sub_terrain = check_row
    generator._generate_curriculum_terrains()
    assert len(heights) == len(STAIR_PROFILES) * generator.cfg.num_rows


def test_real_stair_aprons_and_shared_gaps(p1_terrain):
    columns = mixed_columns(p1_terrain)
    runtime = MixedTerrainRuntime(p1_terrain, 8, "cpu")
    levels = p1_terrain["stair_levels"]
    assert [len(levels[d]) for d in ("up", "down")] == [17, 9]
    assert [levels[d][-1]["lip_probability"] for d in ("up", "down")] == [0.5, 0.5]
    assert levels["up"][2]["lip_probability"] == levels["down"][0]["lip_probability"] == 0.1
    apron = 6 - runtime.obstacle_half_widths[:, [i for i, (_, _, pyramid) in enumerate(columns) if pyramid]]
    assert apron.min().item() == pytest.approx(1.1)
    assert (apron[1:] + apron[:-1]).min().item() == pytest.approx(2.2)
    assert (apron[:, 1:] + apron[:, :-1]).min().item() == pytest.approx(2.4)
    assert (apron - 2 * p1_terrain["route"]["clearance_m"]).min().item() == pytest.approx(0.1)
    # This row fits the nominal 1.10 m apron without a lip, but not with one.
    g = {**stair_geometry(p1_terrain, "pyramid_down", 16), "step_width_m": 0.57}
    natural_pyramid_layout((12, 12), g, down=True, lip_width_m=0.0)
    with pytest.raises(ValueError, match="capacity"):
        natural_pyramid_layout((12, 12), g, down=True, lip_width_m=0.10)


def test_mujoco_stair_course_uses_curriculum_rows_and_height_targets(p1_terrain):
    mj = pytest.importorskip("mujoco")
    if not hasattr(mj, "MjSpec"):
        pytest.skip("course playback requires MuJoCo MjSpec")
    from shu_train.tools.mj_training_stairs import StairCourse

    course = StairCourse({"training": {"seed": 42}, "stages": {"stairs": {"terrain": p1_terrain}}})
    assert len(course.tiles) == 4 * 17
    spec = mj.MjSpec.from_string(
        '<mujoco><worldbody><geom name="ground" type="plane" size="1 1 .1"/></worldbody></mujoco>'
    )
    course.apply(spec)
    model = spec.compile()
    data = mj.MjData(model)
    mj.mj_forward(model, data)
    for (label, row), (x, y, deck, bands) in course.tiles.items():
        name = label.removesuffix("_lip")
        g = stair_geometry(p1_terrain, name, row)
        lip = label.endswith("_lip")
        assert len(bands) == g["step_count"] * (1 + lip) + 1
        assert bands[0][1] <= 4.9 + 1e-8
        assert bands[-1][0] == pytest.approx(2.0)
        assert deck == pytest.approx(
            (-1 if name == "pyramid_down" else 1) * g["step_count"] * (g["step_height_m"] - 0.05 * lip)
        )
        assert course.height_ranges[label, row] == g["height_range_m"]
        for outer, inner, height in bands:
            start = np.array([x + (outer + inner) / 2, y, 4.0])
            distance = mj.mj_ray(model, data, start, np.array([0.0, 0.0, -1.0]), None, True, -1, None)
            assert 4.0 - distance == pytest.approx(height)


@pytest.mark.parametrize(
    "key,value",
    [
        ("step_count", 11),
        ("step_width_m", 0.49),
        ("step_width_m", 0.57),
        ("resampling_time_s", 4.0),
        ("down_height_range_m", [0.18, 0.32]),
        ("max_init_level", -1),
        ("max_init_level", 1.5),
        ("mode", "invalid"),
        ("up_orientation", 0.0),
        ("down_orientation", -5.0),
        ("up_orientation_clip", 1.0),
        ("down_orientation_clip", float("inf")),
        ("pitch_clip_deg", 15),
        ("pitch_clip_deg", 91),
        ("zero_yaw_sigma_rad_s", float("inf")),
        ("tracking_sigma", None),
        ("tracking_scale", True),
        ("leg_joint_vel", -1.0),
        ("joint_acc", None),
        ("action_smoothness_leg", True),
        ("action_smoothness_wheel", float("inf")),
        ("step_height_m", 0.05),
        ("lip_probability", 1.1),
        ("height_range_m", [0.28, 0.31]),
        ("vx_range_m_s", [0.4, 2.6]),
        ("vx_range_m_s", [-2.0, 2.0]),
        ("guide_contact_scale", 1.2),
        ("stuck_weight", -0.1),
        ("reverse_descent_share_of_stairs", 0.05),
        ("initial_linear_speed_abs_m_s", -0.1),
        ("initial_angular_speed_abs_rad_s", float("inf")),
        ("wz_range_rad_s", [None, 4.0]),
        ("stuck_min_command_m_s", -0.1),
        ("stuck_command_fraction", 1.1),
        ("down_lip_levels", [3, 7, 9]),
        ("down_lip_levels", [3, 7, 7]),
        ("down_lip_weights", [0.25, 0.25, 0.25]),
        ("down_lip_weights", [0.25, 0.75]),
        ("down_lip_static_share", 1.1),
        ("down_reverse_share", 0.41),
        ("down_gentle_share", 0.41),
        ("down_gentle_wz_max_rad_s", 4.1),
        ("up_min_speed_m_s", 2.1),
        ("straight_share", 1.0),
        ("up_straight_share", 0.0),
        ("up_gentle_share", 0.31),
        ("up_gentle_wz_max_rad_s", 4.1),
        ("down_lip_share", 0.51),
        ("min_speed_m_s", 2.1),
        ("up_stuck_window_s", 0.0),
        ("up_stuck_timeout_multiplier", 0.9),
    ],
)
def test_reject_unusable_levels_before_sim_launch(tmp_path, key, value):
    from shu_train.wheelleg.training import load_training

    config = Path(__file__).resolve().parents[1] / "config"
    policy = yaml.safe_load((config / "policies/p1/policy_meta.yaml").read_text(encoding="utf-8"))
    stairs = policy["stages"]["stairs"]
    terrain = stairs["terrain"]
    target = next(
        group
        for group in (
            stairs,
            stairs["stair_rewards"],
            terrain["stair_levels"]["up"][-1],
            terrain["route"],
            terrain["curriculum"],
            terrain["curriculum"]["crossing"],
        )
        if key in group
    )
    target[key] = value
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(policy), encoding="utf-8")
    with pytest.raises(ValueError, match="capacity" if key == "step_width_m" and value == 0.57 else key):
        load_training("p1-stairs", config / "robot.yaml", path)


def test_stair_tables_have_wide_treads_forward_ascent_and_signed_descent(p1_terrain):
    assert p1_terrain["tile_size_m"] == [12.0, 12.0]
    assert p1_terrain["curriculum"]["mode"] == "per_env" and p1_terrain["curriculum"]["max_init_level"] == 5
    assert p1_terrain["curriculum"]["crossing"]["min_speed_m_s"] == 1.5
    assert p1_terrain["curriculum"]["crossing"]["up_min_speed_m_s"] == 1.0
    assert p1_terrain["route"]["resampling_time_s"] == 5.0
    assert p1_terrain["route"]["vx_range_m_s"] == [-2.0, 2.0]
    assert p1_terrain["route"]["wz_range_rad_s"] == [-4.0, 4.0]
    for direction, rows in p1_terrain["stair_levels"].items():
        widths = [r["step_width_m"] for r in rows]
        counts = [r["step_count"] for r in rows]
        assert widths == sorted(widths, reverse=True)
        assert counts == sorted(counts)
        assert (widths[0], widths[-1], counts[-1]) == (0.70, 0.50, 6)
        expected = [0.0, 2.0] if direction == "up" else [-2.0, 2.0]
        assert all(r["vx_range_m_s"] == expected for r in rows)
    down = p1_terrain["stair_levels"]["down"]
    assert [r["height_range_m"] for r in down] == [[0.18, 0.27]] * 2 + [[0.20, 0.28], [0.22, 0.29]] + [[0.24, 0.30]] * 5


def test_prior_directional_checkpoint_terrain_still_loads(tmp_path):
    from shu_train.wheelleg.training import load_training

    config = Path(__file__).resolve().parents[1] / "config"
    policy = yaml.safe_load((config / "policies/p1/policy_meta.yaml").read_text(encoding="utf-8"))
    stairs = policy["stages"]["stairs"]
    del stairs["stair_rewards"]
    terrain = stairs["terrain"]
    del terrain["route"]["resampling_time_s"]
    del terrain["route"]["wz_range_rad_s"]
    terrain["route"]["vx_range_m_s"] = [1.5, 2.5]
    for levels in terrain["stair_levels"].values():
        for level in levels:
            level["vx_range_m_s"] = [1.5, 2.5]
    terrain["curriculum"] = {
        "min_attempts": 512,
        "promote_success_rate": 0.75,
        "demote_success_rate": 0.40,
        "demote_consecutive_windows": 2,
        "replay_weights": [0.60, 0.25, 0.15],
    }
    terrain["stair_levels"]["up"][-1].update(step_count=10, step_width_m=0.30)
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(policy), encoding="utf-8")
    cfg = load_training("p1-stairs", config / "robot.yaml", path)
    assert cfg.stage["terrain"]["stair_levels"]["up"][-1]["step_count"] == 10
