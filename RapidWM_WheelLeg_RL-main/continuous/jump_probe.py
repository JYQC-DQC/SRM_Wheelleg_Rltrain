"""Controlled crouch duration test. Each timing runs in its own cloud process, outside the leaderboard."""

import argparse
import json
from functools import partial
from pathlib import Path

import torch

from shu_train.world_model import metrics, reference, tunnel_eval

from . import guide


def evaluate(ckpt: Path, steps: int) -> dict:
    guide.install()
    # Reallocate the removed crouch ticks to the landing tail. The causal pulse still spans 90 actions.
    original = reference.command.inject_jump_pulse
    reference.command.inject_jump_pulse = partial(original, crouch_steps=steps, land_steps=29 - steps)
    try:
        flat = metrics.evaluate(ckpt)
        flat.update(guide_rule=guide.RULE, guide_summary=guide.summary())
        beam = tunnel_eval.evaluate(ckpt, 2.5)
        beam.update(guide_rule=guide.RULE, guide_summary=guide.summary())
    finally:
        reference.command.inject_jump_pulse = original
    m = flat["summary"]
    summary = dict(
        crouch_s=steps * 0.02,
        latency_s=m["jump_latency_s"],
        misses=m["jump_misses"],
        falls=m["falls"],
        landing_failures=m["landing_failures"],
        standing_rise_m=flat["scenarios"]["jump_high_0.0"]["rise_m"],
        moving_rise_m=flat["scenarios"]["jump_high_2.5"]["rise_m"],
        beam_press_s=beam["passed_press_s"],
    )
    return dict(ckpt=str(ckpt), summary=summary, flat=flat, beam=beam)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    parser.add_argument("--steps", type=int, choices=range(5, 11), required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    result = evaluate(args.ckpt, args.steps)
    args.out_json.write_text(json.dumps(result, allow_nan=False))
    print(result["summary"])
