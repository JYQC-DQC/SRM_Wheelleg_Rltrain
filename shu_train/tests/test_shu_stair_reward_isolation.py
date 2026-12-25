"""Check the real stair reward adapter and its isolation from all other terrains."""

from math import exp, expm1, radians, sin
from pathlib import Path

import pytest
import torch
import yaml
from test_shu_rewards import _DT, inputs
from test_shu_stair_telemetry_runtime import configured_stairs, runtime  # noqa: F401

from shu_train.wheelleg.shu_rewards import AIR, CATCH, DRIVE, RELEASE, RISE, shu_reward_terms

POLICY = Path(__file__).parents[1] / "config/policies/p1/policy_meta.yaml"


def settings():
    return yaml.safe_load(POLICY.read_text(encoding="utf-8"))["stages"]["stairs"]["stair_rewards"]


def test_stair_velocity_and_yaw_rates_are_clipped_separately():
    s, p = inputs(8, dtype=torch.float32)
    phase = torch.full((8,), DRIVE)
    s["vx_active"].fill_(True)
    s["vx_cmd"][:] = torch.tensor([2.0, 2.0, -2.0, 2.0, 2.0, 2.0, 2.0, 2.0])
    s["velocity"] = s["velocity_w"].clone()
    s["velocity"][:, 0] = torch.tensor([1.5, 1.5, -1.5, 2.0, -2.0, 0.0, 0.0, 0.0])
    s["velocity_w"][:, 0] = 1.0  # separate horizontal vs body axes
    s["angular_velocity"][:, 2] = 0.2
    s["angular_velocity"][:, 1] = 1.0
    s["velocity"][:, 2] = 1.0
    s["gravity"][:, 0] = 0.1
    s["height_error"].fill_(0.1)
    s["stair_route"] = torch.tensor([1, 1, 1, 1, 1, 1, 0, 0], dtype=torch.bool)
    s["stair_ascent"] = torch.tensor([1, 0, 0, 1, 0, 1, 0, 0], dtype=torch.bool)
    nonflat = torch.tensor([1, 1, 1, 1, 1, 1, 1, 0], dtype=torch.bool)
    pyramid = torch.tensor([1, 1, 1, 1, 1, 0, 1, 0], dtype=torch.bool)
    args = (s, phase, p, _DT)
    base = shu_reward_terms(*args, terrain_masks=(nonflat, pyramid))
    diag = {}
    now = shu_reward_terms(*args, terrain_masks=(nonflat, pyramid), stair_rewards=settings(), diagnostics=diag)
    for k in base:
        torch.testing.assert_close(now[k][5:], base[k][5:], rtol=0, atol=0)
        if k not in {
            "orientation",
            "angular_xy",
            "vertical_velocity",
            "zero_yaw_error",
            "track_lin_vel",
            "lin_vel_error",
        }:
            torch.testing.assert_close(now[k], base[k], rtol=0, atol=0)
    for i in [0, 1, 2]:
        assert now["track_lin_vel"][i].item() == pytest.approx(1.3 * exp(-1) * _DT)
        assert now["lin_vel_error"][i].item() == pytest.approx(1.3 * expm1(-0.1) * _DT)
        assert now["zero_yaw_error"][i].item() == pytest.approx(expm1(-((0.2 / 0.3) ** 2)) * _DT)
    assert now["track_lin_vel"][3].item() == pytest.approx(_DT)
    assert now["lin_vel_error"][4].item() == pytest.approx(-_DT)
    assert diag["track_lin_vel"][-1][3] and diag["lin_vel_error"][-1][4]
    for k, expected in {
        "orientation": [-0.10, -0.15, -0.15],
        "angular_xy": [-0.035, -0.045, -0.045],
        "vertical_velocity": [-0.07, -0.09, -0.09],
    }.items():
        torch.testing.assert_close(now[k][:3], torch.tensor(expected) * _DT)
    s["gravity"][:, 0] = 0.8
    s["angular_velocity"][:, 1] = 10
    s["velocity"][:, 2] = 10
    large = shu_reward_terms(*args, terrain_masks=(nonflat, pyramid), stair_rewards=settings())
    for name in ("angular_xy", "vertical_velocity"):
        torch.testing.assert_close(large[name][:5], torch.full((5,), -_DT))


@pytest.mark.parametrize("ascent,k,cap", [(True, 10.0, 2.0), (False, 15.0, 2.5)])
def test_stair_pitch_extends_cost_through_65_degrees(ascent, k, cap):
    angles = torch.tensor([0, 10, 20, 30, 45, 55, 60, 65, 75], dtype=torch.float32)
    pitch = torch.cat((angles, -angles)).deg2rad()
    s, p = inputs(len(pitch), dtype=pitch.dtype)
    s["velocity"] = s["velocity_w"].clone()
    s["gravity"][:, 0], s["gravity"][:, 2] = pitch.sin(), -pitch.cos()
    route = torch.ones_like(pitch, dtype=torch.bool)
    s["stair_route"] = route
    s["stair_ascent"] = torch.full_like(route, ascent)
    args = s, torch.full_like(pitch, DRIVE), p, _DT
    weights = settings()
    diag = {}
    terms = shu_reward_terms(*args, terrain_masks=(route, route), stair_rewards=weights, diagnostics=diag)
    raw, clipped, active, saturated = diag["orientation"]
    expected = []
    for angle in angles.tolist():
        x = sin(radians(angle)) ** 2
        extra = (cap - 1) * max(x - 1 / k, 0) / (sin(radians(65)) ** 2 - 1 / k)
        expected.append(-min(k * x, 1) - extra)
    expected = torch.tensor(expected * 2)
    torch.testing.assert_close(raw, expected)
    torch.testing.assert_close(clipped, expected.clamp_min(-cap))
    torch.testing.assert_close(terms["orientation"], clipped * _DT)
    assert active.all() and saturated[len(angles) - 1] and not saturated[: len(angles) - 2].any()
    assert (clipped[: len(angles) - 1].diff() < 0).all()

    for key in ("pitch_clip_deg", "up_orientation_clip", "down_orientation_clip"):
        del weights[key]
    legacy = shu_reward_terms(*args, terrain_masks=(route, route), stair_rewards=weights)
    torch.testing.assert_close(legacy["orientation"], -(k * pitch.sin().square()).clamp_max(1) * _DT)
    for key in terms.keys() - {"orientation"}:
        torch.testing.assert_close(terms[key], legacy[key], rtol=0, atol=0)


def test_extended_pitch_only_applies_to_driving_stairs_and_preserves_roll_cap():
    phase = torch.tensor([DRIVE, DRIVE, DRIVE, DRIVE, DRIVE, DRIVE, AIR, CATCH, RISE, RELEASE])
    s, p = inputs(len(phase))
    s["velocity"] = s["velocity_w"].clone()
    s["stair_route"] = torch.ones_like(phase, dtype=torch.bool)
    s["stair_route"][4] = False  # Free driving on a pyramid.
    s["stair_ascent"] = torch.zeros_like(s["stair_route"])
    nonflat = torch.ones_like(s["stair_route"])
    nonflat[5] = False
    pyramid = nonflat.clone()
    pyramid[3] = False  # A stair route has driven onto another surface.
    pitch = torch.full((len(phase),), radians(55), dtype=torch.float64)
    pitch[0] = 0.0
    roll = torch.full_like(pitch, radians(45))
    roll[1] = 0.0
    s["gravity"] = torch.stack((pitch.sin(), -roll.sin() * pitch.cos(), -roll.cos() * pitch.cos()), dim=1)
    args = s, phase, p, _DT
    actual = shu_reward_terms(*args, terrain_masks=(nonflat, pyramid), stair_rewards=settings())["orientation"]
    baseline = shu_reward_terms(*args, terrain_masks=(nonflat, pyramid))["orientation"]
    assert actual[0].item() == pytest.approx(-_DT)
    assert actual[1].item() < -_DT
    torch.testing.assert_close(actual[2], actual[1])
    torch.testing.assert_close(actual[3:], baseline[3:], rtol=0, atol=0)


def test_training_adapter_keeps_free_terrain_and_flat_replay_identical(runtime):  # noqa: F811
    env = configured_stairs(runtime)
    mix = env.mixed_curriculum
    ids = torch.arange(env.num_envs)
    torch.manual_seed(431)
    env._reset_idx(ids)
    env._get_observations()
    route = mix.traverse.clone()
    up = route & env.mixed_up_columns[env.terrain.terrain_types]
    down = route & ~up
    assert up.any() and down.any() and (~route).any()
    state = env._measure()
    state["gravity"][:, 0] = 0.1
    state["gravity"][:, 1] = 0.0
    # Hold the test state fixed; replay exactly the same batch through both paths.
    live = env.shu.rewards(state)
    logs = env.shu.reward_log.take()
    for label, mask in (("up", up), ("down", down & ~mix.reverse_descent), ("reverse_down", mix.reverse_descent)):
        if mask.any():
            tag = f"Reward_Diagnostics/stairs/{label}/orientation/"
            assert logs[tag + "sample_count"] == int(mask.sum())
            assert logs[tag + "post_clip_mean"] == pytest.approx((live["orientation"][mask] / _DT).mean().item())
    # Switch to evaluation before comparing two distinct logging schemas.
    env.cfg.evaluation = True
    cfg = env.shu.stair_rewards
    env.shu.stair_rewards = None
    baseline = env.shu.rewards(state)
    for name in live:
        torch.testing.assert_close(live[name][~route], baseline[name][~route], rtol=0, atol=0)
    env.shu.stair_rewards = cfg
    for mask, mag in ((up, 10.0), (down, 15.0)):
        torch.testing.assert_close(
            live["orientation"][mask], torch.full_like(live["orientation"][mask], -mag * 0.01 * _DT)
        )
    # Assigned stair drivers have left their pyramid. Their new surface uses the old rules.
    env.robot.data.root_pos_w[route, 1] = env.terrain.terrain_origins[0, 1, 1]
    moved = env.shu.rewards(state)
    env.shu.stair_rewards = None
    unchanged = env.shu.rewards(state)
    for name in moved:
        torch.testing.assert_close(moved[name], unchanged[name], rtol=0, atol=0)


def test_per_env_stair_runner_atomic_resume_preserves_levels_and_optimizer(tmp_path, monkeypatch):
    pytest.importorskip("rsl_rl.runners")
    from unittest.mock import Mock

    from rsl_rl.runners import OnPolicyRunner
    from test_shu_velocity_ppo import make_runner, ppo_update

    from shu_train.wheelleg.config import load_policy
    from shu_train.wheelleg.shu_terrain import MixedTerrainRuntime

    terrain = yaml.safe_load(POLICY.read_text(encoding="utf-8"))["stages"]["stairs"]["terrain"]
    policy = load_policy(POLICY)
    runner = make_runner(policy, "p1-stairs")
    runner.log_dir = str(tmp_path)
    runner.writer = Mock()
    env = runner.env.unwrapped
    env.device = "cpu"
    env.mixed_curriculum = MixedTerrainRuntime(terrain, 4, "cpu")
    env.mixed_diagnostics = None
    env.iteration_raw_action_max = torch.tensor(0.0)
    env.iteration_numerical_terminations = torch.tensor(0)
    env.shu.log = env.shu.reward_log = Mock()
    env.shu.log.take.return_value = {}
    env.shu.flat = env.shu.drop = None
    monkeypatch.setattr(OnPolicyRunner, "log", lambda *args: None)
    assert ppo_update(runner)["encoder_velocity_mse"] > 0
    runner.current_learning_iteration = 123
    runner.log({"it": 123})
    assert not (tmp_path / "recovery.pt.tmp").exists()
    fresh = make_runner(policy, "p1-stairs")
    fresh.env.mixed_curriculum = MixedTerrainRuntime(terrain, 4, "cpu")
    fresh.load(str(tmp_path / "recovery.pt"))
    assert fresh.current_learning_iteration == 123 and fresh.alg.encoder_optimizer.state
    torch.testing.assert_close(fresh.env.mixed_curriculum.stair_rows.levels, env.mixed_curriculum.stair_rows.levels)

    # A failed write must leave the previous checkpoint loadable.
    def interrupted(path):
        Path(path).write_bytes(b"partial")
        raise OSError("test interruption")

    monkeypatch.setattr(runner, "save", interrupted)
    with pytest.raises(OSError, match="test interruption"):
        runner.log({"it": 124})
    assert torch.load(tmp_path / "recovery.pt", weights_only=True)["iter"] == 123


def test_height_error_affects_height_but_not_stair_speed_or_yaw():
    s, params = inputs(4, dtype=torch.float32)
    s["velocity"] = s["velocity_w"].clone()
    s["vx_active"].fill_(True)
    s["wz_active"].fill_(True)
    s["vx_cmd"].fill_(1.0)
    s["velocity_w"][:, 0] = 1.0
    s["velocity"][:, 0] = 1.0
    s["wz_cmd"].fill_(1.0)
    s["angular_velocity"][:, 2] = 1.0
    route = torch.tensor([True, True, True, False])
    s["stair_route"] = route
    s["stair_ascent"] = torch.tensor([True, False, False, False])

    def calc(err):
        s["height_error"].fill_(err)
        return shu_reward_terms(
            s, torch.full((4,), DRIVE), params, _DT, terrain_masks=(route, route), stair_rewards=settings()
        )

    nominal = calc(0.0)
    offset = calc(0.10)
    for term in ("track_lin_vel", "lin_vel_error", "track_ang_vel", "ang_vel_error"):
        torch.testing.assert_close(offset[term][route], nominal[term][route], rtol=0, atol=0)
    assert (nominal["track_height"] > offset["track_height"]).all()
    assert nominal["track_lin_vel"][3] > offset["track_lin_vel"][3]
    assert nominal["track_ang_vel"][3] > offset["track_ang_vel"][3]


@pytest.mark.parametrize("dtype", [torch.float32, torch.float64])
def test_mixed_v2_joint_costs_only_on_driving_stair_routes(dtype):
    s, params = inputs(8, dtype=dtype)
    phase = torch.tensor([DRIVE, DRIVE, DRIVE, DRIVE, DRIVE, CATCH, RISE, DRIVE])
    s["velocity"] = s["velocity_w"].clone()
    s["stair_route"] = torch.tensor([1, 1, 1, 0, 0, 1, 1, 1], dtype=torch.bool)
    s["stair_ascent"] = torch.tensor([1, 0, 1, 1, 0, 1, 0, 0], dtype=torch.bool)
    nonflat = torch.tensor([1, 1, 1, 1, 0, 1, 1, 1], dtype=torch.bool)
    pyramid = torch.tensor([1, 1, 0, 1, 0, 1, 1, 1], dtype=torch.bool)
    s["joint_vel"][:] = torch.tensor([2.0, -3.0, 10.0, 4.0, -5.0, -12.0])
    s["previous_joint_vel"].fill_(1.0)
    s["action"][:] = torch.tensor([1.0, 2.0, -0.25, -1.0, -2.0, 0.5])
    s["previous_action"][:] = torch.tensor([0.25, 0.0, 0.25, 0.25, 0.0, 0.25])
    s["previous_previous_action"].fill_(0.5)
    s["torque"].fill_(2.0)
    # 8^2 * .03 saturates the original cost. The v2 cost must be .64 before clipping.
    s["action"][7] = torch.tensor([8.0, -0.5, 4.0, 0.0, -0.5, 2.0])
    s["joint_vel"][7] = 1.0
    s["joint_vel"][7, 2] = 26.0
    args = s, phase, params, _DT
    weights = settings()
    keys = ("leg_joint_vel", "joint_acc", "action_smoothness_leg", "action_smoothness_wheel")
    legacy = {k: v for k, v in weights.items() if k not in keys}
    baseline = shu_reward_terms(*args, terrain_masks=(nonflat, pyramid), stair_rewards=legacy)
    diag = {}
    result = shu_reward_terms(*args, terrain_masks=(nonflat, pyramid), stair_rewards=weights, diagnostics=diag)
    rows = torch.tensor([0, 1, 7])
    other = torch.tensor([2, 3, 4, 5, 6])
    for k, v in result.items():
        torch.testing.assert_close(v[other], baseline[k][other], rtol=0, atol=0)
        if k not in keys:
            torch.testing.assert_close(v, baseline[k], rtol=0, atol=0)
    qd = s["joint_vel"][rows]
    a, old, older = [s[k][rows] for k in ("action", "previous_action", "previous_previous_action")]
    smooth = a - 2 * old + older
    expected = {
        "leg_joint_vel": 2e-5 * (qd[:, :2].square().sum(1) + qd[:, 3:5].square().sum(1)),
        "joint_acc": 1e-7 * ((s["previous_joint_vel"][rows] - qd) / _DT).square().sum(1),
        "action_rate": 0.01 * (a - old).square().sum(1),
        "action_smoothness_leg": 0.01 * (smooth[:, :2].square().sum(1) + smooth[:, 3:5].square().sum(1)),
        "action_smoothness_wheel": torch.zeros(3, dtype=dtype),
        "joint_torque": 1e-4 * s["torque"][rows].square().sum(1),
    }
    for k, cost in expected.items():
        torch.testing.assert_close(diag[k][0][rows], -cost)
        torch.testing.assert_close(result[k][rows], -cost.clamp_max(1) * _DT)
    assert result["joint_acc"][7].item() == pytest.approx(-0.625 * _DT)
    assert result["action_smoothness_leg"][7].item() == pytest.approx(-0.64 * _DT)
    assert baseline["action_smoothness_wheel"][rows].lt(0).all()
    assert baseline["joint_acc"][7].item() == pytest.approx(-_DT)
