"""Rank only complete, matched cloud trials. Keep exploration parents distinct from the accepted actor."""

import math
from pathlib import Path
from statistics import mean

from .bootstrap import ROOT
from .evaluate import GUIDE_RULE, REPORTS, TESTS, read_report
from .search import FAMILIES

RUBRIC = "idle_priority_v2"
WEIGHTS = dict(drive=17, spin=14, lip=16, jump=15, hold=24, rise=6, balance=8)
STATIC = ("low", "nominal", "high")
# Small engineering bands for continuous metrics. Always compare with D2 as well as the incumbent.
MAX_INCREASE = dict(
    forward=0.018,
    reverse=0.018,
    turn=0.025,
    height=0.0008,
    tilt=0.5,
    brake=0.025,
    brake_m=0.025,
    accel=0.04,
    spin_error=0.025,
    variable_error=0.02,
    spin_drift=0.008,
    variable_drift=0.008,
    low=0.01,
    nominal=0.01,
    high=0.01,
    latency=0.005,
    rise_motion=0.05,
    rise_time=0.10,
    lip_risk=0.04,
)
MIN_GAIN = dict(
    spin_min=-0.10,
    stand_jump=-0.005,
    moving_jump=-0.005,
    rise=0,
    beam=0,
    online=0,
    stairs_up=0,
    stairs_down=0,
    stairs_reverse=0,
    lip_up=0,
    lip_down=0,
    lip_reverse=0,
    rough_passed=0,
    grid_passed=0,
)


def measure(name: str, path: Path) -> dict:
    reports = {key: read_report(ROOT / REPORTS / name / f"{key}.json", path, key) for key in TESTS}
    if any(r is None for r in reports.values()):
        raise ValueError("Incomplete or mismatched guide reports")
    m, d, s, rise = [reports[k]["summary"] for k in ("metrics", "drive", "stairs", "rise")]
    online, tunnel = reports["online"], reports["tunnel"]
    if (m["cases"], m["jump_count"], d["cases"], s["cases"], rise["cases"], online["num_scenarios"]) != (
        22,
        5,
        24,
        30,
        32,
        28,
    ):
        raise ValueError("Incomplete trial counts")
    if (
        online["command_source"] != "online"
        or tunnel["beam_top_m"] != 0.30
        or tunnel["vx_cmd_m_s"] != 2.5
        or not reports["rise"]["holdout"]
        or reports["stairs"]["up_speed_m_s"] != 1.0
    ):
        raise ValueError("Incompatible suite")
    for key in ("stairs", "lip", "lip_extra"):
        report = reports[key]
        if not report["stair_contact"] or report["duration_s"] != 8 or report["press_s"] is not None:
            raise ValueError("Invalid stair test")
        if key != "stairs" and (
            report["summary"]["cases"] != 9
            or report["holdout"] != (key == "lip_extra")
            or any(r["course"] != "shu_21_lip" for r in report["scenarios"])
        ):
            raise ValueError("Wrong lip suite")
    idle = {row["name"]: row["15s"] for row in reports["idle"]["scenarios"] if row["goal_mode"] != "preview"}
    jumps = reports["metrics"]["scenarios"]
    lips = [reports[k]["summary"] for k in ("lip", "lip_extra")]
    risk = sum(t["passed_gimbal_contact_cases"] for t in [s, *lips])
    faults = (
        m["falls"]
        + m["jump_misses"]
        + m["landing_failures"]
        + m["brake_misses"]
        + d["falls"]
        + d["accel_misses"]
        + d["brake_misses"]
        + sum(int(v["fell"]) for v in idle.values())
        + risk
    )
    x = dict(
        faults=faults,
        rough_passed=reports["mixed"]["summary"]["rough_passed"],
        grid_passed=reports["mixed"]["summary"]["grid_passed"],
        online=28 - online["num_fell"],
        rise=rise["passed"],
        rise_motion=max(r["excursion_m"] for r in reports["rise"]["scenarios"]),
        rise_time=mean(r["first_stable_s"] if r["passed"] else 5 for r in reports["rise"]["scenarios"]),
        beam=len(tunnel["passed_press_s"]),
        stand_jump=jumps["jump_high_0.0"]["rise_m"] or 0,
        moving_jump=jumps["jump_high_2.5"]["rise_m"] or 0,
        latency=m["jump_latency_s"],
        forward=m["forward_mae_m_s"],
        reverse=m["reverse_mae_m_s"],
        turn=m["turn_mae_rad_s"],
        height=m["height_mae_m"],
        tilt=m["tilt_p95_deg"],
        brake=m["brake_time_s"],
        brake_m=m["brake_distance_m"],
        accel=d["accel_time_s"],
        height_time=d["height_time_s"],
        height_misses=d["height_misses"],
        spin_min=d["spin_min_rad_s"],
        spin_error=d["spin_mae_rad_s"],
        variable_error=d["variable_mae_rad_s"],
        spin_drift=d["spin_drift_m"],
        variable_drift=d["variable_drift_m"],
        lip_risk=max(t["max_passed_counter_s"] for t in lips),
    )
    holds = [row for row in reports["idle"]["scenarios"] if row["goal_mode"] == "constant"]
    if len(holds) != 3 or {r["name"] for r in holds} != {"flat_stand", "low", "high"}:
        raise ValueError("Expected three static 15 s holds")
    for row in holds:
        label = "nominal" if row["name"] == "flat_stand" else row["name"]
        hold = row["15s"]
        x[label] = 1.0 if hold["fell"] else hold["peak_drift_m"]
        # Allow a slower transition, but never reward a policy for staying at the wrong height.
        if not hold["fell"]:
            error = abs(hold["tail_height_m"] - row["height_cmd_m"])
            if not math.isfinite(error) or error > 0.015:
                x["faults"] += 1
    x["drift_mean"] = mean(x[k] for k in STATIC)
    x["drift_max"] = max(x[k] for k in STATIC)
    for direction in ("up", "down", "reverse"):
        x["stairs_" + direction] = s[direction + "_passed"]
        x["lip_" + direction] = sum(r[direction + "_passed"] for r in lips)
    if not all(math.isfinite(v) for v in x.values()):
        raise ValueError("Non-finite measurement")
    return x


def scores(x: dict) -> dict:
    def q(key, scale):
        return math.exp(-max(0, x[key]) / scale)

    # Only half a point of the 100-point total depends on height response time.
    height_response = 0.5 / WEIGHTS["drive"]
    return dict(
        drive=height_response * q("height_time", 0.6)
        + (1 - height_response)
        * mean(
            [
                q("forward", 0.55),
                q("reverse", 0.55),
                q("turn", 0.65),
                q("height", 0.015),
                q("brake", 0.65),
                q("brake_m", 0.6),
                q("accel", 0.7),
            ]
        ),
        spin=mean(
            [
                min(max(x["spin_min"], 0) / 12, 1),
                q("spin_drift", 0.12),
                q("variable_drift", 0.12),
                q("variable_error", 0.4),
                q("spin_error", 0.55),
            ]
        ),
        lip=0.7 * (x["lip_up"] + x["lip_down"] + x["lip_reverse"]) / 18
        + 0.25 * (x["stairs_up"] + x["stairs_down"] + x["stairs_reverse"]) / 30
        + 0.05 * q("lip_risk", 0.3),
        jump=mean(
            [min(1, x["beam"] / 3), min(1, x["stand_jump"] / 0.48), min(1, x["moving_jump"] / 0.5), q("latency", 0.3)]
        ),
        hold=0.5 * math.exp(-mean(x[k] for k in STATIC) / 0.08) + 0.5 * math.exp(-max(x[k] for k in STATIC) / 0.10),
        rise=0.70 * x["rise"] / 32 + 0.15 * q("rise_motion", 1) + 0.15 * q("rise_time", 2.5),
        balance=0.55 * x["online"] / 28 + 0.45 * q("tilt", 12),
    )


def regressions(x: dict, old: dict) -> list[str]:
    issues = [k for k, band in MAX_INCREASE.items() if x[k] > old[k] + band]
    if mean(x[k] for k in STATIC) > mean(old[k] for k in STATIC):
        issues.append("drift_mean")
    if max(x[k] for k in STATIC) > max(old[k] for k in STATIC):
        issues.append("drift_max")
    issues.extend(k for k, delta in MIN_GAIN.items() if x[k] < old[k] + delta)
    if x["faults"] or x["spin_min"] <= 11.5 or x["rise"] != 32 or not x["beam"] or x["online"] < 25:
        issues.append("required")
    return issues


def candidate(name: str, path: Path) -> dict:
    x = measure(name, path)
    parts = scores(x)
    total = sum(WEIGHTS[k] * parts[k] for k in FAMILIES)
    return dict(name=name, path=str(path), guide_rule=GUIDE_RULE, metrics=x, parts=parts, total=total)


def select(rows: dict, previous: str) -> dict:
    base = rows["D2"]
    champ = rows[previous]
    viable = []
    for r in sorted(rows.values(), key=lambda row: row["total"], reverse=True):
        x = r["metrics"]
        r["blocked"] = regressions(x, base["metrics"])
        if "required" not in r["blocked"]:
            viable.append(r)
        if r["total"] > champ["total"] and not r["blocked"] and not regressions(x, champ["metrics"]):
            champ = r
    # Never publish a specialist as an accepted policy just because it beats one metric.
    parents = {k: max(viable or [base], key=lambda r: r["parts"][k] + 0.005 * r["total"])["path"] for k in FAMILIES}
    for r in rows.values():
        r["blocked"] = sorted(set(r["blocked"]) | set(regressions(r["metrics"], champ["metrics"])))
    return dict(
        rubric=RUBRIC,
        guide_rule=GUIDE_RULE,
        champion=champ,
        explore=parents,
        weakest=min(FAMILIES, key=lambda k: champ["parts"][k]),
        evaluated=len(rows),
        viable=len(viable),
        top=[r["name"] for r in viable[:8]],
    )
