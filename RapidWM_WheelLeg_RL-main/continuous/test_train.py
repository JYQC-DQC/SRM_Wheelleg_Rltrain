from importlib import import_module

import pytest
import torch

from shu_train.world_model.j001 import OnlineCommands

train = import_module("RapidWM_WheelLeg_RL-main.continuous.train")
PATHS = dict(resume="D2/ckpt_iter_600.pt", log_dir="runs/new", demo_path="demo.pt")


def test_recipe_keeps_warm_start_contract_and_separates_optional_experiments():
    argv, extras = train.prepare(
        dict(PATHS, drive=True, lip=True, seconds=10, reward={"w_track_lin_sq": -0.95}, jump_early=1.2, wm_window=8)
    )
    assert argv[argv.index("--robot") + 1] == "shu_j001_1129"
    assert argv[argv.index("--wm_window") + 1] == "8"
    assert all(flag in argv for flag in ("--reset_schedule", "--stair_contact", "--online_goals", "--freeze_pi_norm"))
    assert extras["drive"] and extras["lip"] and extras["seconds"] == 10 and extras["jump_early"] == 1.2
    assert extras["reward"]["w_track_lin_sq"] == -0.95 and "--reward" not in argv
    argv, extras = train.prepare(dict(PATHS, demo_bc=0, demo_wm=0, focus=0))
    assert "--demo_path" not in argv and "--full_flight" not in argv
    assert argv[argv.index("--retain_actor") + 1] == "0.0"
    assert not extras["lip"] and not extras["drive"]


@pytest.mark.parametrize(
    "invalid",
    [
        dict(backend="cpu"),
        dict(demo_path=None),
        dict(online_goals=False),
        dict(horizon=0),
        dict(lr=float("nan")),
        dict(reward={"w_untracked": 1}),
        dict(reward={"sigma_height": 0}),
        dict(iterations=40, wm_only_iters=40),
        dict(rise_prob=0.4, stair_prob=0.6),
        dict(hist=7),
    ],
)
def test_bad_recipe_fails_before_gpu_setup(invalid):
    with pytest.raises(ValueError):
        train.prepare(dict(PATHS, **invalid))


def test_jump_adjustment_is_causal_differentiable_and_resets_between_clips():
    block = torch.zeros(180, 5)
    block[10:30, 4] = 0.5
    block[30:62, 4] = 1.0
    # A second short clip starts while the first press would still be in its landing phase.
    library = OnlineCommands(block, [90, 90])
    frames = torch.tensor([8, 33, 80, 91])
    rotation = torch.eye(3).expand(4, -1, -1)
    velocity = torch.tensor([[0.0, 0.0, 1.0]] * 4, requires_grad=True)
    angular = torch.tensor([[1.0, 0.0, 0.0]] * 4, requires_grad=True)
    delta = train.jump_shaping(library, frames, (None, rotation, velocity, angular), 1.0, 1.0)
    assert delta[0] == delta[-1] == 0
    assert delta[1] > 0 and delta[2] < 0
    dv, dw = torch.autograd.grad(delta.sum(), (velocity, angular))
    assert dv[1, 2] > 0 and dv[2, 2] < 0 and dw[2, 0] < 0
    assert not dv[[0, -1]].any() and not dw[[0, -1]].any()
