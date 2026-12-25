"""Scripted CPU transport through P1 callbacks, with the production stairs configuration."""

import pytest
import test_shu_runtime as transport
import torch
from test_shu_route_spawn import stairs_runtime

from shu_train.wheelleg.actor import VELOCITY_TARGET_SCALE
from shu_train.wheelleg.shu_mixed_diagnostics import ShuMixedDiagnostics
from shu_train.wheelleg.shu_terrain import MixedTerrainRuntime, mixed_columns
from shu_train.wheelleg.training import load_training

runtime = transport.runtime


def configured_stairs(runtime):
    env = stairs_runtime(runtime)
    root = transport.ROOT / "config"
    cfg = load_training("p1-stairs", root / "robot.yaml", root / "policies/p1/policy_meta.yaml")
    env.training.stage = cfg.stage
    env.training.settings["commands"] = cfg.settings["commands"]
    terrain = cfg.stage["terrain"]
    columns = mixed_columns(terrain)
    rows = terrain["rows"]
    env.cfg.terrain.terrain_generator.num_rows = rows
    env.terrain.terrain_levels = torch.zeros(env.num_envs, dtype=torch.long)
    origins = torch.zeros(rows, len(columns), 3)
    origins[:, :, 0] = (torch.arange(rows)[:, None] - rows // 2) * 12
    origins[:, :, 1] = (torch.arange(len(columns)) - len(columns) // 2) * 12
    env.terrain.terrain_origins = origins
    env.mixed_curriculum = MixedTerrainRuntime(terrain, env.num_envs, env.device)
    env.shu = runtime[1](env, None)
    env.commands = env.shu.commands
    env.mixed_up_columns = torch.tensor([name == "pyramid_down" for name, _, _ in columns])
    env.mixed_lip_columns = torch.tensor([lip for _, lip, _ in columns])
    env.mixed_diagnostics = ShuMixedDiagnostics(
        env.num_envs,
        env.device,
        wheels=env.contact_wheels,
        guides=env.shu.event.guides,
        body_count=len(env.contact.body_names),
        physics_dt=env.physics_dt,
        step_dt=env.step_dt,
        contact_force_n=env.shu.event.p["contact_force_n"],
        window_s=cfg.stage["stuck_window_s"],
        up_window_s=cfg.stage.get("up_stuck_window_s"),
        distance_m=cfg.stage["stuck_distance_m"],
        terrain=terrain,
        wheel_radius_m=env.training.shared["wheel_radius_m"],
        wheel_electrical_limit_nm=env.dynamics.wheel_electrical_limit_nm,
    )
    return env


def test_transport_real_commands_motor_contact_reward_reset_and_drain(runtime):
    env = configured_stairs(runtime)
    ids = torch.arange(env.num_envs)
    with torch.inference_mode():
        torch.manual_seed(431)
        env.mixed_curriculum.stair_rows.levels.zero_()  # Use a known single-step ascent for this transport test.
        env._reset_idx(ids)
        env._get_observations()
        up = env.mixed_curriculum.traverse & env.mixed_up_columns[env.terrain.terrain_types]
        assert up.any() and env.shu.flat_replay.any()
        assert 0 < env.commands.value[up, 0].min() <= env.commands.value[up, 0].max() <= 2.0
        assert env.commands.value[up, 2].abs().max() <= 4.0
        assert env.commands.height[up].min() >= 0.250 and env.commands.height[up].max() <= 0.300
        env.contact.data.net_forces_w[:, env.contact_wheels, 2] = 30.0
        # Pass the single stair and go back to the start after the distance latch.
        for x in (2.25, 3.0, 6.1, 0.0):
            env.robot.root[up, 0] = env.terrain.env_origins[up, 0] + x
            env.robot.refresh()
            env._pre_physics_step(torch.full((env.num_envs, 6), 20.0))
            for _ in range(transport.SUBSTEPS):
                env._sim_step_counter += 1
                env._apply_action()
            env.episode_length_buf += 1
            env._get_dones()
            reward = env._get_rewards()
            assert reward.isfinite().all()
            env._get_observations()
        assert env.mixed_curriculum.distance_passed[up].all()
        env.reset_time_outs[:] = True
        env._reset_idx(ids)
    assert (env.mixed_curriculum.stair_rows.levels[up, 0] == 1).all()
    metrics = env.mixed_curriculum.stair_rows.metrics()
    groups = ("straight", "gentle", "random")
    assert sum(metrics.get(f"StairPractice/up/{name}/completions", 0) for name in groups) == up.sum()
    log = env.mixed_diagnostics.take()
    assert log["Stairs/up/attempts"] == up.sum()
    assert log["Stairs/up/step_1_success_rate"] == 1
    assert log["Stairs/up/full_route_success_rate"] == 1
    assert log["Stairs/up/motor_clip_fraction"] > 0
    assert env.mixed_diagnostics.take() == {}


def test_ppo_uses_pre_action_encoder_estimate_and_flat_does_not_require_diagnostics(runtime):
    pytest.importorskip("rsl_rl.runners")
    from tensordict import TensorDict

    from shu_train.isaac.wheelleg_tasks.runner import VelocityActorCritic, VelocityPPO

    for env in (configured_stairs(runtime), transport.make_runtime(runtime, "p1-flat")):
        obs = TensorDict(transport.reset(env, 431), batch_size=[env.num_envs])
        policy = VelocityActorCritic(obs, {"policy": ["policy"], "critic": ["critic"]}, 6, policy=env.training.policy)
        algo = VelocityPPO(policy)
        algo.mixed_diagnostics = env.mixed_diagnostics
        with torch.inference_mode():
            expected = policy.encoder(obs["history"])[:, 0] / VELOCITY_TARGET_SCALE
            assert algo.act(obs).shape == (env.num_envs, 6)
        if env.mixed_diagnostics is not None:
            route = env.mixed_curriculum.traverse
            mae = (expected - obs["estimator_target"][:, 0]).abs()[route].mean()
            log = env.mixed_diagnostics.take()
            assert log["Encoder/stair_approach_samples"] == route.sum()
            assert log["Encoder/stair_approach_vx_mae_m_s"] == pytest.approx(mae.item())


def test_descent_groups_keep_speed_sign_and_row_bounds_until_first_resample_after_arrival(runtime):
    env = configured_stairs(runtime)
    mix = env.mixed_curriculum
    ids = torch.arange(env.num_envs)
    mix.draw_weights.zero_()
    mix.draw_weights[len(mix.profile_names) + mix.profile_names.index("pyramid_up")] = 1
    mix.stair_rows.levels.fill_(2)
    torch.manual_seed(185)
    env._reset_idx(ids.flip(0))
    env._get_observations()
    replay = mix.lip_replay.clone()
    static = mix.lip_static.clone()
    gentle = mix.down_gentle.clone()
    forward = (mix.straight_min_vx > 0) & ~replay
    reverse = mix.straight_min_vx < 0
    straight = mix.straight_min_vx != 0
    free = ~(straight | gentle)
    assert all(group.any() for group in (static, replay & ~static, forward, reverse, gentle, free))
    assert torch.equal((env.robot.root[:, 7:13] == 0).all(1), static)
    assert not env.robot.data.joint_vel.any()
    xy = env.robot.root[static, :2] - env.terrain.env_origins[static, :2]
    assert 0 < xy.abs().max() <= 1.0
    assert env.mixed_lip_columns[env.terrain.terrain_types[replay]].all()
    rows = env.terrain.terrain_levels
    assert set(rows[replay].tolist()) <= {3, 7, 8}
    assert (rows[~replay] == 2).all()
    levels = env.training.stage["terrain"]["stair_levels"]["down"]
    bounds = torch.tensor([level["height_range_m"] for level in levels])[rows]
    cmd = env.commands
    for _ in range(3):
        assert cmd.down_gentle.equal(gentle)
        assert cmd.value[:, 0].abs().max() <= 2.0
        assert (cmd.value[forward | replay | gentle, 0] >= 1.5).all()
        assert (cmd.value[reverse, 0] <= -1.5).all()
        assert cmd.wz_active.equal(~straight) and not cmd.value[straight, 2].any()
        assert 0 < cmd.value[gentle, 2].abs().max() <= 0.3
        assert cmd.value[free, 2].abs().max() <= 4.0
        assert ((cmd.height[:, 0] >= bounds[:, 0]) & (cmd.height[:, 0] <= bounds[:, 1])).all()
        assert (cmd.remaining == 500).all()
        old_vx, old_height = cmd.value[:, 0].clone(), cmd.height.clone()
        cmd.remaining.zero_()
        env._sim_step_counter += 5
        env.shu.observe_commands()
        assert not torch.equal(cmd.value[gentle, 0], old_vx[gentle])
        assert not torch.equal(cmd.height[replay], old_height[replay])
    previous = cmd.value.clone()
    mix.crossed.fill_(True)
    env._sim_step_counter += 5
    env.shu.observe_commands()
    torch.testing.assert_close(cmd.value, previous)
    cmd.remaining.zero_()
    env._sim_step_counter += 5
    env.shu.observe_commands()
    assert cmd.wz_active.all() and cmd.value[gentle, 2].abs().max() > 0.3
    assert not cmd.down_gentle.any() and mix.down_gentle.equal(gentle)
    assert mix.lip_replay.equal(replay) and mix.lip_static.equal(static)
    assert not (mix.stair_rows.levels != 2).any()
    for evaluation in (False, True):
        mix.freeze_grading = not evaluation
        env.cfg.evaluation = evaluation
        env._reset_idx(ids)
        env._get_observations()
        assert not (mix.down_gentle | mix.lip_replay | mix.lip_static).any()
        assert not mix.straight_min_vx.any()
        assert cmd.value[:, 0].min() < 0 < cmd.value[:, 0].max()
        assert cmd.value[:, 2].abs().max() > 0.3


def test_supported_exit_on_time_limit_counts_but_physical_failure_does_not(runtime):
    env = configured_stairs(runtime)
    mix = env.mixed_curriculum
    mix.draw_weights.zero_()
    mix.draw_weights[len(mix.profile_names) + mix.profile_names.index("pyramid_down")] = 1
    mix.stair_rows.levels.zero_()
    ids = torch.arange(env.num_envs)
    env._reset_idx(ids)
    env._get_observations()
    env.contact.data.net_forces_w[:, env.contact_wheels, 2] = 30.0
    env._sim_step_counter = round(env.training.settings["episode_length_s"] / env.physics_dt)
    env.robot.root[:, 0] = env.terrain.env_origins[:, 0] + 3.0
    env.robot.root[0, 3:7] = torch.tensor([0.0, 1.0, 0.0, 0.0])
    env.shu.event.fall_steps[0] = 100
    env.robot.refresh()
    terminated, timeout = env._get_dones()
    assert terminated[0] and not mix.crossed[0]
    assert timeout[1:].all() and mix.crossed[1:].all()
