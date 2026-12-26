import json
import shutil
from pathlib import Path

import numpy as np
import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("mujoco")

from shu_train.tools.mj_scut_map import select_spawn  # noqa: E402
from shu_train.tools.mj_scut_play import ADD, DECIMAL, DIVIDE, ENTER, KP, SUBTRACT, CoursePlayer  # noqa: E402
from shu_train.wheelleg.actor import DeployedPolicy, policy_contract  # noqa: E402
from shu_train.wheelleg.config import load_policy  # noqa: E402
from shu_train.wheelleg.direct_asset import MODEL_1129  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(params=[("robot.yaml", "shu_1127_direct_j001"), ("robot_1129_fixed_gimbal.yaml", MODEL_1129)])
def player(request, tmp_path):
    robot_file, model_id = request.param
    params = tmp_path / "params"
    params.mkdir()
    shutil.copyfile(ROOT / "config" / robot_file, params / "robot.yaml")
    shutil.copyfile(ROOT / "config/policies/p1/policy_meta.yaml", params / "policy_meta.yaml")
    policy = load_policy(params / "policy_meta.yaml")
    contract = policy_contract(policy)
    (params / "run.json").write_text(
        json.dumps(
            dict(
                task="p1-flat",
                asset_model_id=model_id,
                obs_version=4,
                control_hz=500,
                policy_hz=100,
                policy_contract=contract,
            )
        )
    )
    checkpoint = tmp_path / "model_0.pt"
    torch.save(
        dict(
            model_state_dict=DeployedPolicy(policy).state_dict(),
            infos={"observation_contract": {"policy": contract, "task": "p1-flat"}},
        ),
        checkpoint,
    )
    return CoursePlayer(checkpoint, params, None, "down_two", 8, False, "course", 0.25, 11)


def test_course_keypad_tiles_command_bounds_and_pause(player):
    x, y, ground = select_spawn("down_two", 8)
    np.testing.assert_allclose(player.data.qpos[:3], [x, y, player.birth_q[2] + ground])
    for _ in range(40):
        player.key(KP["8"])
        player.key(KP["6"])
        player.key(KP["9"])
    assert player.cmd[0, 0].item() == pytest.approx(player.bounds["vx_range_m_s"][1])
    assert player.cmd[0, 2].item() == pytest.approx(player.bounds["wz_range_rad_s"][0])
    assert player.height == player.bounds["height_range_m"][1]
    player.key(DIVIDE)
    player.step()
    assert player.data.time == 0
    player.key(DIVIDE)
    player.step()
    assert player.data.time == pytest.approx(0.01)
    player.key(ENTER)
    assert player.data.xmat[player.base, 0] == pytest.approx(-1.0)
    assert player.data.time == 0 and torch.count_nonzero(player.cmd) == 0
    player.key(ADD)
    assert player.profile != "down_two" and player.row == 8
    player.key(SUBTRACT)
    assert player.profile == "down_two"
    player.key(KP["1"])
    assert not player.tracking
    for _ in range(4):
        player.key(KP["7"])
    assert player.slow == 0


def test_air_modes_preserve_platform_height_and_refill_history(player):
    player.controls = "air"
    player.step()
    player.key(ADD)
    assert player.spawn_height == pytest.approx(0.30)
    xy = player.data.qpos[:2].copy()
    floor = select_spawn(player.profile, player.row)[2]
    player.key(ENTER)
    np.testing.assert_allclose(player.data.qpos[:2], xy)
    assert player.data.qpos[2] == pytest.approx(floor + player.birth_q[2] + 0.30)
    assert np.count_nonzero(player.data.qvel) == 0
    assert player.history.fresh.item() and torch.count_nonzero(player.previous) == 0
    player.step()
    frames = player.history.frames[0]
    torch.testing.assert_close(frames, frames[0:1].expand_as(frames))
    player.key(KP["0"])
    assert np.linalg.norm(player.data.qvel[player.joint_v]) > 0
    assert np.linalg.norm(player.plant.frame_state()["gravity"][:2]) > 0
    assert player.data.qpos[2] > floor + 0.30
    player.key(DECIMAL)
    assert player.data.qpos[2] == pytest.approx(floor + player.birth_q[2])
    assert np.count_nonzero(player.data.qvel) == 0
    player.step()
    assert not player.data.warning.number.any()


def test_training_player_switches_all_columns_and_resets_on_lower_plane(player):
    ck = player.checkpoint
    course = CoursePlayer(ck, ck.parent / "params", None, None, None, False, "course", 0.25, 42, True)
    assert (course.profile, course.row) == ("flat", 8)
    assert course.model.vis.headlight.ambient.min() >= 0.4
    assert course.model.nlight >= 1
    course.command("calibration")
    assert course.paused and course.row == 0
    assert 0 < course.data.qpos[course.root_q + 2] < 0.3
    course.row = 16
    course.command("tile")
    visited = set()
    for _ in range(len(course.profiles)):
        visited.add(course.profile)
        assert course.row in course.valid_rows(course.profile)
        if course.profile == "flat_replay":
            z = course.data.qpos[course.root_q + 2]
            course.command("ground")
            assert course.data.qpos[course.root_q + 2] == pytest.approx(z)
            assert z < -31
        course.step()
        assert course.data.time == pytest.approx(0.01)
        course.key(ADD)
    assert visited == set(course.profiles)
    assert course.profile == "flat"
