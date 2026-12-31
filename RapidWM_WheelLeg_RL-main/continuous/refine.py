"""Cloud-only single-actor packaging and comparative tests. No replacement of the baseline archive."""

import argparse
import json
import math
from pathlib import Path

import torch

from . import continuation, evaluate, feedback, selection, tracking_probe
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE

MODELS = PROBE / "models"


def source(name):
    f = MODELS / name / "actor.pt"
    if f.is_file():
        return f
    return Path(json.loads((ROOT / "scores.json").read_text())[name]["path"])


def pack(name, parent, support, steady, travel=None):
    if (
        Path(name).name != name
        or not name.startswith("ctrl_")
        or name in json.loads((ROOT / "scores.json").read_text())
    ):
        raise ValueError("Choose an unused ctrl_* name")
    checkpoint = source(parent)
    data = torch.load(checkpoint, map_location="cpu", weights_only=False)
    if data["robot_cfg"]["id"] != "shu_j001_1129" or data["policy_meta"]["arch"] not in (
        "h7",
        feedback.ARCH,
        feedback.SLOPE_ARCH,
    ):
        raise ValueError("Expected the same H7 fixed-gimbal plant")
    if not (0 < support[0] < support[1]) or len(steady) != 18 or not all(map(math.isfinite, steady)):
        raise ValueError("Invalid feedback parameters")
    actor = dict(
        data["pi_ema"],
        support=torch.tensor(support, dtype=torch.float32),
        steady=torch.tensor(steady, dtype=torch.float32),
    )
    if travel is not None:
        val = torch.as_tensor(travel, dtype=torch.float32)
        if val.shape != (2, 3 * feedback.N_FEATURES) or not torch.isfinite(val).all():
            raise ValueError("Unexpected travel layer")
        actor["travel"] = val
    dest = MODELS / name
    dest.mkdir(parents=True, exist_ok=False)
    out = {k: data[k] for k in ("robot_cfg", "task_cfg", "wm", "critic")}
    config = dict(parent=str(checkpoint), support=support, steady=steady)
    arch = feedback.ARCH
    if "travel" in actor:
        config["travel"] = actor["travel"].tolist()
        arch = feedback.SLOPE_ARCH
    out.update(pi=actor, pi_ema=actor, policy_meta=dict(data["policy_meta"], arch=arch), args=config, iteration=0)
    path = dest / "actor.pt"
    torch.save(out, path)
    (dest / "config.json").write_text(json.dumps(config, allow_nan=False, indent=2))
    tracking_probe.load(path)
    return path


def derive(name, parent, arch, updates, note=""):
    if Path(name).name != name or not name.startswith("ctrl_"):
        raise ValueError("Expected a fresh ctrl_* label")
    src = source(parent)
    data = torch.load(src, map_location="cpu", weights_only=False)
    weights = dict(data["pi_ema"])
    for key, value in updates.items():
        x = torch.as_tensor(value, dtype=torch.float32).detach().cpu()
        if not torch.isfinite(x).all() or (key in weights and x.shape != weights[key].shape):
            raise ValueError(f"Invalid {key}")
        weights[key] = x
    config = dict(parent=str(src), arch=arch, note=note, modified=sorted(updates))
    directory = MODELS / name
    directory.mkdir(exist_ok=False, parents=True)
    out = {k: data[k] for k in ("robot_cfg", "task_cfg", "wm", "critic")}
    out.update(pi=weights, pi_ema=weights, policy_meta=dict(data["policy_meta"], arch=arch), args=config, iteration=0)
    tmp = directory / "staging.pt"
    torch.save(out, tmp)
    tracking_probe.load(tmp)
    path = directory / "actor.pt"
    tmp.replace(path)
    (directory / "config.json").write_text(json.dumps(config, indent=2))
    return path


def verify(name, suites=tuple(evaluate.TESTS), jobs=3):
    path = source(name)
    if evaluate.evaluate({name: path}, suites=suites, jobs=jobs):
        raise RuntimeError("Review the failed reports before comparing")
    if all((ROOT / evaluate.REPORTS / name / (key + ".json")).exists() for key in evaluate.TESTS):
        row = selection.candidate(name, path)
        out = MODELS / name / "official.json"
        if out.parent.exists():
            out.write_text(json.dumps(row, allow_nan=False, indent=2))
        print(name, round(row["total"], 3), row["metrics"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--parent")
    parser.add_argument("--support", type=float, nargs=2, default=[0.62, 0.99])
    parser.add_argument("--steady", type=Path)
    parser.add_argument("--center", action="store_true")
    parser.add_argument("--suites", nargs="+", choices=tuple(evaluate.TESTS))
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--continue_seed", type=int)
    parser.add_argument("--stand_s", type=int)
    args = parser.parse_args()
    if not V5.is_dir() or (ROOT / "STOP").exists():
        raise SystemExit("Requires an active cloud workspace")
    torch.set_num_threads(1)
    if args.parent:
        weights = (
            json.loads(args.steady.read_text())["center" if args.center else "weights"] if args.steady else [0.0] * 18
        )
        pack(args.name, args.parent, args.support, weights)
    path = source(args.name)
    if args.continue_seed is not None:
        dest = PROBE / f"continue_{args.name}_{args.continue_seed}.json"
        continuation.run(path, args.continue_seed, dest, keep=True)
    if args.stand_s:
        dest = PROBE / f"stand_{args.name}_{args.stand_s}.json"
        tracking_probe.run(path, tracking_probe.HEIGHTS, args.stand_s * 100, dest)
    if args.suites:
        verify(args.name, tuple(args.suites), args.jobs)
    elif not (args.continue_seed or args.stand_s):
        verify(args.name, jobs=args.jobs)


if __name__ == "__main__":
    main()
