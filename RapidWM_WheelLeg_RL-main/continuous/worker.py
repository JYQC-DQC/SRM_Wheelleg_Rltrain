"""Manage two independent GPU training slots. The CPU judge feeds back its last verified results."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .bootstrap import ROOT, V5
from .evaluate import BASELINES, MODULE
from .search import FAMILIES, MIXED_DEMOS, hold_recipe, recipe


def write_json(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, allow_nan=False, indent=2))
    tmp.replace(path)


def live(folder: Path) -> bool:
    if not (folder / "pid").is_file():
        return False
    pid = int((folder / "pid").read_text())
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(bytes(1))
    except (FileNotFoundError, ProcessLookupError):
        return False
    return str(folder / "recipe.json").encode() in cmd and (MODULE + ".train").encode() in cmd


def choose(i: int, board: dict) -> tuple[str, Path]:
    # One slot cycles through all objectives. The other favors the current weakest component.
    family = FAMILIES[((i - 3) // 2) % len(FAMILIES)] if i % 2 else board.get("weakest", "spin")
    if board.get("rubric") == "idle_priority_v2" and (i == 63 or i % 4 == 2):
        return "hold", Path(board["champion"]["path"])
    if board and i % 4 == 0:
        metrics = board["champion"]["metrics"]
        if min(metrics["lip_down"], metrics["lip_reverse"]) < 6:
            family = "lip"
    if i in (3, 4):
        family = "spin" if i == 3 else "lip"
    if board and MIXED_DEMOS.is_file() and i >= 46 and (i == 46 or i % 8 == 0):
        metrics = board["champion"]["metrics"]
        if min(metrics["lip_down"], metrics["lip_reverse"]) < 6:
            return "lip", BASELINES["D2"]
    parent = BASELINES["C2" if i % 4 == 2 else "D2"]
    if board and i % 4 in (0, 1):
        path = Path(board["explore"][family] if i % 4 == 0 else board["champion"]["path"])
        if path.is_file():
            parent = path
    return family, parent


def hold_teacher(index: int, board: dict) -> Path:
    standard = Path(board["explore"]["hold"])
    # Alternate the three-height teacher with a specialist that generalizes across the whole range.
    # These extra probes choose a training target only. They cannot promote a student.
    if index % 16 != 2:
        return standard
    rows = json.loads((ROOT / "scores.json").read_text())
    choices = []
    for file in sorted(ROOT.glob("hold30_*.json")):
        name = file.stem.removeprefix("hold30_")
        if name not in rows or "required" in rows[name]["blocked"]:
            continue
        data = json.loads(file.read_text())
        path = Path(rows[name]["path"])
        if data["ckpt"] != str(path) or not path.is_file():
            continue
        runs = data["scenarios"]
        if len(runs) != 9 or len({r["height_m"] for r in runs}) != 9:
            continue
        if any(r[t]["failed"] or not r[t]["height_error_m"] <= 0.015 for r in runs for t in ("15", "30")):
            continue
        peaks = [r["15"]["peak_m"] for r in runs]
        if not all(0 <= x < float("inf") for x in peaks):
            continue
        choices.append((max(peaks) + sum(peaks) / len(peaks), path))
    return min(choices)[1] if choices else standard


def launch(index: int, board: dict) -> tuple[Path, subprocess.Popen]:
    family, parent = choose(index, board)
    cfg = recipe(index, parent, family)
    if family == "hold" and board.get("rubric") == "idle_priority_v2":
        hold_recipe(cfg, index, hold_teacher(index, board))
    folder = Path(cfg["log_dir"])
    folder.mkdir(exist_ok=False)
    write_json(folder / "recipe.json", cfg)
    (folder / "family").write_text(family)
    cmd = [sys.executable, "-B", "-m", MODULE + ".train", "--recipe", str(folder / "recipe.json")]
    with (folder / "train.log").open("w") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    (folder / "pid").write_text(str(proc.pid))
    print(time.strftime("%FT%T"), folder.name, family, parent, proc.pid, flush=True)
    return folder, proc


def run() -> None:
    if not os.environ.get("IR") or not V5.is_dir() or not all(p.is_file() for p in BASELINES.values()):
        sys.exit("Use the original L40 workspace and env.sh")
    folders = sorted(ROOT.glob("trial_[0-9]*"))
    active = {d: None for d in folders if live(d)}
    index = max([2] + [int(d.name.split("_")[1]) for d in folders]) + 1
    delay_until = 0
    failures = 0
    while True:
        for d, p in list(active.items()):
            if (p is None and live(d)) or (p is not None and p.poll() is None):
                continue
            n = json.loads((d / "recipe.json").read_text())["iterations"]
            ok = (p is None or p.returncode == 0) and (d / f"ckpt_iter_{n}.pt").is_file()
            (d / "returncode").write_text("0" if ok else str(p.returncode if p else 1))
            del active[d]
            failures = 0 if ok else failures + 1
            if not ok:
                print(time.strftime("%FT%T"), "FAILED", d.name, flush=True)
                delay_until = time.time() + min(300, 10 * 2 ** min(failures, 5))
        if (ROOT / "STOP").exists() and not active:
            return
        board_path = ROOT / "board.json"
        board = json.loads(board_path.read_text()) if board_path.is_file() else {}
        free_gib = shutil.disk_usage(ROOT).free / 2**30
        if not (ROOT / "STOP").exists() and free_gib > 2 and time.time() >= delay_until and len(active) < 2:
            d, p = launch(index, board)
            active[d] = p
            index += 1
        write_json(
            ROOT / "status.json",
            dict(
                pid=os.getpid(),
                time=time.time(),
                next_index=index,
                active=[d.name for d in active],
                failures=failures,
                free_gib=round(free_gib, 2),
                draining=(ROOT / "STOP").exists(),
                evaluated=board.get("evaluated", 0),
            ),
        )
        time.sleep(5)


if __name__ == "__main__":
    run()
