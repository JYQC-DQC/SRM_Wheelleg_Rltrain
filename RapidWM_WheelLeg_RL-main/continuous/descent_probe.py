"""Probe approach speed and height on the fixed 21 cm lip. Excluded from acceptance scoring."""

import argparse
import json
from pathlib import Path

import torch

from . import lip


def cases() -> list[dict]:
    return [
        dict(row, vx_m_s=speed if row["direction"] == "down" else -speed, height_m=height)
        for row in lip._cases(False)
        if row["direction"] != "up"
        for speed in (1.0, 1.25, 1.5, 1.8, 2.0)
        for height in (0.18, 0.24, 0.30)
    ]


def evaluate(ckpt: Path) -> dict:
    routes = cases()
    stairs, ev = lip.stairs, lip.stair_eval
    original = stairs.COURSES, stairs.boxes, ev._cases
    try:
        stairs.COURSES, stairs.boxes = lip._PHYSICAL, lip._BOXES
        ev._cases = lambda *_: routes
        report = ev.evaluate(ckpt, stair_contact=True, extended=True)
    finally:
        stairs.COURSES, stairs.boxes, ev._cases = original
    groups = {}
    for r in report["scenarios"]:
        key = f"{r['direction']}_{r['vx_m_s']}_{r['height_m']}"
        g = groups.setdefault(key, dict(passed=0, cases=0, terminal=0, peak_passed_counter_s=0.0, gimbal=0))
        g["cases"] += 1
        g["passed"] += r["passed"]
        g["terminal"] += r["fell"]
        g["gimbal"] += int(r["gimbal_contact_s"] > 0)
        if r["passed"]:
            g["peak_passed_counter_s"] = max(g["peak_passed_counter_s"], r["peak_counter_s"])
    report.update(suite="descent_diagnostic", groups=groups)
    return report


if __name__ == "__main__":
    from . import guide

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    guide.install()
    result = evaluate(args.ckpt)
    result.update(guide_rule=guide.RULE, guide_summary=guide.summary())
    args.out_json.write_text(json.dumps(result, allow_nan=False))
    print("passed", result["summary"]["passed"], {k: v["passed"] for k, v in result["groups"].items() if v["passed"]})
