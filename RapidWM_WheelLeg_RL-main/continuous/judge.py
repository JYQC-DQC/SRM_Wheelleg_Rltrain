"""Continuous CPU evaluation and score publication for the existing cloud workspace."""

import json
import os
import shutil
import sys
import time
import traceback
from pathlib import Path

from .bootstrap import ROOT, V5
from .evaluate import GUIDE_RULE, REPORTS, TESTS, evaluate, initial, read_report
from .selection import candidate, select
from .worker import live, write_json


def checkpoints() -> dict[str, Path]:
    jobs = initial()
    for d in sorted(ROOT.glob("trial_[0-9]*")):
        if not (d / "recipe.json").is_file() or live(d):
            continue
        n = json.loads((d / "recipe.json").read_text())["iterations"]
        final = d / f"ckpt_iter_{n}.pt"
        if final.is_file() and (not (d / "returncode").exists() or (d / "returncode").read_text().strip() == "0"):
            jobs[d.name] = final
    # The cloud probe owns partial tests. Only publish after its final atomic handoff.
    for marker in sorted((ROOT / "blends").glob("blend_*/screen.json")):
        path = marker.parent / "actor.pt"
        if path.is_file() and json.loads(marker.read_text())["complete"]:
            jobs[marker.parent.name] = path
    return jobs


def finite(path: Path) -> bool:
    import torch

    torch.set_num_threads(1)
    ck = torch.load(path, map_location="cpu", weights_only=False)
    return (
        ck["robot_cfg"]["id"] == "shu_j001_1129"
        and ck["policy_meta"]["arch"] == "h7"
        and all(
            torch.isfinite(t).all().item()
            for key in ("wm", "pi", "pi_ema", "critic")
            for t in ck[key].values()
            if torch.is_tensor(t)
        )
    )


def priority(name: str, previous: str) -> tuple:
    # Recompute before each dispatch so a large legacy queue cannot delay new training results.
    if name in {"D2", previous}:
        return (4 if name == "D2" else 3, name)
    if name.startswith("trial_"):
        marker = ROOT / name / "guide_rule"
        current = marker.is_file() and marker.read_text().strip() == GUIDE_RULE
        return (2 if current else 1, int(name.removeprefix("trial_")))
    return (0, name)


def publish(rows: dict, previous: str) -> str | None:
    if not {"D2", previous} <= rows.keys() or any(r.get("guide_rule") != GUIDE_RULE for r in rows.values()):
        raise ValueError("Missing references or mixed guide rules")
    board = select(rows, previous)
    if board["champion"]["blocked"]:
        return None
    winner = board["champion"]["name"]
    target, scores = ROOT / "board.json", ROOT / "scores.json"
    if target.is_file() and scores.is_file():
        old = json.loads(target.read_text())
        old.pop("time", None)
        if old == board and json.loads(scores.read_text()) == rows:
            return winner
    board["time"] = time.time()
    write_json(scores, rows)
    write_json(target, board)
    if winner != previous:
        with (ROOT / "promotions.jsonl").open("a") as log:
            print(json.dumps(dict(time=board["time"], previous=previous, winner=board["champion"])), file=log)
    print(time.strftime("%FT%T"), "ranked", len(rows), "champion", winner, "next", board["weakest"], flush=True)
    return winner


def maintain(rows: dict) -> None:
    # Restrict retention to completed, scored outputs created by this worker. Never touch the v5 source.
    if shutil.disk_usage(ROOT).free > 10 * 2**30:
        return
    board = json.loads((ROOT / "board.json").read_text())
    protected = {board["champion"]["path"], *board["explore"].values()}
    if (ROOT / "promotions.jsonl").is_file():
        protected.update(
            json.loads(line)["winner"]["path"] for line in (ROOT / "promotions.jsonl").read_text().splitlines()
        )
    ordered = sorted((r for r in rows.values() if r["name"].startswith("trial_")), key=lambda r: r["name"])
    protected.update(r["path"] for r in sorted(ordered, key=lambda r: r["total"], reverse=True)[:24])
    for row in ordered[:-32]:
        if shutil.disk_usage(ROOT).free > 15 * 2**30:
            break
        path = Path(row["path"])
        if (
            row["path"] in protected
            or path.parent != ROOT / row["name"]
            or not path.is_file()
            or path.is_symlink()
            or path.resolve().parent.parent != ROOT.resolve()
            or live(path.parent)
        ):
            continue
        for file in (path.with_name("last.pt"), path.with_name("best.pt"), path):
            file.unlink(missing_ok=True)
        print("retired", row["name"], flush=True)


def run() -> None:
    if not os.environ.get("IR") or not V5.is_dir():
        sys.exit("Cloud environment missing")
    board = ROOT / "board.json"
    prev = json.loads(board.read_text())["champion"]["name"] if board.is_file() else "D2"
    rows = {}
    retry = {}
    blocked = []
    while not (ROOT / "STOP").exists():
        jobs = checkpoints()
        pending = {}
        changed = False
        for name, path in jobs.items():
            if name in rows or retry.get(name, 0) > time.time():
                continue
            if any(read_report(ROOT / REPORTS / name / f"{key}.json", path, key) is None for key in TESTS):
                pending[name] = path
                continue
            try:
                if not finite(path):
                    raise ValueError("Non-finite or incompatible checkpoint")
                rows[name] = candidate(name, path)
                changed = True
            except (KeyError, ValueError, RuntimeError, OSError, EOFError):
                traceback.print_exc()
                retry[name] = time.time() + 1800
        waiting = sorted({"D2", prev} - rows.keys())
        if changed and not waiting:
            winner = publish(rows, prev)
            if winner is None:
                blocked = rows[prev]["blocked"]
            else:
                prev, blocked = winner, []
                maintain(rows)
                rows = {k: r for k, r in rows.items() if Path(r["path"]).is_file()}
        queue = sorted(pending, key=lambda name: priority(name, prev), reverse=True)
        write_json(
            ROOT / "judge_status.json",
            dict(
                time=time.time(),
                pid=os.getpid(),
                guide_rule=GUIDE_RULE,
                waiting_for=waiting,
                blocked=blocked,
                pending=queue,
                retry=[k for k, t in retry.items() if t > time.time()],
                ranked=len(rows),
            ),
        )
        backfill = ROOT / "backfill.pid"
        if backfill.exists():
            process = Path("/proc") / backfill.read_text().strip() / "cmdline"
            try:
                if b"trial_00000[1-6]" in process.read_bytes():
                    time.sleep(10)
                    continue
            except (FileNotFoundError, ProcessLookupError):
                pass
        if not pending:
            time.sleep(10)
            continue
        name = queue[0]
        errors = evaluate({name: pending[name]})
        if errors:
            retry[name] = time.time() + 300


if __name__ == "__main__":
    run()
