from pathlib import Path
from types import SimpleNamespace

import pytest
import torch
import yaml

from shu_train.wheelleg.shu_terrain import MixedTerrainRuntime, mixed_columns
from shu_train.wheelleg.stair_rows import DirectionalStairCurriculum


@pytest.fixture
def terrain_settings():
    path = Path(__file__).resolve().parents[1] / "config/policies/p1/policy_meta.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["stages"]["stairs"]["terrain"]


@pytest.fixture
def legacy_settings(terrain_settings):
    terrain_settings["route"].pop("wz_range_rad_s")
    terrain_settings["route"].update(reverse_descent_share_of_stairs=0.10, vx_range_m_s=[1.5, 2.5])
    terrain_settings["curriculum"] = dict(
        min_attempts=512,
        promote_success_rate=0.75,
        demote_success_rate=0.40,
        demote_consecutive_windows=2,
        replay_weights=[0.6, 0.25, 0.15],
    )
    return terrain_settings


def test_window_thresholds_and_independent_directions(legacy_settings):
    c = DirectionalStairCurriculum(legacy_settings, "cpu")
    c.frontier[:] = torch.tensor([0, 3, 8])
    tasks = torch.arange(3).repeat_interleave(512)
    passed = torch.arange(512).repeat(3) < torch.tensor([384, 204, 512])[tasks]
    scores = torch.zeros_like(tasks, dtype=torch.float32)
    with torch.inference_mode():
        c.update(tasks, passed, scores)
    assert c.frontier.tolist() == [1, 3, 8]
    assert c.low_windows.tolist() == [0, 1, 0]
    assert c.metrics()["Curriculum/up_last_window_rate"] == 0.75
    c.update(tasks[:511] + 1, torch.zeros(511, dtype=torch.bool), scores[:511])
    assert c.frontier.tolist() == [1, 3, 8]
    assert c.attempts.tolist() == [0, 511, 0]
    c.update(torch.tensor([1, 0]), torch.tensor([False, False]), torch.tensor([0.399, 0.4]))
    assert c.frontier.tolist() == [1, 2, 8]
    assert c.low_windows.tolist() == [0, 0, 0]
    assert c.attempts.tolist() == [0, 0, 0]
    assert c.neutral.tolist() == [1, 0, 0]
    c.update(tasks[:512], torch.zeros(512, dtype=torch.bool), scores[:512])
    # A reset batch can overshoot the minimum, and exactly 40% breaks the low-rate streak.
    c.update(torch.zeros(515, dtype=torch.long), torch.arange(515) < 206, scores[:515])
    assert c.frontier.tolist() == [1, 2, 8]
    assert c.low_windows.tolist() == [0, 0, 0]


def test_replay_buckets_and_directional_checkpoint(legacy_settings):
    c = DirectionalStairCurriculum(legacy_settings, "cpu")
    c.frontier[:] = torch.tensor([10, 1, 0])
    ids = torch.arange(30000)
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(45)
        rows = c.sample(ids % 3)
    up = rows[ids % 3 == 0]
    assert set(up.tolist()) == set(range(11))
    assert (up == 10).float().mean().item() == pytest.approx(0.60, abs=0.02)
    assert ((up == 8) | (up == 9)).float().mean().item() == pytest.approx(0.25, abs=0.02)
    assert (up < 8).float().mean().item() == pytest.approx(0.15, abs=0.02)
    assert set(rows[ids % 3 == 1].tolist()) == {0, 1}
    assert not rows[ids % 3 == 2].any()
    c.update(torch.tensor([0, 1]), torch.tensor([True, False]), torch.zeros(2))
    snap = c.state_dict()
    restored = DirectionalStairCurriculum(legacy_settings, "cpu")
    restored.load_state_dict(snap)
    for key, value in c.state_dict().items():
        torch.testing.assert_close(restored.state_dict()[key], value)
    snap["frontier"][1] = 9
    with pytest.raises(ValueError, match="configured rows"):
        restored.load_state_dict(snap)
    with pytest.warns(UserWarning, match="Lv0"):
        restored.load_state_dict({"levels": torch.ones(50, dtype=torch.long)})
    assert not restored.frontier.any() and not restored.attempts.any()


def setup_runtime(cfg, count):
    mix = MixedTerrainRuntime(cfg, count, "cpu")
    terrain = SimpleNamespace(
        terrain_origins=torch.zeros(cfg["rows"], len(mixed_columns(cfg)), 3),
        terrain_types=torch.zeros(count, dtype=torch.long),
        terrain_levels=torch.zeros(count, dtype=torch.long),
        env_origins=torch.zeros(count, 3),
    )
    return mix, terrain


def test_latch_distance_before_return_and_reject_stale_or_replayed_rows(legacy_settings):
    legacy_settings["curriculum"]["min_attempts"] = 4
    mix, terrain = setup_runtime(legacy_settings, 8)
    ids = torch.arange(8)
    no = ids < 0
    mix.draw_weights.zero_()
    mix.draw_weights[len(mix.profile_names) + mix.profile_names.index("pyramid_down")] = 1
    mix.reset(terrain, ids, no, no, evaluation=False)
    assert mix.traverse.all() and not mix.task_ids.any()
    start = terrain.env_origins.clone()
    next_pos = start.clone()
    next_pos[:, 0] = torch.tensor([6.1, 6.2, 5.0, 6.0, 6.0, 6.5, 7.0, 7.0])
    next_pos[2, 1] = 4.0
    wheels = torch.zeros((8, 2), dtype=torch.bool)
    mix.step(terrain, start, next_pos, torch.ones(8), no, wheels)
    mix.step(terrain, next_pos, start, torch.ones(8), no, wheels)
    assert mix.distance_passed.tolist() == [True, True, True, False, False, True, True, True]
    assert mix.route_open.all() and not mix.crossed.any()
    end = dict(evaluation=False, final_xy=start[:, :2], tracking_fraction=torch.zeros(8))
    mix.reset(terrain, ids[:4], ~no, ~no, **end)
    assert mix.stair_rows.frontier.tolist() == [1, 0, 0]
    assert not mix.distance_passed[:4].any()
    mix.reset(terrain, ids[4:], ~no, no, **end)
    assert not mix.stair_rows.attempts.any()
    mix.reset(terrain, ids, no, no, evaluation=True)
    assert (terrain.terrain_levels == 16).all()
    mix.reset(terrain, ids, ~no, no, **end)
    assert not mix.stair_rows.attempts.any()


def test_runtime_samples_the_correct_profile_and_skips_replay_scores(legacy_settings):
    n = 12000
    mix, terrain = setup_runtime(legacy_settings, n)
    ids = torch.arange(n)
    no = ids < 0
    c = mix.stair_rows
    c.frontier[:] = torch.tensor([2, 6, 3])
    c.minimum = n
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(42)
        mix.reset(terrain, ids, no, no, evaluation=False)
    expected = []
    for task, level, lip_rate in [(0, 2, 0.1), (1, 6, 0.25), (2, 3, 0.15)]:
        current = mix.traverse & (mix.task_ids == task) & (terrain.terrain_levels == level)
        assert current.any()
        expected.append(int(current.sum()))
        assert mix.reverse_descent[current].all().item() == (task == 2)
        columns = terrain.terrain_types[current]
        assert set(columns.tolist()) == ({5, 7} if task == 0 else {4, 6})
        assert (columns >= 6).float().mean().item() == pytest.approx(lip_rate, abs=0.06)
    mix.reset(terrain, ids, ~no, no, evaluation=False, final_xy=torch.ones(n, 2) * 6, tracking_fraction=torch.zeros(n))
    assert c.attempts.tolist() == c.successes.tolist() == expected
    saved = mix.state_dict()
    mix.load_state_dict(saved)
    mix.reset(terrain, ids, ~no, no, evaluation=False, final_xy=torch.ones(n, 2) * 6, tracking_fraction=torch.zeros(n))
    assert c.attempts.tolist() == c.successes.tolist() == expected


def test_per_env_grades_final_displacement_only_and_preserves_other_directions(terrain_settings):
    # Exercise prior three-direction per-env snapshots as well as the signed route configuration below.
    terrain_settings["curriculum"].pop("crossing")
    terrain_settings["route"].pop("wz_range_rad_s")
    terrain_settings["route"].update(reverse_descent_share_of_stairs=0.05, vx_range_m_s=[1.5, 2.5])
    mix, terrain = setup_runtime(terrain_settings, 7)
    assert mix.per_env
    c = mix.stair_rows
    c.levels.fill_(2)
    ids = torch.arange(7)
    no = ids < 0
    mix.reset(terrain, ids, no, no, evaluation=False)
    mix.task_ids[:] = torch.tensor([0, 1, 2, 0, 1, 0, 2])
    mix.traverse[:] = True
    mix.traverse[4] = False
    mix.distance_passed[:] = True  # Already crossed, but final XY alone grades the row.
    valid = ~no
    valid[5] = False
    final = torch.tensor([[6.01, 0], [6.0, 0], [0.0, 0], [0.0, -6.1], [7.0, 0], [7.0, 0], [7.0, 0]])
    score = torch.tensor([0.0, 0.4, 0.39, 1.0, 1.0, 1.0, 1.0])
    # Permuted subset: no credit for a free episode, invalid reset or unfinished ID.
    with torch.inference_mode():
        mix.reset(
            terrain,
            torch.tensor([5, 2, 3, 1, 4, 0]),
            valid,
            valid,
            evaluation=False,
            final_xy=final,
            tracking_fraction=score,
        )
    expected = torch.full_like(c.levels, 2)
    expected[[0, 3], 0] = 3
    expected[2, 2] = 1
    torch.testing.assert_close(c.levels, expected)
    metrics = c.metrics()
    assert metrics["Curriculum/up_attempts"] == 2
    assert metrics["Curriculum/up_success_rate"] == 1
    assert metrics["Curriculum/down_neutral"] == 1
    assert "Curriculum/down_success_rate" not in metrics
    assert metrics["Curriculum/reverse_down_success_rate"] == 0
    assert metrics["Curriculum/up_level"].item() == pytest.approx(16 / 7)
    assert not c.metrics()["Curriculum/up_attempts"]


def test_per_env_top_replay_and_initial_distribution(terrain_settings):
    n = 12000
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(110)
        mix, _ = setup_runtime(terrain_settings, n)
        c = mix.stair_rows
        for direction in range(3):
            hist = c.levels[:, direction].bincount()
            assert len(hist) == 6 and (hist / n - 1 / 6).abs().max() < 0.02
        ids = torch.arange(n)
        tasks = ids % 3
        c.levels.zero_()
        c.update(ids, tasks, torch.zeros(n), torch.zeros(n))
        assert not c.levels.any()
        c.levels[:] = c.maximum - 1
        c.update(ids, tasks, torch.full((n,), 6.1), torch.zeros(n))
        torch.testing.assert_close(c.levels[ids, tasks], c.maximum[tasks])
        c.update(ids, tasks, torch.full((n,), 6.1), torch.zeros(n))
        for task, num_rows in enumerate((17, 9, 9)):
            current = c.levels[tasks == task, task]
            hist = current.bincount()
            assert len(hist) == num_rows and (hist / len(current) - 1 / num_rows).abs().max() < 0.02
            assert (c.levels[tasks != task, task] == num_rows - 2).all()


def test_per_env_real_reset_sampling_freeze_and_lip(terrain_settings):
    n = 18000
    mix, terrain = setup_runtime(terrain_settings, n)
    ids = torch.arange(n)
    no = ids < 0
    mix.stair_rows.levels[:] = torch.tensor([2, 6, 3])
    before = mix.stair_rows.levels.clone()
    mix.freeze_grading = True
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(42)
        mix.reset(terrain, ids, no, no, evaluation=False)
        mix.reset(terrain, ids, ~no, no, evaluation=False)
    task = mix.task_ids
    assert not (mix.task_ids == 2).any()
    assert "Curriculum/reverse_down_level" not in mix.stair_rows.metrics()
    for i, level in enumerate((2, 6)):
        mask = mix.traverse & (task == i)
        assert mask.any() and (terrain.terrain_levels[mask] == level).all()
        lip = terrain.terrain_types[mask] >= 6
        table = terrain_settings["stair_levels"]["up" if i == 0 else "down"]
        assert lip.float().mean() == pytest.approx(table[level]["lip_probability"], abs=0.04)
    mix.freeze_grading = False
    mix.reset(terrain, ids, ~no, no, evaluation=True)
    mask = mix.traverse
    torch.testing.assert_close(terrain.terrain_levels[mask], mix.stair_rows.maximum[mix.task_ids[mask]])
    mix.reset(terrain, ids, ~no, no, evaluation=False)
    torch.testing.assert_close(mix.stair_rows.levels, before)


def test_per_env_checkpoint_migration_and_resize(terrain_settings):
    mix, _ = setup_runtime(terrain_settings, 8096)
    mix.load_state_dict({"stair_rows": {"frontier": torch.tensor([9, 8, 6])}})
    c = mix.stair_rows
    assert (c.levels == torch.tensor([9, 8, 6])).all()
    mix.load_state_dict({"stair_rows": {"levels": torch.arange(8096) % 10}})
    assert c.levels[9].tolist() == [9, 8, 8]
    c.levels[15] = torch.tensor([14, 2, 6])
    saved = mix.state_dict()
    c.levels.zero_()
    mix.load_state_dict(saved)
    assert c.levels[15].tolist() == [14, 2, 6]
    large, _ = setup_runtime(terrain_settings, 8192)
    large.load_state_dict(saved)
    torch.testing.assert_close(large.stair_rows.levels, c.levels[torch.arange(8192) * 8096 // 8192])
    with pytest.raises(ValueError, match="int64"):
        c.load_state_dict({"levels": torch.ones(8096, 2, dtype=torch.long)})
    with pytest.raises(ValueError, match="configured rows"):
        c.load_state_dict({"frontier": torch.tensor([9, 9, 6])})
    with pytest.raises(ValueError, match="int64"):
        c.load_state_dict({"levels": torch.ones(8096, 3)})


def test_supported_crossing_is_latched_and_only_straight_failure_demotes(terrain_settings):
    mix, t = setup_runtime(terrain_settings, 11)
    ids = torch.arange(11)
    no = ids < 0
    mix.draw_weights.zero_()
    mix.draw_weights[len(mix.profile_names) + mix.profile_names.index("pyramid_up")] = 1
    mix.stair_rows.levels.fill_(3)
    mix.reset(t, ids, no, no, evaluation=False)
    mix.straight_min_vx[:] = torch.tensor([0, 0, 1.5, -1.5, 1.5, 1.5, 1.5, 1.5, 0, 0, 1.5])
    mix.down_gentle.zero_()
    mix.lip_replay[:] = (ids == 5) | (ids == 6)
    mix.lip_static[:] = ids == 5
    t.terrain_levels[:] = torch.where(mix.lip_replay, 7, 3)
    t.terrain_types[:] = torch.where(mix.lip_replay, 6, 4)
    center = t.env_origins.clone()
    exit_pos = center.clone()
    exit_pos[:, 0] = 5.3
    exit_pos[9, 0] = 6.2  # Airborne/distance-only overshoot cannot earn a promotion.
    contact = (ids == 0) | (ids == 2) | (ids == 5) | (ids == 7) | (ids == 8)
    wheels = contact[:, None].expand(-1, 2)
    mix.step(t, center, exit_pos, ids.float(), no, wheels)
    mix.step(t, exit_pos, center, ids.float(), no, wheels)
    assert mix.crossed.equal(contact)
    assert mix.distance_passed[9] and not mix.crossed[9]
    # 7 is invalid, 8 is still running. 3 is a failed straight attempt. 4 is neutral at the threshold.
    tracking = torch.zeros(11)
    tracking[4] = 0.4
    ended = ids != 7
    done = torch.tensor([6, 1, 3, 0, 5, 2, 4, 7, 9])
    with torch.inference_mode():
        mix.reset(t, done, ended, no, evaluation=False, final_xy=center[:, :2], tracking_fraction=tracking)
    assert mix.stair_rows.levels[:, 1].tolist() == [4, 3, 4, 2, 3, 3, 3, 3, 3, 3, 3]
    assert (mix.stair_rows.levels[:, [0, 2]] == 3).all()
    assert mix.crossed[8] and not mix.crossed[done].any()
    metrics = mix.stair_rows.metrics()
    assert metrics["StairPractice/down/random/attempts"] == 3
    assert metrics["StairPractice/down/random/completions"] == 1
    assert metrics["StairPractice/down/straight/completions"] == 1
    assert metrics["StairPractice/down/lip_replay/completion_rate"] == 0.5
    assert metrics["StairDetail/down/forward_straight/attempts"] == 2
    assert metrics["StairDetail/down/reverse_straight/attempts"] == 1
    assert metrics["StairDetail/down/lip_static/completions"] == 1
    assert metrics["StairDetail/down/lip_moving/completions"] == 0
    assert metrics["Curriculum/down_attempts"] == 3
    assert metrics["Curriculum/down_neutral"] == 3
    assert not any(key.startswith(("StairPractice/", "StairDetail/")) for key in mix.stair_rows.metrics())
    mix.reset(t, ids, ~no, no, evaluation=True)
    assert not mix.lip_replay.any() and not mix.straight_min_vx.any()
    assert not mix.lip_static.any() and not mix.down_gentle.any()
    assert not mix.assigned.any()


def test_descent_grades_gentle_like_random_and_excludes_all_replay_levels(terrain_settings):
    mix, t = setup_runtime(terrain_settings, 7)
    ids = torch.arange(7)
    no = ids < 0
    mix.draw_weights.zero_()
    mix.draw_weights[len(mix.profile_names) + mix.profile_names.index("pyramid_up")] = 1
    mix.stair_rows.levels.fill_(3)
    mix.reset(t, ids, no, no, evaluation=False)
    mix.straight_min_vx[:] = torch.tensor([1.5, -1.5, 0.0, 0.0, 1.5, 1.5, 1.5])
    mix.down_gentle[:] = (ids == 2) | (ids == 3)
    mix.lip_replay[:] = ids >= 4
    mix.lip_static[:] = ids == 4
    t.terrain_levels[:] = torch.tensor([3, 3, 3, 3, 3, 7, 8])
    mix.crossed[:] = (ids == 1) | (ids == 2) | (ids == 5)
    # Read the completed physical rows before the next allocation, including a replay at current level.
    mix.reset(t, ids.flip(0), ~no, no, evaluation=False, tracking_fraction=torch.zeros(7))
    assert mix.stair_rows.levels[:, 1].tolist() == [2, 4, 4, 3, 3, 3, 3]
    metrics = mix.stair_rows.metrics()
    assert metrics["Curriculum/down_attempts"] == 3
    assert metrics["Curriculum/down_neutral"] == 1
    assert metrics["StairPractice/down/gentle/attempts"] == 2
    assert metrics["StairPractice/down/gentle/completion_rate"] == 0.5
    assert metrics["StairPractice/down/lip_replay/attempts"] == 3
    assert "StairPractice/down/random/attempts" not in metrics
    for level in (3, 7, 8):
        assert metrics[f"StairDetail/down/lip_lv{level}/attempts"] == 1
        assert metrics[f"StairDetail/down/lip_lv{level}/completions"] == int(level == 7)


def test_gentle_ascent_tracks_separate_attempts_and_only_promotes(terrain_settings):
    mix, t = setup_runtime(terrain_settings, 4)
    ids = torch.arange(4)
    no = ids < 0
    mix.draw_weights.zero_()
    mix.draw_weights[len(mix.profile_names) + mix.profile_names.index("pyramid_down")] = 1
    mix.stair_rows.levels.fill_(3)
    mix.reset(t, ids, no, no, evaluation=False)
    mix.straight_min_vx[:] = torch.tensor([1.5, 0, 0, 0])
    mix.up_gentle[:] = (ids == 1) | (ids == 3)
    mix.birth_vx[:] = torch.tensor([1.5, 1.0, 0.3, 1.49])
    mix.crossed[:] = ids == 3
    mix.reset(t, ids.flip(0), ~no, no, evaluation=False, tracking_fraction=torch.zeros(4))
    assert mix.stair_rows.levels[:, 0].tolist() == [2, 3, 3, 4]
    metrics = mix.stair_rows.metrics()
    assert metrics["StairPractice/up/gentle/attempts"] == 2
    assert metrics["StairPractice/up/gentle/completion_rate"] == 0.5
    assert metrics["StairDetail/up/slow_start/attempts"] == 2
    assert metrics["StairDetail/up/slow_start/completions"] == 1
    assert metrics["StairDetail/up/fast_start/attempts"] == 1
    assert metrics["StairPractice/up/random/attempts"] == 1
    assert metrics["StairPractice/up/straight/attempts"] == 1


def test_previous_signed_config_keeps_distance_grading(terrain_settings):
    terrain_settings["curriculum"].pop("crossing")
    mix, t = setup_runtime(terrain_settings, 2)
    ids = torch.arange(2)
    no = ids < 0
    mix.draw_weights.zero_()
    mix.draw_weights[len(mix.profile_names) + mix.profile_names.index("pyramid_down")] = 1
    mix.stair_rows.levels.fill_(3)
    mix.reset(t, ids, no, no, evaluation=False)
    mix.crossed[1] = True
    mix.reset(
        t,
        ids,
        ~no,
        no,
        evaluation=False,
        final_xy=torch.tensor([[6.1, 0], [0.0, 0.0]]),
        tracking_fraction=torch.zeros(2),
    )
    assert mix.stair_rows.levels[:, 0].tolist() == [4, 2]


@pytest.mark.parametrize("signed", [True, False])
def test_previous_crossing_checkpoint_keeps_speed_floor_and_single_replay_level(tmp_path, signed):
    from shu_train.wheelleg.training import load_training

    config = Path(__file__).resolve().parents[1] / "config"
    policy = yaml.safe_load((config / "policies/p1/policy_meta.yaml").read_text(encoding="utf-8"))
    terrain = policy["stages"]["stairs"]["terrain"]
    crossing = dict(straight_share=0.30, min_speed_m_s=1.5, down_lip_share=0.10, down_lip_level=7)
    terrain["curriculum"]["crossing"] = crossing
    if signed:
        for row in terrain["stair_levels"]["up"]:
            row["vx_range_m_s"] = [-2.0, 2.0]
    else:
        crossing.update(up_straight_share=0.70, up_gentle_share=0.20, up_gentle_wz_max_rad_s=0.30)
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(policy), encoding="utf-8")
    cfg = load_training("p1-stairs", config / "robot.yaml", path)
    ids = torch.arange(1024)
    torch.manual_seed(25)
    mix, state = setup_runtime(cfg.stage["terrain"], len(ids))
    mix.reset(state, ids, ids < 0, ids < 0, evaluation=False)
    assert mix.up_gentle.any().item() == (not signed)
    assert not mix.down_gentle.any() and not mix.lip_static.any()
    assert mix.lip_replay.any() and (state.terrain_levels[mix.lip_replay] == 7).all()
    expected = {-1.5, 0.0, 1.5} if signed else {0.0, 1.5}
    assert set(mix.straight_min_vx[mix.traverse & (mix.task_ids == 0)].tolist()) == expected
