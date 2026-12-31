import json
from importlib import import_module

import pytest

p = import_module("RapidWM_WheelLeg_RL-main.continuous.practical")


def test_drift_cost_accepts_slow_small_travel_but_detects_tremor_and_creep():
    h = dict(
        peak_cm=1.5,
        peak_cm_max=3.0,
        span_cm_max=3.1,
        angular_change_deg_s_max=0.05,
        angular_rms_deg_s_max=0.8,
        z_std_mm_max=0.3,
        height_err_cm_max=0.8,
    )
    assert p.comfort(h) == p.comfort(dict(h, peak_cm_max=4.0, span_cm_max=3.8, path_cm=19))
    assert p.comfort(dict(h, angular_change_deg_s_max=2.0)) < p.comfort(h)
    assert p.comfort(dict(h, peak_cm_max=12.0, peak_cm=6.0)) < p.comfort(h)
    assert sum(p.GRADE.values()) == 100


def test_isolated_and_fragmented_windows_cannot_outscore_a_contiguous_common_interval():
    full = dict(robust_span=40, perfect_span=25, mean_passed_span=42.0)
    broken = dict(robust_span=15, perfect_span=5, mean_passed_span=42.0)
    assert p.timing_score(full, 50) > p.timing_score(broken, 50)
    assert p.segment([[105, 105], [112, 112]]) == p.segment([]) == 0
    assert p.segment([[96, 129], [135, 138]]) == 33


def test_incomplete_or_mismatched_window_report_cannot_replace_recommendation(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "PROBE", tmp_path)
    path = tmp_path / "beam_ctrl_example_onnx_confirm_99_2.5_cm_99_108_3.json"
    actor = tmp_path / "actor.pt"
    doc = dict(
        name="ctrl_example",
        ckpt=str(actor),
        guide_rule=p.guide.RULE,
        mode="onnx",
        profile="confirm",
        speed=2.5,
        beam_top_m=0.30,
        beam_bottom_m=0.28,
        seed=99,
        rows=[],
    )
    path.write_text(json.dumps(doc))
    config = (2.5, "confirm", 99, "cm", 99, 108, 3)
    with pytest.raises(ValueError, match="Incomplete beam grid"):
        p.window("ctrl_example", actor, config)
    with pytest.raises(ValueError, match="Different controller"):
        p.window("ctrl_example", tmp_path / "other.pt", config)
    doc["mode"] = "torch"
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="Unexpected deployed"):
        p.window("ctrl_example", actor, config)


def test_only_qualified_controller_gets_the_middle_as_player_default(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "PROBE", tmp_path)

    def row(name):
        eligible = name == "ctrl_ok"
        return dict(
            name=name,
            path=str(tmp_path / name / "policy.onnx"),
            parts={k: (0.50 if eligible else 0.85) for k in p.GRADE},
            flags=[] if eligible else ["motion_failure"],
            total=55.0 if eligible else 92.0,
            windows={"nominal": dict(file="measured.json", all_pass=[[91, 113]], middle=102)},
        )

    monkeypatch.setattr(p, "evaluate", row)
    for name in ["ctrl_ok", "ctrl_specialist"]:
        (tmp_path / name).mkdir()
    p.publish(["ctrl_ok", "ctrl_specialist"])
    report = p.read(tmp_path / "practical.json")
    assert report["recommended"] == "ctrl_ok"
    assert report["specialists"]["tunnel"] == "ctrl_specialist"
    assert not (tmp_path / "ctrl_specialist" / "tunnel_eval.json").exists()
    assert p.read(tmp_path / "ctrl_ok" / "tunnel_eval.json")["passed_press_s"][0] == 1.02
    p.publish(["ctrl_specialist"])
    assert p.read(tmp_path / "practical.json")["recommended"] == "ctrl_ok"
