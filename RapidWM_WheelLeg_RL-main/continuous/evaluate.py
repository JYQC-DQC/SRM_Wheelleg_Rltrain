"""Run independent online J001 tests on cloud CPUs and publish only complete per-suite reports."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .bootstrap import ROOT, V5

MODULE = "RapidWM_WheelLeg_RL-main.continuous"
WM = "shu_train.world_model"
TESTS = {
    "metrics": [WM + ".metrics"],
    "tunnel": [WM + ".tunnel_eval", "--vx", "2.5"],
    "rise": [WM + ".rise_eval", "--holdout"],
    "online": [WM, "eval", "--causal"],
    "lip": [MODULE + ".lip"],
    "lip_extra": [MODULE + ".lip", "--holdout"],
    "stairs": [MODULE + ".stairs"],
    "idle": [WM + ".idle_eval"],
    "drive": [MODULE + ".drive"],
}
BASELINES = {name: V5 / name / "ckpt_iter_600.pt" for name in ("D2", "C2")}


def test_one(name: str, path: Path, suite: str) -> None:
    folder = ROOT / "reports" / name
    folder.mkdir(exist_ok=True, parents=True)
    out = folder / (suite + ".json")
    if out.exists() and json.loads(out.read_text())["ckpt"] == str(path):
        return
    tmp = out.with_suffix(".tmp")
    command = [sys.executable, "-B", "-m", *TESTS[suite], "--ckpt", str(path), "--out_json", str(tmp)]
    with out.with_suffix(".log").open("w") as log:
        subprocess.run(
            command,
            timeout=360,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
            env=dict(os.environ, CUDA_VISIBLE_DEVICES="", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1"),
        )
    if json.loads(tmp.read_text())["ckpt"] != str(path):
        raise ValueError(f"Wrong model for {name}/{suite}")
    tmp.replace(out)


def evaluate(models: dict[str, Path], suites: tuple = tuple(TESTS), jobs: int = 6) -> list[str]:
    errors = []
    with ThreadPoolExecutor(jobs) as pool:
        tasks = {pool.submit(test_one, name, path, s): (name, s) for name, path in models.items() for s in suites}
        for job in as_completed(tasks):
            name, suite = tasks[job]
            if job.exception() is not None:
                errors.append(f"{name}/{suite}: {job.exception()}")
                print("FAIL", errors[-1], flush=True)
            else:
                print("OK", name, suite, flush=True)
    return errors


def initial() -> dict[str, Path]:
    models = BASELINES.copy()
    for family, steps in (("boot", (200, 400)), ("long", (480, 960)), ("lip", (600, 1200))):
        for ref in BASELINES:
            for step in steps:
                name = f"{family}_{ref}"
                path = ROOT / name / f"ckpt_iter_{step}.pt"
                if path.is_file():
                    models[f"{name}_{step}"] = path
    return models


if __name__ == "__main__":
    if not os.environ.get("IR") or not V5.is_dir():
        sys.exit("Use the cloud workspace and env.sh")
    sys.exit(int(bool(evaluate(initial(), tuple(sys.argv[1:]) or tuple(TESTS)))))
