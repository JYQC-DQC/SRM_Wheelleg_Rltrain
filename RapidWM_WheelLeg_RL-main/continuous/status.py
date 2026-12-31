"""Read the cloud state without touching training models or the PPO workspace."""

import json
import shutil
import subprocess
import time
from pathlib import Path

from .bootstrap import ROOT
from .worker import live


def status() -> dict:
    out = dict(
        timestamp=time.strftime("%Y-%m-%d %H:%M:%S %z"),
        draining=(ROOT / "STOP").exists(),
        disk_free_gib=round(shutil.disk_usage(ROOT).free / 2**30, 2),
    )
    gpu = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.free", "--format=csv,noheader"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    out["gpu"] = gpu.stdout.strip() if gpu.returncode == 0 else gpu.stderr.strip()
    for role in ("worker", "judge"):
        file = ROOT / ("status.json" if role == "worker" else "judge_status.json")
        if not file.is_file():
            out[role] = "no status yet"
            continue
        info = json.loads(file.read_text())
        info["age_s"] = round(time.time() - info.pop("time"))
        proc = Path("/proc") / str(info["pid"]) / "cmdline"
        try:
            info["alive"] = ("RapidWM_WheelLeg_RL-main.continuous." + role).encode() in proc.read_bytes().split(
                bytes(1)
            )
        except (FileNotFoundError, ProcessLookupError):
            info["alive"] = False
        out[role] = info
    jobs = sorted(ROOT.glob("trial_[0-9]*"))
    active = [d for d in jobs if live(d)]
    out["training"] = {
        d.name: (d / "train.log").read_text(errors="replace").splitlines()[-1:]
        for d in active
        if (d / "train.log").exists()
    }
    missing = [
        d.name
        for d in jobs
        if d not in active and not (d / "returncode").exists() and not list(d.glob("ckpt_iter_*.pt"))
    ]
    failed = [d.name for d in jobs if (d / "returncode").is_file() and (d / "returncode").read_text().strip() != "0"]
    out.update(trials=len(jobs), interrupted=missing[-8:], failed=failed[-8:])
    file = ROOT / "board.json"
    if file.is_file():
        b = json.loads(file.read_text())
        c = b["champion"]
        out.update(
            ranked=b["evaluated"],
            champion=c["name"],
            path=c["path"],
            score=round(c["total"], 3),
            measurements={k: round(v, 5) for k, v in c["metrics"].items()},
            focus=b["weakest"],
        )
        if b["top"] and (ROOT / "scores.json").is_file():
            results = json.loads((ROOT / "scores.json").read_text())
            out["alternatives"] = {n: results[n]["blocked"] for n in b["top"][:4] if n in results}
    return out


if __name__ == "__main__":
    print(json.dumps(status(), ensure_ascii=False, indent=2))
