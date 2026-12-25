"""Evaluate the same 12 forward descent cases on one checkpoint or a series. JSON on stdout."""

import argparse
import json
from itertools import product
from pathlib import Path

import torch
import yaml

from shu_train.tools.mj_stair_eval import trial


def evaluate(checkpoint: Path, xml: Path | None) -> dict:
    params = checkpoint.parent / "params"
    meta = yaml.safe_load((params / "policy_meta.yaml").read_text(encoding="utf-8"))
    robot = yaml.safe_load((params / "robot.yaml").read_text(encoding="utf-8"))["training"]
    terrain = meta["stages"]["stairs"]["terrain"]
    row = terrain["stair_levels"]["down"][7]
    edge = terrain["stair_lip"]
    geometry = terrain["profiles"]["pyramid_up"]["geometry"]
    if not (
        terrain["tile_size_m"] == [12.0, 12.0]
        and geometry["platform_width_m"] == 4.0
        and (row["step_count"], row["step_height_m"], row["step_width_m"]) == (6, 0.20, 0.50)
        and (edge["height_m"], edge["width_m"]) == (0.05, 0.10)
        and row["height_range_m"] == [0.24, 0.30]
        and terrain["route"]["clearance_m"] == 0.50
    ):
        raise ValueError(f"{checkpoint}: expected the fixed Lv7 descent fixture")
    args = argparse.Namespace(checkpoint=checkpoint, params=params, xml=xml, jitter=False)
    rows = []
    for speed, wait, seed in product((1.5, 2.0), (0, 1), (42, 43, 44)):
        r = trial(args, meta, robot, "down7lip", "down", speed, seed, wait_s=wait, drive_s=10)
        # Require both supported arrival and safe passage. A fall after arrival fails this check.
        r["passed"] = r["route_completed"] and r["distance_passed"] and not r["failed"]
        rows.append(r)
    return dict(
        checkpoint=str(checkpoint),
        passes=sum(r["passed"] for r in rows),
        falls=sum(r["failed"] for r in rows),
        timeouts=sum(r["timeout"] for r in rows),
        unsupported_exits=sum(r["distance_passed"] and not r["failed"] and not r["route_completed"] for r in rows),
        trials=rows,
    )


def compare(reference: dict, candidate: dict) -> list[dict]:
    """Keep individual regressions visible even if gains elsewhere offset them."""
    lost = []
    for old, new in zip(reference["trials"], candidate["trials"], strict=True):
        keys = ("vx_m_s", "wait_s", "seed", "action_delay_steps")
        if any(old[k] != new[k] for k in keys):
            raise ValueError("unequal command, start or delay across paired tests")
        if old["passed"] and not new["passed"]:
            lost.append({k: new[k] for k in keys})
    return lost


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoints", nargs="+", type=Path, help="First checkpoint is the reference")
    parser.add_argument("--xml", type=Path)
    args = parser.parse_args()
    torch.set_num_threads(1)
    results = [evaluate(ck, args.xml) for ck in args.checkpoints]
    for result in results[1:]:
        result["lost_cases"] = compare(results[0], result)
    print(json.dumps(results, indent=2))
    if any(r["lost_cases"] for r in results[1:]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
