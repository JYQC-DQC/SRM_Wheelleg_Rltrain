"""Evaluate line segments between compatible EMA policies. No change to the robot or the scoring suites."""

import argparse
import json
import os
from pathlib import Path

import torch

from .bootstrap import ROOT, V5
from .evaluate import GUIDE_RULE, REPORTS, evaluate, read_report
from .selection import MAX_INCREASE, STATIC

# Both 63 and 66 started from 53. Try the two sides of the flat-accuracy / stair trade-off.
PAIRS = ((53, 66, 80), (63, 66, 75), (53, 66, 60), (63, 66, 90), (53, 66, 90), (53, 63, 45))
HOLD_PAIRS = tuple(("blend_53_66_90", 78, pct) for pct in (25, 15, 32, 10, 20)) + ((53, 78, 55),)


def interpolate(first: dict, second: dict, alpha: float) -> dict:
    if not 0 < alpha < 1 or first.keys() != second.keys():
        raise ValueError("Expected two compatible EMA actors and an interior point")
    result = {}
    for k, a in first.items():
        b = second[k]
        if a.shape != b.shape or a.dtype != b.dtype:
            raise ValueError("Mismatched actor tensor " + k)
        if k.startswith(("enc.", "dec.")) and k.endswith((".weight", ".bias")):
            result[k] = torch.lerp(a, b, alpha)
        elif torch.equal(a, b):
            result[k] = a.clone()
        else:
            raise ValueError("Mismatched normalization or mirror " + k)
    return result


def make(scores: dict, left: int | str, right: int, percent: int) -> tuple[str, Path]:
    left_key = f"trial_{left:06d}" if isinstance(left, int) else left
    paths = [scores[key]["path"] for key in (left_key, f"trial_{right:06d}")]
    name = f"blend_{left}_{right}_{percent}"
    path = ROOT / "blends" / name / "actor.pt"
    if path.is_file():
        return name, path
    path.parent.mkdir(parents=True, exist_ok=True)
    a, b = [torch.load(f, weights_only=False, map_location="cpu") for f in paths]
    if any(a[key] != b[key] for key in ("robot_cfg", "policy_meta")):
        raise ValueError("Incompatible robot or actor")
    actor = interpolate(a["pi_ema"], b["pi_ema"], percent / 100)
    # Keep the first parent's dynamics/critic only for fresh-schedule warm starts. No stale optimizer.
    data = {k: a[k] for k in ("robot_cfg", "policy_meta", "task_cfg", "wm", "critic")}
    data.update(
        iteration=0,
        pi=actor,
        pi_ema=actor,
        args=dict(ema_sources=paths, right_fraction=percent / 100, reset_schedule=True),
    )
    temp = path.with_suffix(".tmp")
    torch.save(data, temp)
    temp.replace(path)
    return name, path


def shortlist(name: str, ref: dict, champ: dict) -> list[str]:
    def read(k):
        path = ROOT / "blends" / name / "actor.pt"
        report = read_report(ROOT / REPORTS / name / f"{k}.json", path, k)
        if report is None:
            raise ValueError(f"Missing guide screen for {name}/{k}")
        return report

    metrics = read("metrics")["summary"]
    lips = [read(k)["summary"] for k in ("lip", "lip_extra")]
    static = {r["name"]: r["15s"] for r in read("idle")["scenarios"] if r["goal_mode"] == "constant"}
    drift = {
        k: static["flat_stand" if k == "nominal" else k]["peak_drift_m"]
        for k in STATIC
        if not static["flat_stand" if k == "nominal" else k]["fell"]
    }
    issues = []
    if metrics["forward_mae_m_s"] > min(ref["forward"], champ["forward"]) + MAX_INCREASE["forward"]:
        issues.append("forward")
    if sum(t["up_passed"] for t in lips) < max(ref["lip_up"], champ["lip_up"]):
        issues.append("lip_up")
    if len(drift) != 3 or max(drift.values()) > champ["drift_max"] or sum(drift.values()) / 3 > champ["drift_mean"]:
        issues.append("drift")
    print(
        name,
        "drift_cm",
        [round(v * 100, 2) for v in drift.values()],
        "forward",
        round(metrics["forward_mae_m_s"], 5),
        "lip_up",
        sum(t["up_passed"] for t in lips),
        "reject",
        issues,
        flush=True,
    )
    return issues


def run(pairs: tuple = PAIRS) -> None:
    if not os.environ.get("IR") or not V5.is_dir():
        raise SystemExit("Cloud workspace only")
    torch.set_num_threads(1)
    scores = json.loads((ROOT / "scores.json").read_text())
    board = json.loads((ROOT / "board.json").read_text())
    if board.get("guide_rule") != GUIDE_RULE or scores["D2"].get("guide_rule") != GUIDE_RULE:
        raise SystemExit("Wait for the guide-enabled reference and champion")
    champion = board["champion"]["metrics"]
    for pair in pairs:
        if (ROOT / "STOP").exists():
            break
        name, path = make(scores, *pair)
        marker = path.parent / "screen.json"
        if marker.exists():
            continue
        if evaluate({name: path}, ("metrics", "idle", "lip", "lip_extra"), jobs=4):
            continue
        issues = shortlist(name, scores["D2"]["metrics"], champion)
        if not issues and evaluate({name: path}, jobs=4):
            continue
        tmp = marker.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(guide_rule=GUIDE_RULE, rejected=issues, complete=not issues)))
        tmp.replace(marker)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hold78", action="store_true", help="Check the low-drift descendant of blend_53_66_90")
    run(HOLD_PAIRS if parser.parse_args().hold78 else PAIRS)
