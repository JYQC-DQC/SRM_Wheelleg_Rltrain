"""Rank verified single-actor exports separately from H7 training parents. Never change the training board."""

import argparse
import json
import math
import time
from pathlib import Path
from statistics import mean

from . import descent_range, guide, refine, selection, tunnel_window
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE

RUBRIC = "handling_v1"
RANGE_SEED = 824993
WINDOW_SEED = 951644
GRADE = dict(steady=15, drive=12, spin=12, recover=13, stairs=18, jump=10, tunnel=16, maps=4)
BEAMS = [
    (2.5, "nominal", 641521, "tick", 60, 150, 1),
    (1.8, "confirm", WINDOW_SEED, "cm", 66, 141, 3),
    (2.5, "confirm", WINDOW_SEED, "cm", 78, 180, 3),
]


def read(file):
    return json.loads(file.read_text(encoding="utf8"))


def write(file, data):
    tmp = file.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False, ensure_ascii=False), encoding="utf8")
    tmp.replace(file)


def matched(file, ckpt):
    d = read(file)
    if d.get("ckpt") != str(ckpt) or d.get("guide_rule") != guide.RULE:
        raise ValueError(f"Different controller or guide rule in {file.name}")
    return d


def segment(ranges):
    return (ranges[0][1] - ranges[0][0]) if ranges else 0


def window(name, actor, config):
    speed, profile, seed, unit, lo, hi, step = config
    path = PROBE / f"beam_{name}_onnx_{profile}_{seed}_{speed:g}_{unit}_{lo}_{hi}_{step}.json"
    d = matched(path, actor)
    n = 10 if profile == "confirm" else 1
    if (d["name"], d["mode"], d["profile"], d["speed"], d["seed"], d["beam_top_m"], d["beam_bottom_m"]) != (
        name,
        "onnx",
        profile,
        speed,
        seed,
        0.30,
        0.28,
    ):
        raise ValueError("Unexpected deployed beam suite")
    points = range(lo, hi + 1, step)
    rows = d["rows"]
    expected = {(i, t) for t in points for i in range(n)}
    if len(rows) != len(expected) or {(r["scene"], r["button"]) for r in rows} != expected:
        raise ValueError("Incomplete beam grid")
    specs = tunnel_window.scenes(speed, profile, seed)
    for r in rows:
        if r["passed"] != tunnel_window.accepted(r) or any(r[k] != v for k, v in specs[r["scene"]].items()):
            raise ValueError("Beam result or held-out approach does not match")
    summary = tunnel_window.summarize(rows, step, unit)
    summary["file"] = path.name
    summary["perfect_span"] = segment(summary["all_pass"])
    summary["robust_span"] = segment(summary["nine_in_ten"])
    summary["mean_passed_span"] = mean(
        segment(tunnel_window.bands([r["button"] for r in rows if r["scene"] == i and r["passed"]], step))
        for i in range(n)
    )
    summary["successful_trials"] = sum(summary["passed"].values())
    summary["attempts"] = len(rows)
    return summary


def stair_band(name, sign, onnx):
    p = PROBE / f"band_{name}_onnx_{RANGE_SEED}_{sign}.json"
    doc = matched(p, onnx)
    speeds = [i / 10 for i in range(8, 15)]
    expected = descent_range.cases(speeds, [0.28], 10, RANGE_SEED, [sign])
    rows = doc["scenarios"]
    if not doc["cpu"] or not doc["onnx"] or doc["seed"] != RANGE_SEED or len(rows) != len(expected):
        raise ValueError("Unexpected stair profile")
    for row, ref in zip(rows, expected, strict=True):
        if any(row[k] != ref[k] for k in ("height_m", "vx_m_s", "course", "direction", "rep")) or list(
            row["spawn"]
        ) != list(ref["spawn"]):
            raise ValueError("Different stair grid")
        if row["gimbal"] != (row["gimbal_contact_s"] > 0):
            raise ValueError("Gimbal contact mismatch")
    groups = descent_range.grouped(rows)
    full = tunnel_window.bands([round(abs(r["vx"]) * 10) for r in groups if r["safe_tilt"] == 10], 1)
    return dict(
        file=p.name,
        passed=sum(r["passes"] for r in groups),
        clean=sum(r["safe_tilt"] for r in groups),
        best_run=segment(full) + int(bool(full)),
        all_pass_m_s=[[sign * a / 10, sign * b / 10] for a, b in full],
        safe_by_speed={r["vx"]: r["safe_tilt"] for r in groups},
        cases=len(rows),
    )


def comfort(h):
    # Saturate small excursions. Score fast posture changes even when total displacement is tiny.
    extent = max(h["peak_cm_max"], h["span_cm_max"])
    drift = math.exp(-max(0, extent - 4) / 7 - 0.03 * max(0, h["peak_cm"] - 2))
    shake = math.exp(-max(0, h["angular_change_deg_s_max"] - 0.15) / 1.5 - max(0, h["angular_rms_deg_s_max"] - 1) / 6)
    posture = math.exp(-max(0, h["z_std_mm_max"] - 0.8) / 4 - max(0, h["height_err_cm_max"] - 1) / 1.5)
    return 0.5 * drift + 0.3 * shake + 0.2 * posture


def timing_score(b, goal):
    return (
        0.50 * min(1, b["robust_span"] / goal)
        + 0.3 * min(1, b["perfect_span"] / goal)
        + 0.2 * min(1, b["mean_passed_span"] / goal)
    )


def evaluate(name):
    path = refine.source(name)
    official = selection.candidate(name, path)
    m = official["metrics"]
    folder = ROOT / "exports" / name
    deploy = folder / "policy.onnx"
    pt = matched(folder / "export_parity.json", path)
    if pt["model"] != name or pt["metrics"] != m or not deploy.exists() or not (folder / "policy_weights.h").exists():
        raise ValueError("Incomplete deployment")
    for key in ("onnx_max_abs", "c99_max_abs"):
        if not 0 <= pt[key] < 5e-5:
            raise ValueError("Unverified deployment parity")
    h = []
    for seed, noise in [(791873, 0.0), (560402, 0.25)]:
        r = matched(PROBE / f"handling_{name}_{seed}_{noise:g}.json", path)
        s = r["summary"]
        if (r["seed"], r["noise"]) != (seed, noise) or {k: g["cases"] for k, g in s.items()} != {
            "hold": 13,
            "jump_resume": 6,
            "reverse": 6,
            "spin_stop": 6,
        }:
            raise ValueError("Wrong handling cases")
        h.append(s)
    active = matched(PROBE / f"continue_{name}_481793.json", path)
    if active["seed"] != 481793 or len(active["scenarios"]) != 44:
        raise ValueError("Wrong incident scenarios")
    incident = refine.continuation.summary(active["scenarios"])
    no_move, hit, down = [incident[k] for k in ("release", "impact", "descent")]
    if (no_move["cases"], hit["cases"], down["cases"]) != (16, 12, 16):
        raise ValueError("Wrong recovery strata")
    nominal, slow, fast = [window(name, path, spec) for spec in BEAMS]
    fwd, rev = [stair_band(name, sign, deploy) for sign in (1, -1)]
    faults = sum(x["failed"] for s in h for x in s.values())
    issues = []
    if m["faults"] or faults:
        issues.append("motion_failure")
    if m["rise"] < 32 or no_move["resumed"] < 16 or no_move["original_failure"] or no_move["sustained_support"]:
        issues.append("prone_release")
    if m["rough_passed"] < 12 or m["grid_passed"] < 12:
        issues.append("mixed")
    if m["spin_min"] <= 11.5:
        issues.append("spin")
    if not nominal["perfect_span"] or not fast["robust_span"]:
        issues.append("manual_jump")
    if min(fwd["best_run"], rev["best_run"]) < 2 or m["lip_up"] < 5:
        issues.append("stairs")
    if not all("peak_cm_max" in s["hold"] for s in h):
        raise ValueError("No stable hold")
    hold = mean(comfort(x["hold"]) for x in h)
    stability = math.exp(-max(0, m["drift_max"] - 0.04) / 0.07 - max(0, m["drift_mean"] - 0.025) / 0.08)
    recovery = 0.52 * no_move["resumed"] / 16 + 0.22 * hit["resumed"] / 12 + 0.13 * down["resumed"] / 16
    recovery += 0.13 * math.exp(
        -0.15 * (hit["inverted"] + down["inverted"]) - 0.25 * (hit["crawl_1s"] + down["crawl_1s"])
    )
    stairs = 0.35 * mean(q["clean"] / q["cases"] for q in [fwd, rev]) + 0.15 * mean(
        q["best_run"] / 7 for q in [fwd, rev]
    )
    stairs += 0.20 * m["lip_up"] / 6 + 0.18 * sum(m["stairs_" + d] for d in ["up", "down", "reverse"]) / 30
    stairs += 0.07 * (m["lip_down"] + m["lip_reverse"]) / 12 + 0.05 * math.exp(-m["lip_risk"] / 0.25)
    jumps = (
        0.35 * min(1, m["stand_jump"] / 0.47)
        + 0.35 * min(1, m["moving_jump"] / 0.53)
        + 0.30 * math.exp(-max(0, m["latency"] - 0.24) / 0.10)
    )
    tunnel = 0.25 * min(1, nominal["perfect_span"] / 30) + 0.28 * timing_score(slow, 36) + 0.47 * timing_score(fast, 56)
    parts = dict(
        steady=0.65 * hold + 0.35 * stability,
        drive=official["parts"]["drive"],
        spin=official["parts"]["spin"],
        recover=recovery,
        stairs=stairs,
        jump=jumps,
        tunnel=tunnel,
        maps=(m["online"] / 28 + min(m["rough_passed"], m["grid_passed"]) / 12) / 2,
    )
    total = sum(x * GRADE[k] for k, x in parts.items())
    if not math.isfinite(total):
        raise ValueError("Nonfinite score")
    return dict(
        name=name,
        official=official["total"],
        metrics=m,
        parts=parts,
        total=total,
        flags=issues,
        handling_failures=faults,
        incident=incident,
        windows=dict(nominal=nominal, slow=slow, fast=fast),
        bands=dict(down=fwd, reverse=rev),
        path=str(deploy),
        stationary=[r["hold"] for r in h],
    )


def publish(names):
    # Keep archived specialist results outside the baseline worker. No new trial is started here.
    dest = PROBE / "practical.json"
    previous = read(dest) if dest.exists() else {}
    pool = set(names) | set(previous.get("ranked", {}))
    rows = {k: evaluate(k) for k in sorted(pool)}
    eligible = [r for r in rows.values() if not r["flags"]]
    top = max(eligible, key=lambda r: r["total"]) if eligible else None
    specialists = {key: max(rows.values(), key=lambda r: r["parts"][key])["name"] for key in GRADE}
    if top:
        nominal = top["windows"]["nominal"]
        band = nominal["all_pass"][0]
        ticks = list(range(band[0], band[1] + 1))
        center = nominal["middle"]
        # Player reads item zero. Keep the earlier coarse evaluation unmodified on disk.
        order = sorted(ticks, key=lambda t: abs(t - center))
        timing = dict(
            vx_cmd_m_s=2.5,
            beam_top_m=0.30,
            passed_press_s=[x / 100 for x in order],
            checked_center_s=center / 100,
            source=nominal["file"],
            all_pass_s=[[a / 100, b / 100] for a, b in nominal["all_pass"]],
        )
        write(Path(top["path"]).parent / "tunnel_eval.json", timing)
    doc = dict(
        rubric=RUBRIC,
        guide_rule=guide.RULE,
        time=time.time(),
        ranked=rows,
        recommended=top["name"] if top else None,
        specialists=specialists,
    )
    write(dest, doc)
    for name, r in rows.items():
        print(name, round(r["total"], 3), r["flags"], {k: round(x, 3) for k, x in r["parts"].items()})
    print("recommended", doc["recommended"], "specialists", specialists)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--names", nargs="+", required=True)
    a = p.parse_args()
    if (
        not V5.is_dir()
        or (ROOT / "STOP").exists()
        or any(not n.startswith("ctrl_") or Path(n).name != n for n in a.names)
    ):
        p.error("Select verified controller names in the active L40 workspace")
    publish(a.names)
