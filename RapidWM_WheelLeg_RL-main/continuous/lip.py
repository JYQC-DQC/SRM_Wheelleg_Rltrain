"""Additional fixed-gimbal 21 cm lip trials, independent of the legacy 10-route screen."""

import argparse
import json
import math
from fractions import Fraction
from pathlib import Path

import torch

from shu_train.world_model import stair_eval, stairs

# P1 final row in both directions: 0.16 m deck increment plus a 0.05 m crest, 0.10 m deep.
# Existing teacher tracks use the original y coordinates. Keep them and add a separate lane.
_BASE = stairs.COURSES
_LIP = stairs.Course("shu_21_lip", 6, 0.21, 0.50, True, max(c.y for c in _BASE) + 5)
_PHYSICAL = (*_BASE, _LIP)
_BOXES = stairs.boxes
_COMMANDS = stairs.commands


def _tickets(lip_share: float) -> tuple[stairs.Course, ...]:
    # The native reset kernel indexes a uniform table on the GPU. Weight only its rows,
    # never the collision shapes. Each of the ten archived routes keeps the same odds.
    if not 0 < lip_share < 1:
        raise ValueError("lip_share must leave some resets for both legacy and 21 cm lip routes")
    p = Fraction(lip_share).limit_denominator(1000)
    if p in (0, 1):
        raise ValueError("lip_share is outside the supported sampling precision")
    return _BASE * (p.denominator - p.numerator) + (_LIP,) * (len(_BASE) * p.numerator)


def _commands(seed: int) -> torch.Tensor:
    clips = _COMMANDS(seed).view(3, stairs.PER_DIRECTION, stairs.STEPS, 5)
    # Keep the last third of the original 1–2 m/s ascent clips for transfer. Train most
    # ascents near the successful 1.0–1.3 m/s range, including exact straight 1.0 m/s starts.
    slow = clips[0, : 2 * stairs.PER_DIRECTION // 3, :, 0]
    slow.sub_(1.0).mul_(0.30).add_(1.0)
    slow[::4] = 1.0
    # Maintain the original signed descent, brake/hold/restart and mild-yaw commands.
    clips[1:, :, :, 3].sub_(0.18).mul_(0.5).add_(0.24)
    return clips.flatten(0, 1)


def install(lip_share: float = 0.30, seconds: int = 9) -> None:
    """Bind in a single training process before the J001 CLI installs stairs and rise."""
    if type(seconds) is not int or seconds not in (8, 9, 10):
        raise ValueError("Use an 8, 9 or 10 s stair clip within J001's 1000-tick episode cap")
    tickets = _tickets(lip_share)
    # stairs.build uses COURSES for the reset table, and boxes() for terrain probes and
    # XML. Materialize the 11 unique lanes once before applying the sampling weights.
    stairs.COURSES = _PHYSICAL
    geometry = _BOXES()
    stairs.boxes = lambda: geometry
    stairs.COURSES = tickets
    stairs.STEPS = seconds * 100
    stairs.commands = _commands


def _cases(holdout: bool) -> list[dict]:
    # A 1.0 m/s ascent and 1.5 m/s descent are inside the deployed P1 command ranges.
    entries = ((1.15, 4), (1.40, -3), (1.65, 1)) if holdout else ((1.30, 0), (1.05, -4), (1.55, 4))
    rows = []
    for direction, vx, yaw in (("up", 1.0, 0.0), ("down", 1.5, math.pi), ("reverse", -1.5, 0.0)):
        up = direction == "up"
        for distance, angle in entries:
            x = -0.10 - distance if up else _LIP.end + distance
            rows.append(
                dict(
                    course=_LIP.name,
                    direction=direction,
                    count=_LIP.count,
                    rise_m=_LIP.rise,
                    tread_m=_LIP.tread,
                    lip=True,
                    spawn=(x, _LIP.y, yaw + math.radians(angle)),
                    exit_x_m=_LIP.end if up else -0.10,
                    vx_m_s=vx,
                    height_m=0.30 if up else 0.24,
                )
            )
    return rows


def evaluate(ckpt: Path, holdout: bool = False) -> dict:
    """Reuse the exact 500 Hz landing check, 100 Hz risk counter and online commands."""
    courses, boxes, cases = stairs.COURSES, stairs.boxes, stair_eval._cases
    try:
        stairs.COURSES, stairs.boxes = _PHYSICAL, _BOXES
        stair_eval._cases = lambda *_: _cases(holdout)
        report = stair_eval.evaluate(ckpt, stair_contact=True, extended=True)
    finally:
        stairs.COURSES, stairs.boxes, stair_eval._cases = courses, boxes, cases
    report.update(
        suite="lip21", holdout=holdout, deck_rise_m=_LIP.top / _LIP.count, lip_height_m=0.05, lip_depth_m=0.10
    )
    rows = report["scenarios"]
    if len(rows) != 9 or report["duration_s"] != 8 or not report["stair_contact"]:
        raise ValueError("Expected nine 8 s trials with sustained contact and tilt protection")
    report["summary"]["max_passed_counter_s"] = max((r["peak_counter_s"] for r in rows if r["passed"]), default=0.0)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    parser.add_argument("--holdout", action="store_true", help="Independent starting distances and angles")
    args = parser.parse_args()
    torch.set_num_threads(1)
    report = evaluate(args.ckpt, args.holdout)
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(report, allow_nan=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], allow_nan=False))


if __name__ == "__main__":
    main()
