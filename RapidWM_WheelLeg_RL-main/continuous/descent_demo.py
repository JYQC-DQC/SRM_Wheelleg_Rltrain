"""Build cloud-only P1 lip descent examples, excluding every main and secondary test spawn."""

import argparse
import json
import math
from collections import Counter
from pathlib import Path

import torch

from shu_train.world_model import demonstrations as demo

from . import lip
from .bootstrap import ROOT, V5

TEACHER = Path("runs/j001_gimbal_v4/teacher/model_5200.pt")
DEST = ROOT / "teacher_lip_v1"
# Offsets from the first lip in metres, yaw relative to commanded heading in degrees.
ENTRIES = (
    (0.88, 0),
    (0.94, 2),
    (1.03, -3),
    (1.10, 0),
    (1.18, 3),
    (1.22, -2),
    (1.28, 1),
    (1.34, -1),
    (1.43, 2),
    (1.49, -3),
    (1.58, 0),
    (1.71, 0),
)
GROUPS = {
    "forward": ("down", ((1.05, 0.28), (1.10, 0.28), (1.20, 0.29), (1.35, 0.29))),
    "reverse": ("reverse", ((1.10, 0.28), (1.25, 0.26), (1.45, 0.24), (1.50, 0.24))),
    "target": ("down", ((1.4, 0.25), (1.50, 0.24), (1.50, 0.28), (1.55, 0.30))),
}


def cases(group: str) -> list[dict]:
    direction, commands = GROUPS[group]
    base = next(r for r in lip._cases(False) if r["direction"] == direction)
    sign = 1 if direction == "down" else -1
    rows = []
    for speed, h in commands:
        for distance, angle in ENTRIES:
            spawn = (lip._LIP.end + distance, lip._LIP.y, base["spawn"][2] + math.radians(angle))
            rows.append(dict(base, spawn=spawn, vx_m_s=sign * speed, height_m=h))
    return rows


def collect(group: str) -> None:
    path = DEST / (group + ".pt")
    if path.exists() or path.with_suffix(".json").exists():
        raise FileExistsError(path)
    old = lip.stairs.COURSES, demo._cases
    try:
        lip.stairs.COURSES = lip._PHYSICAL
        demo._cases = lambda high: cases(group)
        try:
            report = demo.collect(TEACHER, path)
        except RuntimeError:
            # The original collector writes its report before rejecting an empty set.
            if not path.with_suffix(".json").exists():
                raise
            report = json.loads(path.with_suffix(".json").read_text())
            if report["retained"]:
                raise
    finally:
        lip.stairs.COURSES, demo._cases = old
    print(
        group,
        report["summary"],
        "tilt <= 40",
        sum(report["scenarios"][i]["peak_tilt_deg"] <= 40 for i in report["retained"]),
    )


def merge() -> None:
    dest = DEST / "mixed.pt"
    if dest.exists():
        raise FileExistsError(dest)
    source = V5 / "demo.pt"
    original = torch.load(source, weights_only=True, map_location="cpu")
    batches = [original]
    manifest = []
    for group in GROUPS:
        report = json.loads((DEST / f"{group}.json").read_text())
        if report["teacher"] != str(TEACHER) or report["steps"] != 600 or report["robot"] != "shu_j001_1129":
            raise ValueError("Wrong source for teacher replay")
        expected = cases(group)
        keep = []
        for j, i in enumerate(report["retained"]):
            row = report["scenarios"][i]
            if any(row[k] != v for k, v in json.loads(json.dumps(expected[i])).items()):
                raise ValueError("Unexpected training route")
            if (
                row["passed"]
                and row["peak_tilt_deg"] <= 40
                and row["gimbal_ticks"] == 0
                and row["max_lateral_m"] <= 1.0
            ):
                keep.append(j)
                manifest.append(
                    dict(group=group, case=i, heading=row["direction"], vx=row["vx_m_s"], height=row["height_m"])
                )
        if keep:
            batch = torch.load(DEST / f"{group}.pt", weights_only=True, map_location="cpu")
            if len(batch["s"]) != len(report["retained"]):
                raise ValueError("Teacher index mismatch")
            batches.append({k: v[keep] for k, v in batch.items()})
    if not manifest:
        raise RuntimeError("No suitable lip descents")
    data = {k: torch.cat([b[k] for b in batches]) for k in original}
    demo._validate(data)
    info = dict(
        source=str(source),
        ascents=len(original["s"]),
        descents=dict(Counter(r["heading"] for r in manifest)),
        total=len(data["s"]),
        transitions=data["s"].shape[0] * data["s"].shape[1],
    )
    (DEST / "mixed.json").write_text(json.dumps(dict(summary=info, examples=manifest), indent=2, allow_nan=False))
    tmp = dest.with_suffix(".tmp")
    torch.save(data, tmp)
    tmp.replace(dest)
    print(info)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", choices=[*GROUPS, "merge"])
    args = parser.parse_args()
    if not TEACHER.is_file() or not V5.is_dir():
        raise SystemExit("Use the original cloud training workspace")
    torch.set_num_threads(1)
    DEST.mkdir(exist_ok=True, parents=True)
    if args.group == "merge":
        merge()
    else:
        collect(args.group)
