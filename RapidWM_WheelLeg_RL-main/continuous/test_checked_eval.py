import json
import sys
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest

pkg = "RapidWM_WheelLeg_RL-main.continuous"
checked = import_module(pkg + ".checked_eval")
ev = import_module(pkg + ".evaluate")
judge = import_module(pkg + ".judge")
selection = import_module(pkg + ".selection")


def stats(n):
    return dict(cases=n, contact_cases=0, terminations=0, terminated_indices=[], max_counter_s=0, max_force_n=0)


def test_cli_installs_rule_before_original_online_entry(tmp_path, monkeypatch):
    output = tmp_path / "online.json"
    args = [*ev.TESTS["online"], "--ckpt", "actor.pt", "--out_json", str(output)]
    monkeypatch.setattr(sys, "argv", ["checked_eval", *args])
    sequence = []
    guide = SimpleNamespace(RULE="guide_v1", install=lambda: sequence.append("install"), summary=lambda: stats(28))
    monkeypatch.setattr(import_module(pkg), "guide", guide, raising=False)

    def run(name, run_name, alter_sys):
        assert sys.argv == args and name == ev.WM and run_name == "__main__" and alter_sys
        sequence.append("eval")
        output.write_text(json.dumps(dict(ckpt="actor.pt", scenarios=[{}] * 28)))

    monkeypatch.setattr(checked.runpy, "run_module", run)
    checked.main()
    assert sequence == ["install", "eval"]
    assert ev.read_report(output, Path("actor.pt"), "online")["guide_summary"] == stats(28)


def test_reuse_only_matching_guide_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(ev, "ROOT", tmp_path)
    monkeypatch.setattr(selection, "ROOT", tmp_path)
    old = tmp_path / "reports" / "D2" / "idle.json"
    old.parent.mkdir(parents=True)
    old.write_text('{"ckpt":"D2.pt"}')
    path = Path("D2.pt")
    out = tmp_path / ev.REPORTS / "D2" / "idle.json"
    calls = []

    def run(cmd, **kwargs):
        assert cmd[3:5] == [pkg + ".checked_eval", ev.TESTS["idle"][0]]
        calls.append(cmd)
        report = dict(ckpt=str(path), scenarios=[{}] * 11, guide_rule="guide_v1", guide_summary=stats(11))
        Path(cmd[-1]).write_text(json.dumps(report))

    monkeypatch.setattr(ev.subprocess, "run", run)
    ev.test_one("D2", path, "idle")
    ev.test_one("D2", path, "idle")
    assert len(calls) == 1 and old.read_text() == '{"ckpt":"D2.pt"}'
    data = json.loads(out.read_text())
    for invalid in (dict(guide_rule=None), dict(ckpt="C2.pt"), dict(guide_summary=stats(10)), dict(scenarios=[])):
        out.write_text(json.dumps(data | invalid))
        assert ev.read_report(out, path, "idle") is None
    with pytest.raises(ValueError, match="guide reports"):
        selection.measure("D2", path)


def test_reference_then_new_training_before_backfill(tmp_path, monkeypatch):
    monkeypatch.setattr(judge, "ROOT", tmp_path)
    for i in (4, 5):
        d = tmp_path / f"trial_{i}"
        d.mkdir()
        (d / "guide_rule").write_text("guide_v1\n")
    names = ["C2", "trial_6", "trial_4", "blend_old", "D2", "trial_5", "trial_7"]
    queue = sorted(names, key=lambda name: judge.priority(name, "blend_old"), reverse=True)
    assert queue == ["D2", "blend_old", "trial_5", "trial_4", "trial_7", "trial_6", "C2"]


def test_publish_requires_both_references_and_a_valid_winner(tmp_path, monkeypatch):
    monkeypatch.setattr(judge, "ROOT", tmp_path)
    file = tmp_path / "board.json"
    file.write_text('{"champion":{"name":"old"}}')
    rows = {"D2": dict(guide_rule="guide_v1")}
    with pytest.raises(ValueError):
        judge.publish(rows, "old")
    rows["old"] = dict(name="old", blocked=["required"])
    with pytest.raises(ValueError):
        judge.publish(rows, "old")
    rows["old"]["guide_rule"] = "guide_v1"
    monkeypatch.setattr(judge, "select", lambda data, prev: dict(champion=data[prev], weakest="lip"))
    assert judge.publish(rows, "old") is None
    assert file.read_text() == '{"champion":{"name":"old"}}' and not (tmp_path / "scores.json").exists()
    rows["old"]["blocked"] = []
    assert judge.publish(rows, "old") == "old"
    monkeypatch.setattr(judge, "write_json", lambda *_: pytest.fail("Repeated publication"))
    assert judge.publish(rows, "old") == "old"


def test_rough_and_grid_holdout_reports_and_separate_regression_gates(tmp_path):
    ckpt = Path("test.pt")
    report = tmp_path / "mixed.json"
    rows = [
        dict(terrain=k, row=i, vx_cmd_m_s=s, passed=True)
        for k in ("rough", "grid")
        for i in (0, 8, 16)
        for s in (-1.0, 1.0, -1.8, 1.8)
    ]
    data = dict(
        ckpt=str(ckpt),
        guide_rule=ev.GUIDE_RULE,
        guide_summary=stats(24),
        suite="mixed_holdout",
        seed=ev.MIXED_SEED,
        scenarios=rows,
        summary=dict(rough_passed=12, grid_passed=12),
    )
    report.write_text(json.dumps(data))
    assert ev.read_report(report, ckpt, "mixed") == data
    for change in (dict(seed=42), dict(scenarios=rows[:-1] + rows[:1]), dict(summary=dict(rough_passed=11))):
        report.write_text(json.dumps(data | change))
        assert ev.read_report(report, ckpt, "mixed") is None
    base = {k: 0.0 for k in selection.MAX_INCREASE | selection.MIN_GAIN}
    base.update(faults=0, online=25, rise=32, spin_min=11.88, beam=2, rough_passed=12, grid_passed=12, height_time=0.16)
    for key in ("rough_passed", "grid_passed"):
        worse = dict(base, **{key: 11})
        assert selection.regressions(worse, base) == [key]
        assert selection.scores(worse) == selection.scores(base)
