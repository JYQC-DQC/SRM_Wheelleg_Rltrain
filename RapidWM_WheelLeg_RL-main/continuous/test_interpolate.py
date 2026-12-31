import json
from importlib import import_module

import pytest
import torch

mix = import_module("RapidWM_WheelLeg_RL-main.continuous.interpolate")
judge = import_module("RapidWM_WheelLeg_RL-main.continuous.judge")


def test_only_actor_layers_are_interpolated():
    left = {
        "enc.0.bias": torch.tensor([2.0]),
        "dec.0.weight": torch.tensor([[4.0]]),
        "obs_norm.mean": torch.zeros(1),
        "m_obs_perm": torch.tensor([1, 0]),
    }
    right = {**left, "enc.0.bias": torch.tensor([6.0]), "dec.0.weight": torch.tensor([[0.0]])}
    out = mix.interpolate(left, right, 0.25)
    assert out["enc.0.bias"].item() == 3 and out["dec.0.weight"].item() == 3
    assert torch.equal(out["m_obs_perm"], left["m_obs_perm"]) and left["enc.0.bias"].item() == 2
    for key in ("obs_norm.mean", "m_obs_perm"):
        with pytest.raises(ValueError, match="normalization or mirror"):
            mix.interpolate(left, {**right, key: right[key] + 1}, 0.5)


def test_partial_screens_never_enter_official_ranking(tmp_path, monkeypatch):
    monkeypatch.setattr(judge, "ROOT", tmp_path)
    base = tmp_path / "blends" / "blend_51_62_80"
    base.mkdir(parents=True)
    path = base / "actor.pt"
    path.touch()
    assert base.name not in judge.checkpoints()
    marker = base / "screen.json"
    marker.write_text(json.dumps({"complete": False}))
    assert base.name not in judge.checkpoints()
    marker.write_text(json.dumps({"complete": True}))
    assert judge.checkpoints()[base.name] == path


def test_ranked_blend_and_its_descendant_produce_one_actor(tmp_path, monkeypatch):
    monkeypatch.setattr(mix, "ROOT", tmp_path)
    scores = {}
    for key, value in (("blend_53_66_90", 0.0), ("trial_000078", 4.0)):
        path = tmp_path / (key + ".pt")
        scores[key] = dict(path=str(path))
        actor = {"dec.0.weight": torch.tensor([[value]]), "obs_norm.mean": torch.zeros(1)}
        torch.save(dict(robot_cfg={}, policy_meta={}, task_cfg={}, wm={}, critic={}, pi_ema=actor), path)
    name, path = mix.make(scores, "blend_53_66_90", 78, 25)
    assert name == "blend_blend_53_66_90_78_25"
    data = torch.load(path, map_location="cpu", weights_only=True)
    assert data["pi_ema"]["dec.0.weight"].item() == 1.0
    assert data["args"]["ema_sources"] == [v["path"] for v in scores.values()]
    assert len(set(mix.HOLD_PAIRS)) == 6
