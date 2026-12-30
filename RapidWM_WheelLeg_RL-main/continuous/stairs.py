"""Eight second standard J001 stairs at a fixed ascent command on either cloud evaluator version."""

import argparse
import json
from pathlib import Path

import torch

from shu_train.world_model import stair_eval


def evaluate(ckpt: Path) -> dict:
    original = stair_eval._cases
    routes = original(False, False)
    for r in routes:
        if r["direction"] == "up":
            r["vx_m_s"] = 1.0
    try:
        stair_eval._cases = lambda *_: routes
        report = stair_eval.evaluate(ckpt, stair_contact=True, extended=True)
    finally:
        stair_eval._cases = original
    report["up_speed_m_s"] = 1.0
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    args.out_json.write_text(json.dumps(evaluate(args.ckpt), allow_nan=False))
