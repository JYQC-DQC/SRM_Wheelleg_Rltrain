import json
from importlib import import_module
from pathlib import Path

import pytest
import torch

module = "RapidWM_WheelLeg_RL-main.continuous"
selection = import_module(module + ".selection")
search = import_module(module + ".search")
train = import_module(module + ".train")
worker = import_module(module + ".worker")
probe = import_module(module + ".descent_probe")
adapt = import_module(module + ".adapt")
retention = import_module(module + ".retention")


def test_disjoint_trials_and_valid_search():
    assert sum(selection.WEIGHTS.values()) == 100
    seen = set()
    families = set()
    for i in range(3, 120):
        family, parent = worker.choose(i, {})
        families.add(family)
        cfg = search.recipe(i, parent, family)
        assert cfg == search.recipe(i, parent, family)
        assert cfg["log_dir"] not in seen and cfg["stop_clips"] <= 50
        seen.add(cfg["log_dir"])
        args, opts = train.prepare(json.loads(json.dumps(cfg)))
        assert opts["lip"] and opts["drive"] and "--stair_contact" in args
    assert families == set(search.FAMILIES)


def test_selection_rejects_loss_of_a_skill_despite_better_scalar_score():
    x = {k: 0.0 for k in selection.MAX_INCREASE | selection.MIN_GAIN}
    x.update(
        faults=0,
        online=25,
        rise=32,
        spin_min=11.9,
        stairs_down=9,
        lip_up=6,
        beam=1,
        stand_jump=0.34,
        moving_jump=0.41,
        height_time=0.3,
    )

    def row(name, **overrides):
        m = x | overrides
        parts = selection.scores(m)
        return dict(
            name=name, metrics=m, path=name, parts=parts, total=sum(parts[k] * v for k, v in selection.WEIGHTS.items())
        )

    old = row("D2")
    assert not selection.regressions(x, x)
    for loss in (
        dict(spin_min=11.5),
        dict(rise=31),
        dict(stairs_down=8),
        dict(faults=1),
        dict(lip_up=5),
        dict(brake=0.04),
    ):
        bad = row("new", beam=3, **loss)
        assert bad["total"] > old["total"]
        assert selection.select({"D2": old, "new": bad}, "D2")["champion"] == old
    gain = row("gain", lip_down=1)
    assert selection.select({"D2": old, "gain": gain}, "D2")["champion"] == gain


def test_lower_drift_beats_fast_height_change_but_not_loss_of_tracking():
    x = {k: 0.0 for k in selection.MAX_INCREASE | selection.MIN_GAIN}
    x.update(faults=0, online=25, rise=32, spin_min=11.9, beam=1, low=0.10, nominal=0.06, high=0.08, height_time=0.1)
    slow = dict(x, height_time=5.0, height_misses=1)

    def total(m):
        return sum(selection.WEIGHTS[k] * v for k, v in selection.scores(m).items())

    assert 0 < total(x) - total(slow) <= 0.5
    assert not selection.regressions(slow, x)
    better = dict(slow, low=0.09, nominal=0.05, high=0.07)
    assert total(better) > total(x) and not selection.regressions(better, x)
    assert "height" in selection.regressions(dict(better, height=0.002), x)
    assert "drift_max" in selection.regressions(dict(x, low=0.106, nominal=0.02), x)
    assert "drift_mean" in selection.regressions(dict(x, low=0.095, nominal=0.068), x)


def test_descent_probe_has_matching_entry_geometry_and_keeps_sign():
    cases = probe.cases()
    assert len(cases) == 90
    for r in cases:
        assert r["course"] == "shu_21_lip" and r["exit_x_m"] == pytest.approx(-0.1)
        assert (r["vx_m_s"] < 0) == (r["direction"] == "reverse")
    for d in ("down", "reverse"):
        assert len({r["spawn"] for r in cases if r["direction"] == d}) == 3


def test_snapshot_matches_source_when_local_policy_config_exists():
    import yaml

    policies = Path(__file__).resolve().parents[2] / "shu_train/config/policies"
    if not (policies / "p1/policy_meta.yaml").exists():
        pytest.skip("Cloud uses the compact command snapshot")

    def load(name):
        return yaml.safe_load((policies / name / "policy_meta.yaml").read_text(encoding="utf8"))

    actual = json.loads(Path(__file__).with_name("drive_commands.json").read_text(encoding="utf8"))
    p1, p2 = load("p1"), load("p2")
    for k, data in [
        ("p1", p1["training"]["commands"]),
        ("spin", p2["stages"]["spin"]),
        ("commands", p2["training"]["commands"]),
    ]:
        assert actual[k] == {j: data[j] for j in actual[k]}


def test_replay_keeps_uniform_slice_and_both_world_x_directions():
    state = torch.zeros(10, 13)
    state[5:8, 1] = 102
    state[5:8, 0] = 2
    state[5:8, 7] = torch.tensor([-1.5, 1.0, -1.5])
    selected = adapt.both_directions(state, 7, 3, flight=True)
    assert selected[:4].tolist() == [0, 1, 2, 3] and set(selected[4:].tolist()) == {5, 6, 7}
    clips = adapt.descent_commands(adapt.stairs.commands(12))
    up, down, reverse = clips.chunk(3)
    assert (up[:, :, 0] >= 1).all() and (down[:, :, 0] >= 0).all() and (reverse[:, :, 0] <= 0).all()
    assert (down[2::6, :, 0] == 1.5).all() and (reverse[2::6, :, 0] == -1.5).all()


def test_descent_edge_band_preserves_braking_yaw_and_nominal_commands():
    raw = adapt.stairs.commands(12)
    base = adapt.descent_commands(raw.clone()).view(3, 24, -1, 5)
    extra = adapt.descent_commands(raw.clone(), edge_band=True).view_as(base)
    assert torch.equal(base[0], extra[0])
    assert torch.equal(base[..., [1, 2, 4]], extra[..., [1, 2, 4]])
    keep = torch.arange(24) % 6 != 3
    assert torch.equal(base[:, keep], extra[:, keep])
    assert torch.equal(base[:, ::4], extra[:, ::4])
    assert torch.equal(base[:, 2::6], extra[:, 2::6])
    assert (extra[1, 3, :, 0] == 1.0).all() and (extra[1, 3, :, 3] == 0.30).all()
    assert (extra[2, 3, :, 0] == -2.0).all() and (extra[2, 3, :, 3] == 0.24).all()
    assert (extra[1:, 3::6, :, 3] >= 0.24).all() and (extra[1:, 3::6, :, 3] <= 0.30).all()


def test_crouch_duration_mixture_keeps_total_length_and_native_examples():
    cmd = adapt.reference.command
    original = cmd.inject_jump_pulse
    lengths = set()
    try:
        adapt.install_crouch(31, 8)
        for _ in range(40):
            pulse = torch.zeros(60, 5)
            assert cmd.inject_jump_pulse(pulse, 0, 0.22, 0.71) == 45
            lengths.add(int((pulse[:, 4] == 0.5).sum()))
            assert (pulse[:, 4] == 1).sum() == 16
    finally:
        cmd.inject_jump_pulse = original
    assert lengths == {8, 9, 10}


def test_retention_masks_only_existing_stair_skills_and_current_jump():
    commands = import_module("shu_train.world_model.j001").OnlineCommands
    n = retention.stairs.PER_DIRECTION
    clips = torch.zeros(3 * n + 2, 120, 5)
    clips[0, 10:30, 4] = 0.5
    cmd = commands(clips.flatten(0, 1), [120] * len(clips))
    cmd.stair_start = 1
    frames = cmd.clip_start[[0, 0, 1, 1 + n, 1 + 2 * n, 1 + n, 1 + 2 * n, 1 + 3 * n]] + 20
    frames[1] += 80
    pos = torch.zeros(len(frames), 3)
    pos[2:5, 1] = retention._LIP.y
    pos[5:7, 1] = retention._LIP.y - 5
    stair, jump = retention.masks(cmd, frames, pos)
    assert stair.tolist() == [False, False, True, False, False, True, True, False]
    assert jump.tolist() == [True, False, False, False, False, False, False, False]
    action = torch.ones(len(frames), 6, requires_grad=True)
    baseline = torch.zeros_like(action)
    assert retention.penalty(action, baseline, stair & jump).item() == 0
    retention.penalty(action, baseline, stair).backward()
    assert torch.equal(action.grad.abs().sum(-1) > 0, stair)


def test_regularized_search_preserves_control_groups():
    for index in (31, 32, 33, 34):
        cfg = search.recipe(index, Path("actor.pt"), "lip")
        _, opts = train.prepare(cfg)
        assert (opts["retain_skills"] > 0) == (index in (32, 33))
        if opts["retain_skills"]:
            assert cfg["lr"] * cfg["pi_lr_mult"] < 0.00002


def test_descent_demonstrations_exclude_all_fixed_and_secondary_entries():
    examples = import_module(module + ".descent_demo")
    reserved = {r["spawn"][0] for holdout in (False, True) for r in examples.lip._cases(holdout)}
    rows = [r for group in examples.GROUPS for r in examples.cases(group)]
    assert len(rows) == len({(r["spawn"], r["vx_m_s"], r["height_m"]) for r in rows}) == 144
    assert reserved.isdisjoint(r["spawn"][0] for r in rows)
    assert all(r["course"] == "shu_21_lip" and (r["direction"] == "down") == (r["vx_m_s"] > 0) for r in rows)


def test_guided_lip_recipe_needs_published_data_and_preserves_odd_controls(tmp_path, monkeypatch):
    path = tmp_path / "mixed.pt"
    for mod in (worker, search):
        monkeypatch.setattr(mod, "MIXED_DEMOS", path)
    base = worker.BASELINES["D2"]
    assert search.recipe(48, base, "lip")["demo_path"] != str(path)
    path.touch()
    board = dict(weakest="hold", champion=dict(metrics=dict(lip_down=0, lip_reverse=0)))
    assert worker.choose(48, board) == ("lip", base)
    cfg = search.recipe(48, base, "lip")
    _, flags = train.prepare(cfg)
    assert flags["descent"] and cfg["demo_path"] == str(path) and cfg["demo_wm"] > 0 and cfg["demo_bc"] > 0
    assert search.recipe(59, base, "lip")["demo_path"] != str(path)
    assert search.recipe(48, base, "jump")["demo_path"] != str(path)
