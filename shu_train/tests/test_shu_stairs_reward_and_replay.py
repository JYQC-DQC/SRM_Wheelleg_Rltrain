"""Exercise the stair-only reward switches, command clocks and frozen-actor replay."""

import json

import test_shu_runtime as transport
import torch
from test_shu_rewards import _DT, inputs
from test_shu_stair_telemetry_runtime import configured_stairs

from shu_train.isaac.scripts.fit_flat_encoder import fit_large
from shu_train.wheelleg.actor import DeployedPolicy, policy_contract
from shu_train.wheelleg.shu_rewards import DRIVE, shu_reward_terms
from shu_train.wheelleg.training import load_training

runtime = transport.runtime


def test_guide_relief_does_not_discount_leg_chassis_or_flat():
    s, p = inputs(5)
    s["velocity"] = s["velocity_w"].clone()
    s["leg_or_guide_contact"][:] = True
    s["leg_contact"] = torch.tensor([False, True, False, False, False])
    s["other_undesired_contact"][2] = True
    s["leg_or_guide_contact"][4] = False
    mask = torch.tensor([True, True, True, False, True])
    result = shu_reward_terms(s, torch.full((5,), DRIVE), p, _DT, terrain_masks=(mask, mask), guide_contact_scale=0.5)
    torch.testing.assert_close(
        result["undesired_contact"], s["velocity"].new_tensor([-1.0, -2.0, -2.0, -2.0, 0.0]) * _DT
    )


def test_stall_window_and_latched_pass(runtime):
    env = configured_stairs(runtime)
    torch.manual_seed(431)
    ids = torch.arange(env.num_envs)
    env._reset_idx(ids)
    env._get_observations()
    mix = env.mixed_curriculum
    assert mix.traverse.any() and (~mix.traverse).any()
    env.contact.data.net_forces_w[:, env.contact_wheels, 2] = 30.0
    env._get_dones()
    env.previous_position.copy_(env.robot.data.root_pos_w)
    env.commands.value[mix.traverse, 0] = 1.0
    for _ in range(99):
        env._get_rewards()
    assert not env.reward_sums["stuck"].any()
    env._get_rewards()
    up = mix.traverse & (mix.task_ids == 0)
    down = mix.traverse & ~up
    assert up.any() and down.any()
    cost = -0.5 * env.step_dt
    torch.testing.assert_close(env.reward_sums["stuck"], cost * mix.traverse.float())
    for _ in range(2):
        env._get_rewards()
    expected = cost * 3 * mix.traverse.float()
    torch.testing.assert_close(env.reward_sums["stuck"], expected)
    # First three ticks already paid. The fourth settles 50% extra on all four, for ascent only.
    env.state["normal_time_limit"].fill_(True)
    env._get_rewards()
    expected = cost * (4 * down.float() + 6 * up.float())
    torch.testing.assert_close(env.reward_sums["stuck"], expected)
    mix.distance_passed.copy_(mix.traverse)
    env._get_rewards()
    torch.testing.assert_close(env.reward_sums["stuck"], expected)


def test_stair_resampling_uses_current_row_and_one_clock(runtime):
    env = configured_stairs(runtime)
    mix = env.mixed_curriculum
    mix.stair_rows.levels[:] = torch.tensor([16, 8, 8])
    torch.manual_seed(431)
    env._reset_idx(torch.arange(env.num_envs))
    env._get_observations()
    c = env.commands
    ids = mix.traverse.nonzero().flatten()
    assert len(ids) and not c.upstairs[ids].any()
    assert env.training.settings["commands"]["linear_slew_m_s2"] == "step"
    assert (c.height_remaining[ids] == 500).all()
    old = c.height[ids].clone()
    old_motion = c.value[ids].clone()
    c.remaining[ids] = 0
    env._sim_step_counter += 5
    env.shu.observe_commands()
    assert (c.height[ids] != old).any()
    assert (c.remaining[ids] == 500).all()
    assert (c.height_remaining[ids] == 500).all()
    assert not c.value[ids, 1].any()
    straight = mix.straight_min_vx[ids] != 0
    assert straight.any() and (~straight).any()
    assert (c.value[ids[~straight], 2] != old_motion[~straight, 2]).all()
    assert c.wz_active[ids].equal(~straight)
    assert not c.value[ids[straight], 2].any()
    assert (c.value[ids[straight], 0].abs() >= mix.straight_min_vx[ids[straight]].abs()).all()
    assert (old_motion[straight, 0] * c.value[ids[straight], 0] > 0).all()
    assert (c.value[ids, 0] != old_motion[:, 0]).all()
    assert c.value[ids, 2].abs().max() <= 4
    torch.testing.assert_close(c.value[ids], c.target[ids])
    for i in ids:
        name = "up" if mix.task_ids[i] == 0 else "down"
        row = env.training.stage["terrain"]["stair_levels"][name][env.terrain.terrain_levels[i]]
        assert row["vx_range_m_s"][0] <= c.value[i, 0] <= row["vx_range_m_s"][1]
        assert row["height_range_m"][0] <= c.height[i, 0] <= row["height_range_m"][1]
        assert not mix.reverse_descent[i]
    # Arrival releases the constraint only on the next motion boundary, never the cohort label.
    mix.crossed[ids] = True
    c.remaining[ids] = 0
    env._sim_step_counter += 5
    env.shu.observe_commands()
    assert c.wz_active[ids].all() and (c.value[ids, 2] != 0).all()
    assert (mix.straight_min_vx[ids] != 0).equal(straight)


def test_ascent_commands_stay_forward_through_resampling_release_and_evaluation(runtime):
    env = configured_stairs(runtime)
    mix, c = env.mixed_curriculum, env.commands
    mix.draw_weights.zero_()
    mix.draw_weights[len(mix.profile_names) + mix.profile_names.index("pyramid_down")] = 1
    ids = torch.arange(env.num_envs)
    torch.manual_seed(431)
    env._reset_idx(ids)
    env._get_observations()
    straight = mix.straight_min_vx != 0
    gentle = mix.up_gentle.clone()
    free = ~(straight | gentle)
    assert straight.any() and gentle.any() and free.any()
    initial = c.value[:, 0].clone()
    for _ in range(3):
        assert (c.value[:, 0] > 0).all() and c.value[:, 0].max() <= 2
        assert c.value[~free, 0].min() >= 1.0
        assert (c.value[straight, 0] < 1.5).any() and (c.value[gentle, 0] < 1.5).any()
        assert not c.value[straight, 2].any() and c.wz_active.equal(~straight)
        assert 0 < c.value[gentle, 2].abs().max() <= 0.3
        assert c.up_gentle.equal(gentle)
        old = c.value.clone()
        c.remaining.zero_()
        env._sim_step_counter += 5
        env.shu.observe_commands()
        assert (c.value[:, 0] != old[:, 0]).all() and (c.value[gentle, 2] != old[gentle, 2]).all()
        torch.testing.assert_close(mix.birth_vx, initial)
    mix.crossed.fill_(True)
    old = c.value.clone()
    env._sim_step_counter += 5
    env.shu.observe_commands()
    assert c.value.equal(old)
    c.remaining.zero_()
    env._sim_step_counter += 5
    env.shu.observe_commands()
    assert (c.value[:, 0] > 0).all() and c.value[gentle, 2].abs().max() > 0.3
    assert not c.up_gentle.any() and mix.up_gentle.equal(gentle)
    for evaluation in (False, True):
        mix.freeze_grading = not evaluation
        env.cfg.evaluation = evaluation
        env._reset_idx(ids)
        env._get_observations()
        assert not mix.up_gentle.any() and not mix.straight_min_vx.any()
        assert (c.value[:, 0] > 0).all() and c.value[:, 2].abs().max() > 0.3


def test_stair_encoder_supervised_replay_keeps_actor(tmp_path):
    root = transport.ROOT / "config"
    cfg = load_training("p1-stairs", root / "robot.yaml", root / "policies/p1/policy_meta.yaml")
    torch.manual_seed(5101)
    net = DeployedPolicy(cfg.policy).requires_grad_(False)
    infos = {
        "observation_contract": {"task": cfg.task, "policy": policy_contract(cfg.policy)},
        "encoder_velocity_scale": 2,
        "mixed_curriculum": {"stair_rows": {"frontier": torch.tensor([5, 2, 1])}},
    }
    hist = torch.zeros(8192, 1, 130, dtype=torch.float16)
    labels = torch.zeros(8192, 1, 3)
    hist[::2, 0, 1] = 1
    labels[::2, 0, 0], labels[1::2, 0, 0] = 0.03, -0.03
    orig = torch.get_num_threads()
    try:
        torch.set_num_threads(1)
        fit_large(
            hist,
            labels,
            net,
            {"infos": infos, "model_state_dict": net.state_dict()},
            cfg,
            tmp_path,
            tmp_path / "model_42.pt",
            0,
        )
    finally:
        torch.set_num_threads(orig)
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["frontier"] == [5, 2, 1] and report["splits"] == [7168, 512, 512]
    assert report["selected"] > 0 and len(report["epochs"]) == 48
    result = torch.load(tmp_path / "model_42_encoder_isaac.pt", weights_only=True)
    assert result["infos"]["observation_contract"]["task"] == "p1-stairs"
    for key, weights in net.actor.state_dict().items():
        assert torch.equal(result["model_state_dict"]["actor." + key], weights)


def test_random_initial_twist_stairs_only_and_no_random_twist_in_evaluation(runtime):
    env = configured_stairs(runtime)
    ids = torch.arange(env.num_envs)
    torch.manual_seed(132)
    for evaluation in (False, True):
        env.cfg.evaluation = evaluation
        samples = []
        for _ in range(6):
            env._reset_idx(ids)
            stairs = env.mixed_curriculum.traverse
            nonflat_free = ~stairs & ~env.shu.flat_replay
            assert not env.robot.root[nonflat_free, 7:13].any()
            assert not env.robot.data.joint_vel[stairs].any()
            samples.append(env.robot.root[stairs, 7:13].clone())
        twist = torch.cat(samples)
        assert twist.shape[0] > 30
        if evaluation:
            assert not twist.any()
        else:
            assert twist.abs().max() <= 0.5
            assert (twist.amin(0) < -0.2).all() and (twist.amax(0) > 0.2).all()


def test_adaptive_stall_thresholds_and_reversal(runtime):
    env = configured_stairs(runtime)
    mix = env.mixed_curriculum
    mix.draw_weights.zero_()
    mix.draw_weights[len(mix.profile_names) + mix.profile_names.index("pyramid_down")] = 1
    ids = torch.arange(env.num_envs)
    env._reset_idx(ids)
    env._get_observations()
    env._get_dones()
    diag = env.mixed_diagnostics
    assert diag.upstairs.all()
    env.state["yaw"].zero_()
    env.previous_position.copy_(env.robot.data.root_pos_w)
    vx = env.commands.value[:, 0]
    vx.fill_(1.0)
    vx[:10] = torch.tensor([0.099, -0.099, 0.1, -0.1, 0.15, -0.15, 0.2, -0.2, 1.0, -1.0])
    # At, below, or above the adaptive threshold for a 1 s window.
    dx = torch.tensor([0.0, 0.0, 0.025, -0.024, 0.0375, -0.037, 0.05, -0.049, 0.051, -0.05])
    env.previous_position[:10, 0] = env.robot.data.root_pos_w[:10, 0]
    env.robot.data.root_pos_w[:10, 0] = dx
    env.previous_position[:10, 0] = 0
    for _ in range(99):
        env._get_rewards()
    assert not diag.stuck_now.any()
    env._get_rewards()
    assert diag.stuck_now[:10].tolist() == [False, False, False, True, False, True, False, True, False, False]
    assert diag.stuck_steps[10:].eq(1).all()
    # Reverse and enter exemption at the last tick: neither pays a timeout surcharge.
    vx[10:13] = torch.tensor([-1.0, 0.04, 1.5])
    env.state["normal_time_limit"].fill_(True)
    env._get_rewards()
    cost = -0.5 * env.step_dt
    torch.testing.assert_close(env.reward_sums["stuck"][10:13], cost * torch.tensor([1.0, 1.0, 3.0]))
    assert diag.stuck_steps[10:13].tolist() == [0, 0, 2]
    assert diag.ever_stuck[10:13].all()
    env.state["normal_time_limit"].zero_()
    vx[11] = 1.0
    for _ in range(98):
        env._get_rewards()
    assert not diag.stuck_now[10:12].any()
    env._get_rewards()
    assert diag.stuck_steps[10:12].tolist() == [1, 0]
    env._get_rewards()
    assert diag.stuck_steps[10:12].tolist() == [2, 1]
