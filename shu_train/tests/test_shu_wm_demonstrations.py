from importlib import import_module
from pathlib import Path
from shutil import copyfile

import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("mujoco")
demo = import_module("shu_train.world_model.demonstrations")
actor = import_module("shu_train.wheelleg.actor")


@torch.inference_mode()
def test_p1_teacher_reorders_measurements_and_actions_and_preserves_its_history(tmp_path):
    config = Path(__file__).resolve().parents[1] / "config"
    params = tmp_path / "params"
    params.mkdir()
    copyfile(config / "robot.yaml", params / "robot.yaml")
    copyfile(config / "policies/p1/policy_meta.yaml", params / "policy_meta.yaml")
    policy = demo.load_policy(params / "policy_meta.yaml")
    deployed = actor.DeployedPolicy(policy).eval()
    contract = dict(task="p1-stairs", policy=actor.policy_contract(policy))
    path = tmp_path / "teacher.pt"
    torch.save(dict(model_state_dict=deployed.state_dict(), infos=dict(observation_contract=contract)), path)
    teacher = demo.Teacher(path, 1)
    obs = torch.zeros(1, 22)
    obs[0, 4:10] = torch.tensor([1.0, 2.0, 4.0, 5.0, 3.0, 6.0])
    obs[0, 10:16] = torch.tensor([0.0, 0.0, 2.0, 0.0, 0.0, -1.0])
    goal = torch.tensor([[1.6, 0, 0, 0.30, 0]]).repeat(1, 5)
    frame = torch.tensor(
        [[4.8, 0, 0, 1.5, 0, 0, 1, 0, 0, -1, 0, 0, 0, 0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0, 0, 0, 0, 0, 0]]
    )
    expected = deployed(torch.cat((frame, torch.zeros(1, 1)), dim=1), frame.repeat(1, 5))
    action = teacher(obs, goal)
    torch.testing.assert_close(teacher.history.flat(), frame.repeat(1, 5))
    torch.testing.assert_close(action, expected[:, [0, 1, 3, 4, 2, 5]])
    teacher(obs, goal)
    torch.testing.assert_close(teacher.history.flat()[:, -6:], expected)
    goal[:, 4] = 1
    with pytest.raises(ValueError):
        teacher(obs, goal)


def test_no_cross_episode_or_stale_action_targets():
    a = torch.randn(3, 6, 6)
    s = torch.randn(3, 6, 89)
    prev = a[:, :-1].clone()
    episode = dict(
        s=s[:, :-1], s1=s[:, 1:], a=a[:, 1:], a_prev=prev, obs=torch.cat((torch.zeros(3, 5, 16), prev), dim=-1)
    )
    demo._validate(episode)
    with pytest.raises(ValueError, match="state"):
        demo._validate(dict(episode, s1=episode["s1"].roll(1, 1)))
    with pytest.raises(ValueError, match="actions"):
        demo._validate(dict(episode, a=episode["a"].roll(1, 1)))


def test_demo_approaches_do_not_copy_screening_or_holdout():
    def keys(rows):
        return {(r["course"], r["spawn"], r["vx_m_s"], r["height_m"]) for r in rows}

    examples = keys(demo._cases())
    assert len(examples) == 6 * len(demo.stairs.COURSES)
    extended = keys(demo._cases(high=True))
    assert len(extended) == 84 and examples < extended
    examples = extended
    approaches = keys(demo.stair_eval._approaches())
    assert len(approaches) == 30 and approaches.isdisjoint(examples)
    assert all(approaches.isdisjoint(keys(demo.stair_eval._cases(h, False))) for h in (True, False))
    for holdout in (False, True):
        assert examples.isdisjoint(keys(demo.stair_eval._cases(holdout, False)))
