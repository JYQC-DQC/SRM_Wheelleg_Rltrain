"""Cross-task J001 selection from one report directory. Missing tests never score as successes."""

import argparse
import csv
import json
import math
from pathlib import Path
from statistics import mean


def score(m: dict, s: dict, r: dict, online: dict, tunnel: dict) -> dict:
    if (m["cases"], m["jump_count"], s["cases"], r["cases"], online["num_scenarios"]) != (22, 5, 30, 12, 28):
        raise ValueError("Incompatible screening suites")
    if tunnel["beam_top_m"] != 0.3 or tunnel["vx_cmd_m_s"] != 2.5:
        raise ValueError("Use the common 2.5 m/s tunnel sweep")
    if not all(math.isfinite(v) for v in m.values()):
        raise ValueError("Non-finite screening metric")

    def quality(key: str, scale: float) -> float:
        return math.exp(-m[key] / scale)

    # Fixed units and group budgets. A large number of similar cases cannot dominate the score.
    windows = len(tunnel["passed_press_s"])
    successful = 28 - online["num_fell"]
    flat_ok = not (m["falls"] or m["jump_misses"] or m["landing_failures"] or m["brake_misses"])
    eligible = flat_ok and windows > 0 and successful >= 25
    parts = {
        "general": 12 * successful / 28 + 4 * (1 - m["falls"] / 22),
        "drive": 12
        * mean(quality(k, 0.55) for k in ("forward_mae_m_s", "reverse_mae_m_s", "turn_mae_rad_s", "spin_mae_rad_s")),
        "posture": 5 * quality("height_mae_m", 0.018) + 5 * quality("tilt_p95_deg", 12),
        "braking": 4 * quality("brake_distance_m", 0.55) + 4 * quality("brake_time_s", 0.60),
        "idle": 5 * quality("idle_peak_m", 0.08) + 3 * quality("idle_nominal_m", 0.06),
        "jump": 3 * (1 - m["jump_misses"] / 5)
        + 3 * (1 - m["landing_failures"] / 5)
        + 2 * quality("jump_latency_s", 0.30)
        + 3 * quality("jump_mae_m", 0.12)
        + 3 * math.exp(-abs(0.71 - m["jump_high_m"]) / 0.12),
        "beam": 6 * min(windows, 2) / 2,
        "rise": 8 * r["passed"] / 12 + 2 * min(r[k] for k in ("FF", "BB", "FB", "BF")) / 3,
        "stairs": (8 * s["up_passed"] + 4 * s["down_passed"] + 4 * s["reverse_passed"]) / 10,
    }
    return dict(
        eligible=eligible,
        total=sum(parts.values()),
        **parts,
        online_ok=successful,
        tunnel_slots=windows,
        rise_ok=r["passed"],
        up=s["up_passed"],
        down=s["down_passed"],
        reverse=s["reverse_passed"],
        **m,
    )


def rank(folder: Path) -> list[dict]:
    rows = []
    stair_modes = set()
    for file in sorted(folder.glob("*_metrics.json")):
        name = file.name.removesuffix("_metrics.json")
        reports = [
            json.loads((folder / f"{name}_{suffix}.json").read_text(encoding="utf-8"))
            for suffix in ("metrics", "stair_eval", "rise_eval", "eval", "tunnel_eval")
        ]
        m, s, r, o, t = reports
        if (
            len({item["ckpt"] for item in reports}) != 1
            or o["command_source"] != "online"
            or s["holdout"]
            or s["press_s"] is not None
            or s.get("physical", False)
            or s.get("teacher", False)
            or s.get("approaches", False)
            or s.get("sweep") is not None
            or s["duration_s"] not in range(5, 11)
        ):
            raise ValueError(f"Mismatched checkpoint or evaluation mode for {name}")
        # Pre-contact-rule reports used instantaneous stops and did not write the flag.
        stair_contact = s.get("stair_contact", False)
        # Standard reports before speed overrides always used 1.8 m/s for ascents.
        up_speed = s.get("up_speed_m_s")
        if up_speed is None:
            up_speed = 1.8
        if not 1.0 <= up_speed <= 2.0:
            raise ValueError(f"Invalid ascent speed for {name}")
        stair_modes.add((stair_contact, s["duration_s"], up_speed))
        if len(stair_modes) != 1:
            raise ValueError(f"Mixed stair termination rules, durations or ascent speeds in {folder}")
        rows.append(
            dict(
                name=name,
                stair_contact=stair_contact,
                stair_duration_s=s["duration_s"],
                up_speed_m_s=up_speed,
                **score(m["summary"], s["summary"], r["summary"], o, t),
            )
        )
    if not rows:
        raise ValueError(f"No metrics in {folder}")
    return sorted(rows, key=lambda row: (row["eligible"], row["total"]), reverse=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reports", type=Path)
    parser.add_argument("--csv", type=Path, required=True)
    args = parser.parse_args()
    rows = rank(args.reports)
    with args.csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    for row in rows:
        print(
            row["name"],
            row["eligible"],
            round(row["total"], 2),
            row["online_ok"],
            row["rise_ok"],
            row["up"],
            row["down"],
            row["reverse"],
            round(row["idle_peak_m"], 3),
            row["tunnel_slots"],
        )


if __name__ == "__main__":
    main()
