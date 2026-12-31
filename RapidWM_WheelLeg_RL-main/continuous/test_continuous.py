import json
from importlib import import_module
from pathlib import Path

import pytest

module = "RapidWM_WheelLeg_RL-main.continuous"
selection = import_module(module + ".selection")
search = import_module(module + ".search")
train = import_module(module + ".train")
worker = import_module(module + ".worker")
probe = import_module(module + ".descent_probe")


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
        faults=0, online=25, rise=32, spin_min=11.9, stairs_down=9, lip_up=6, beam=1, stand_jump=0.34, moving_jump=0.41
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
