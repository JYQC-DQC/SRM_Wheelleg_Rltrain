"""Run independent online J001 tests on cloud CPUs and publish only complete per-suite reports."""

import json
import math
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .bootstrap import ROOT, V5

MODULE = "RapidWM_WheelLeg_RL-main.continuous"
WM = "shu_train.world_model"
GUIDE_RULE = "guide_v1"
REPORTS = "reports_" + GUIDE_RULE
MIXED_SEED = 2_026_123_101
COUNTS = dict(metrics=22, tunnel=25, rise=32, online=28, lip=9, lip_extra=9, stairs=30, idle=11, drive=24, mixed=24)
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
    "mixed": [MODULE + ".mixed_eval"],
}
BASELINES = {name: V5 / name / "ckpt_iter_600.pt" for name in ("D2", "C2")}


def read_report(file: Path, path: Path, suite: str) -> dict | None:
    """Only reuse an atomic result from this checkpoint and the full guide-enabled suite."""
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("ckpt") != str(path) or data.get("guide_rule") != GUIDE_RULE:
        return None
    guide = data.get("guide_summary")
    rows = data.get("scenarios")
    count = COUNTS[suite]
    if not isinstance(guide, dict) or guide.get("cases") != count:
        return None
    indices = guide.get("terminated_indices")
    if not isinstance(indices, list) or any(type(i) is not int or not 0 <= i < count for i in indices):
        return None
    if guide.get("terminations") != len(indices) or len(set(indices)) != len(indices):
        return None
    contacts = guide.get("contact_cases")
    if type(contacts) is not int or not len(indices) <= contacts <= count:
        return None
    for key in ("max_counter_s", "max_force_n"):
        value = guide.get(key)
        if not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
            return None
    if not isinstance(rows, (list, dict)) or len(rows) != count:
        return None
    if suite == "mixed":
        if data.get("suite") != "mixed_holdout" or data.get("seed") != MIXED_SEED or not isinstance(rows, list):
            return None
        expected = {(k, r, s) for k in ("rough", "grid") for r in (0, 8, 16) for s in (1.0, -1.0, 1.8, -1.8)}
        if any(not isinstance(r, dict) or type(r.get("passed")) is not bool for r in rows):
            return None
        if {(r.get("terrain"), r.get("row"), r.get("vx_cmd_m_s")) for r in rows} != expected:
            return None
        for kind in ("rough", "grid"):
            passed = sum(r["passed"] for r in rows if r["terrain"] == kind)
            if data.get("summary", {}).get(kind + "_passed") != passed:
                return None
    return data


def test_one(name: str, path: Path, suite: str) -> None:
    folder = ROOT / REPORTS / name
    folder.mkdir(exist_ok=True, parents=True)
    out = folder / (suite + ".json")
    if read_report(out, path, suite) is not None:
        return
    tmp = out.with_suffix(f".{os.getpid()}.tmp")
    command = [sys.executable, "-B", "-m", MODULE + ".checked_eval", *TESTS[suite]]
    command.extend(["--ckpt", str(path), "--out_json", str(tmp)])
    with out.with_suffix(".log").open("w") as log:
        subprocess.run(
            command,
            timeout=360,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
            env=dict(os.environ, CUDA_VISIBLE_DEVICES="", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1"),
        )
    if read_report(tmp, path, suite) is None:
        raise ValueError(f"Missing or mismatched guide evaluation for {name}/{suite}")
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
