import json
from importlib import import_module
from pathlib import Path

import pytest
import torch

module = "RapidWM_WheelLeg_RL-main.continuous"
hold = import_module(module + ".hold")
train = import_module(module + ".train")
search = import_module(module + ".search")
worker = import_module(module + ".worker")


def test_static_slots_and_neutral_mask_exclude_other_tasks():
    n = 96
    clips = torch.ones(n, 1600, 5)
    names = [f"aio{i:03}" for i in range(n)]
    lib = hold.reference.command.CommandLib(clips.flatten(0, 1), [1600] * n, names=names)
    hold.add_holds(lib, 16, 91, (0.1302, 0.3148))
    assert (clips[4] == 1).all()
    assert (clips[::6] == 1).all()
    assert torch.allclose(clips[[10, 16, 22], 0, 3], torch.tensor([0.16, 0.2225, 0.28]))
    assert (clips[10:82:6, :, 3].std(dim=1) == 0).all()
    heights = clips[28:82:6, 0, 3].clone()
    bins = ((heights - 0.16) * (9 / 0.12)).floor().long()
    assert torch.equal(bins.sort().values, torch.arange(9))
    hold.add_holds(lib, 16, 91, (0.1302, 0.3148))
    assert torch.equal(heights, clips[28:82:6, 0, 3])
    clips[10, 200:203, 0] = 1
    clips[10, 500:, 3] = 0.25
    clips[10, 700, 2] = 2
    clips[10, 900, 4] = 0.5
    lib.names[16] = "stair16"
    lib.names[22] = "release0"
    mask = hold.hold_frames(lib).view(n, 1600)
    assert not mask[16].any() and not mask[22].any()
    assert not mask[10, :100].any() and mask[10, 100:200].all()
    assert not mask[10, 200:302].any() and mask[10, 303:500].all()
    assert not mask[10, 500:600].any() and mask[10, 600:700].all()
    assert not mask[10, 700:800].any() and not mask[10, 900:1000].any()


def test_drift_cost_targets_centimetre_per_second_creep_in_both_directions():
    v = torch.tensor([[0.0, 0.0, 2.0], [0.01, -0.01, 0.0], [-0.01, 0.01, 1.0]], requires_grad=True)
    c = hold.slow_drift(v)
    assert c[0] == 0 and c[1] == c[2] and 0 < c[1] < 1
    c.sum().backward()
    assert v.grad[1, 0] > 0 and v.grad[1, 1] < 0
    assert torch.equal(v.grad[1], -v.grad[2]) and not v.grad[:, 2].any()


def test_hold_schedule_uses_incumbent_and_alternates_static_teacher(tmp_path):
    path = tmp_path / "specialist.pt"
    path.touch()
    board = dict(rubric="idle_priority_v2", champion=dict(path="accepted.pt"), weakest="lip")
    for i in (63, 66, 70):
        family, parent = worker.choose(i, board)
        assert family == "hold" and parent == Path("accepted.pt")
        cfg = search.recipe(i, parent, family)
        search.hold_recipe(cfg, i, path)
        _, opts = train.prepare(cfg)
        assert 30 <= cfg["stop_clips"] <= 36 and opts["drift_weight"] > 0
        assert bool(opts["hold_teacher"]) == bool(opts["hold_bc"]) == (i != 70)
    with pytest.raises(ValueError, match="hold teacher"):
        train.prepare(dict(cfg, hold_teacher=str(path), hold_bc=0.0))


def test_nine_height_teacher_uses_complete_stable_runs_only(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ROOT", tmp_path)
    board = {"explore": {"hold": "standard.pt"}}
    scores = {}
    for name, drift in (("reliable", 0.06), ("outlier", 0.02), ("fell", 0.01), ("missing", 0.01), ("wrong", 0.01)):
        path = tmp_path / (name + ".pt")
        path.touch()
        scores[name] = dict(path=str(path), blocked=["forward"])
        rows = [
            {
                "height_m": 0.16 + i * 0.01,
                "15": dict(failed=False, peak_m=drift, height_error_m=0.001),
                "30": dict(failed=False, peak_m=drift * 2, height_error_m=0.002),
            }
            for i in range(9)
        ]
        if name == "outlier":
            rows[4]["15"]["peak_m"] = 0.16
        if name == "fell":
            rows[3]["30"] = dict(failed=True)
        if name == "missing":
            rows.pop()
        if name == "wrong":
            rows[1]["15"]["height_error_m"] = 0.03
        (tmp_path / f"hold30_{name}.json").write_text(json.dumps(dict(ckpt=str(path), scenarios=rows)))
    (tmp_path / "scores.json").write_text(json.dumps(scores))
    assert worker.hold_teacher(82, board) == tmp_path / "reliable.pt"
    assert worker.hold_teacher(90, board) == Path("standard.pt")
    scores["reliable"]["blocked"].append("required")
    (tmp_path / "scores.json").write_text(json.dumps(scores))
    assert worker.hold_teacher(82, board) == tmp_path / "outlier.pt"
