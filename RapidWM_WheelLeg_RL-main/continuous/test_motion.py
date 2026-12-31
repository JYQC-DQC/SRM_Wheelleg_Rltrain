from importlib import import_module
from types import SimpleNamespace

import pytest
import torch

root = "RapidWM_WheelLeg_RL-main.continuous."
feedback = import_module(root + "feedback")
fit = import_module(root + "reverse_fit")
moving = import_module(root + "moving_rise")


def test_moving_release_changes_no_stair_or_jump_clips():
    samples = torch.zeros(64080, 5)
    samples[:80, 4] = 1
    samples[-64000:].view(64, 1000, 5)[:, 501:701, 0] = 2.1
    data = SimpleNamespace(cmd=samples, device=samples.device, names=["stair0"] + [f"release{i}" for i in range(64)])
    moving.set_commands(data, 287)
    assert torch.equal(samples[:80, 4], torch.ones(80))
    rows = samples[-64000:].view(16, 4, 1000, 5)
    assert not rows[:6, :, :, 0].any()
    assert (rows[6::2, :, :360, 0] > 0).all()
    assert (rows[7::2, :, :360, 0] < 0).all()
    assert not rows[:, :, 360:430, 0].any()
    assert not rows[:, :, 785:, :3].any()
    assert not rows[:, :, :, 4].any()
    assert (rows[6:, :, 0, 0] * rows[6:, :, 450, 0] < 0).all()
    data.names[-1] = "bogus"
    with pytest.raises(ValueError, match="64 J001"):
        moving.set_commands(data, 287)


def test_causal_history_alignment_and_no_teacher_in_controller():
    x = torch.arange(66).reshape(1, 3, 22)
    h = fit.histories(x)
    assert h.shape == (1, 3, 8, 22)
    assert torch.equal(h[0, 2, :6], x[0, 0].expand(6, -1))
    assert torch.equal(h[0, 2, -2:], x[0, 1:])
    g = torch.zeros(3, 25)
    g[:, 0] = torch.tensor([-1.25, 0.0, 1.25])
    g[:, 3] = 0.275
    h = torch.zeros(3, 8, 22)
    b = torch.zeros(3, 6)
    features = feedback.slip_context(h, g, b)
    assert features.shape == (3, 120)
    controls = torch.tensor([1.0, 0.93, 0.38])
    assert feedback.reverse_gain(h, g, controls).flatten().tolist() == [1, 0, 0]
    h[0, :, :4] = 1.45
    assert not feedback.reverse_gain(h, g, controls).any()
    h.zero_()
    g[:, 4] = 0.5
    assert not feedback.reverse_gain(h, g, controls).any()


def test_architecture_loads_original_weights_and_all_feedback_variants():
    kwargs = dict(obs_dim=22, goal_dim=25, act_dim=6, hist=8, **feedback.reference.SETTINGS["h7"])
    core = feedback.network.Policy(**kwargs)
    legacy = feedback.FeedbackPolicy(**kwargs)
    legacy.load_state_dict(core.state_dict())
    o = torch.randn(3, 8, 22) * 0.04
    goal = torch.zeros(3, 25)
    goal[:, 3::5] = 0.23
    assert torch.equal(core(o, goal), legacy(o, goal))
    for flags in [
        dict(feedback=True),
        dict(feedback=True, terrain_head=True),
        dict(feedback=True, terrain_head=True, slip=True),
    ]:
        adapter = feedback.FeedbackPolicy(**kwargs, **flags)
        with torch.no_grad():
            adapter.load_state_dict(dict(adapter.state_dict(), **core.state_dict()))
            assert torch.equal(adapter(o, goal), legacy(o, goal))
            assert torch.equal(adapter(o.flatten(1), goal), adapter(o, goal))
            assert all("teacher" not in k for k in adapter.state_dict())
