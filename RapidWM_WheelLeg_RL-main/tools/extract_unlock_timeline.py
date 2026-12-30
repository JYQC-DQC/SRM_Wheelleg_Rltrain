#!/usr/bin/env python3
"""从单次从零训练任务中提取各项能力的墙钟解锁时间线。

扫描训练日志目录中的 `train_log.csv` 与 `ckpt_iter_*.pt` 快照（由 `--save_snapshots` 保存），
执行（或复用已缓存的）确定性 CPU MuJoCo 评测，计算各项能力首次以零摔倒 100% 通过时的
精确迭代次数与墙钟时间：

  1. 平地速度跟踪与急停往返
  2. 小陀螺与连续变腿高
  3. 原地跳跃与连续双跳
  4. 高台盲下缓冲稳落
  5. 陡坡直上与坡上起跳
  6. 高速飞坡跨坑
  7. 连续缓阶梯通行
  8. 上/跳两级等高台阶（两级等高 · 间隔 80 cm）
  9. 跳跃跨越横板障碍（27×35 cm 横板）

用法示例：
  python tools/extract_unlock_timeline.py --log_dir logs/repro_wheelbipe_v14_2
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rapidwm_wheelleg.eval import evaluate_policy

CAPABILITY_GROUPS: tuple[dict, ...] = (
    {
        "id": "speed",
        "zh_name": "平地高速与急停往返",
        "scenarios": ("flat_stand", "flat_fwd_mid", "flat_fwd_max", "flat_bwd_max"),
    },
    {
        "id": "spin_height",
        "zh_name": "小陀螺与连续变腿高",
        "scenarios": ("flat_crouch", "flat_tall", "spin_mid", "spin_ultra", "spin_trans_fwd"),
    },
    {
        "id": "jump",
        "zh_name": "原地跳跃、双跳与助跑跳",
        "scenarios": ("jump_small", "jump_high", "jump_run", "jump_double"),
    },
    {
        "id": "drop",
        "zh_name": "高台盲下缓冲稳落",
        "scenarios": ("drop_step_15cm", "drop_step_24cm", "drop_step_32cm", "drop_step_40cm"),
        "scenario_prefix": "drop_step_",
    },
    {
        "id": "ramp",
        "zh_name": "24° 陡坡直上与坡上起跳",
        "scenarios": ("ramp_gentle_up", "ramp_steep_up", "ramp_steep_jump", "ramp_steep_down"),
    },
    {
        "id": "fly_ramp",
        "zh_name": "高速飞坡跨坑",
        "scenarios": ("fly_ramp_speed",),
        "min_dz_m": {"fly_ramp_speed": 0.30},
        "min_dist_m": {"fly_ramp_speed": 5.0},
    },
    {
        "id": "stairs",
        "zh_name": "连续缓阶梯通行",
        "scenarios": ("stair_gentle_up",),
    },
    {
        "id": "step_climb",
        "zh_name": "两级等高台阶跳跃（间隔 80 cm）",
        "scenarios": ("climb_2step_80cm_cmd",),
        "min_dz_m": {"climb_2step_80cm_cmd": 0.32},
        "min_dist_m": {"climb_2step_80cm_cmd": 3.0},
    },
    {
        "id": "beam_jump",
        "zh_name": "通道横板跨越（27×35 cm）",
        "scenarios": ("jump_beam",),
        "min_dist_m": {"jump_beam": 1.60},
    },
)


def _load_iter_times(csv_path: str) -> dict[int, float]:
    times: dict[int, float] = {}
    if not os.path.isfile(csv_path):
        return times
    with open(csv_path, encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        for row in reader:
            if len(row) < 2:
                continue
            try:
                times[int(float(row[0]))] = float(row[1])
            except ValueError:
                continue
    return times


def _resolve_z_stand(ev: dict, ckpt_path: str | None) -> float:
    """解析对应机型的站立基准高度 z_stand（m），用于小型机型按 terrain.py 同比例缩放越障验收门槛。"""
    if ev.get("z_stand") is not None:
        return float(ev["z_stand"])
    if ckpt_path and os.path.isfile(ckpt_path):
        try:
            import torch

            ck = torch.load(ckpt_path, map_location="cpu", weights_only=False)
            meta = ck.get("policy_meta") or {}
            if meta.get("z_stand") is not None:
                return float(meta["z_stand"])
        except Exception:
            pass
    robot_id = ev.get("robot")
    if robot_id:
        try:
            from rapidwm_wheelleg.config import load_robot_config

            cfg = load_robot_config(str(robot_id))
            h_lo, h_hi = cfg.commands.height_range
            return 0.5 * (float(h_lo) + float(h_hi))
        except Exception:
            pass
    return 0.30


def _scaled_thresholds(name: str, grp: dict, z_stand: float) -> tuple[float | None, float | None]:
    """按 terrain.py 同源比例因子缩放越障爬升与推进验收门槛（z_stand >= 0.27 m 保持 1:1 全尺寸基准）。"""
    min_dz = (grp.get("min_dz_m") or {}).get(name)
    min_dist = (grp.get("min_dist_m") or {}).get(name)
    if z_stand >= 0.27 or (min_dz is None and min_dist is None):
        return (float(min_dz) if min_dz is not None else None, float(min_dist) if min_dist is not None else None)

    if name == "fly_ramp_speed":
        sc = min(1.0, max(0.52, z_stand / 0.27))
        dz_s = float(min_dz) * sc if min_dz is not None else None
        dist_s = float(min_dist) * sc if min_dist is not None else None
        return dz_s, dist_s

    if name in ("climb_2step_80cm_cmd", "jump_beam"):
        sc = min(1.0, max(0.36, z_stand / 0.27))
        dz_s = float(min_dz) * sc if min_dz is not None else None
        dist_s = float(min_dist) * max(0.50, sc) if min_dist is not None else None
        return dz_s, dist_s

    return (float(min_dz) if min_dz is not None else None, float(min_dist) if min_dist is not None else None)


def _scenario_passed(sc_map: dict[str, dict], name: str, grp: dict, z_stand: float = 0.30) -> bool:
    s = sc_map.get(name)
    if s is None or bool(s.get("fell", True)):
        return False
    min_dz, min_dist = _scaled_thresholds(name, grp, z_stand)
    if min_dz is not None and float(s.get("dz_m", 0.0)) < min_dz:
        return False
    if min_dist is not None and float(s.get("dist_m", 0.0)) < min_dist:
        return False
    return True


def extract_timeline(log_dir: str, *, seconds: float = 5.0, device: str = "cpu", force_eval: bool = False) -> dict:
    iter_times = _load_iter_times(os.path.join(log_dir, "train_log.csv"))
    ckpt_by_iter: dict[int, str] = {}
    for p in sorted(glob.glob(os.path.join(log_dir, "ckpt_iter_*.pt"))):
        m = re.search(r"ckpt_iter_(\d+)\.pt$", p)
        if m:
            ckpt_by_iter[int(m.group(1))] = p
    eval_iters: set[int] = set(ckpt_by_iter.keys())
    for p in sorted(glob.glob(os.path.join(log_dir, "eval_iter_*.json"))):
        m = re.search(r"eval_iter_(\d+)\.json$", p)
        if m:
            eval_iters.add(int(m.group(1)))

    snapshots: list[dict] = []
    unlocks: dict[str, dict] = {}

    for it in sorted(eval_iters):
        ckpt_path = ckpt_by_iter.get(it)
        ev_json = os.path.join(log_dir, f"eval_iter_{it}.json")
        if os.path.isfile(ev_json) and not (force_eval and ckpt_path):
            with open(ev_json, encoding="utf-8") as fh:
                ev = json.load(fh)
        elif ckpt_path is not None:
            ev = evaluate_policy(ckpt_path, seconds=seconds, device=device)
            with open(ev_json, "w", encoding="utf-8") as fh:
                json.dump(ev, fh, indent=2)
        else:
            continue

        wall_s = float(iter_times.get(it, -1.0))
        z_stand = _resolve_z_stand(ev, ckpt_path)
        sc_map = {s["name"]: s for s in ev.get("scenarios", [])}
        cap_status = {}
        for grp in CAPABILITY_GROUPS:
            if "scenario_prefix" in grp:
                req = tuple(n for n in sc_map if n.startswith(grp["scenario_prefix"]))
            else:
                req = grp["scenarios"]
            ok = bool(req) and all(n in sc_map and _scenario_passed(sc_map, n, grp, z_stand=z_stand) for n in req)
            cap_status[grp["id"]] = ok
            if ok and grp["id"] not in unlocks:
                unlocks[grp["id"]] = {
                    "id": grp["id"],
                    "zh_name": grp["zh_name"],
                    "iteration": it,
                    "wall_s": round(wall_s, 2),
                    "wall_min": round(wall_s / 60.0, 2) if wall_s >= 0 else None,
                    "ckpt": os.path.basename(ckpt_path) if ckpt_path else os.path.basename(ev_json),
                }
        snapshots.append({
            "iteration": it,
            "wall_s": round(wall_s, 2),
            "num_passed": int(ev["num_scenarios"]) - int(ev["num_fell"]),
            "num_scenarios": int(ev["num_scenarios"]),
            "capabilities": cap_status,
        })

    timeline_ordered = []
    for grp in CAPABILITY_GROUPS:
        entry = unlocks.get(grp["id"])
        timeline_ordered.append(
            entry
            if entry is not None
            else {
                "id": grp["id"],
                "zh_name": grp["zh_name"],
                "iteration": None,
                "wall_s": None,
                "wall_min": None,
                "ckpt": None,
            }
        )

    out = {
        "log_dir": os.path.abspath(log_dir),
        "num_snapshots": len(snapshots),
        "timeline": timeline_ordered,
        "snapshots": snapshots,
    }
    out_path = os.path.join(log_dir, "unlock_timeline.json")
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    return out


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Extract single-run capability unlock timeline from training snapshots")
    p.add_argument("--log_dir", type=str, required=True)
    p.add_argument("--seconds", type=float, default=5.0)
    p.add_argument("--device", type=str, default="cpu")
    p.add_argument("--force_eval", action="store_true")
    args = p.parse_args(argv)
    res = extract_timeline(args.log_dir, seconds=args.seconds, device=args.device, force_eval=args.force_eval)
    print(f"\n=== 单模型能力解锁时间线 ({args.log_dir}) ===")
    for item in res["timeline"]:
        if item["iteration"] is not None:
            t_str = f"{item['wall_min']:.2f} 分钟 ({item['wall_s']:.1f}s) @ iter {item['iteration']}"
        else:
            t_str = "尚未完全解锁"
        print(f"  {item['zh_name']:24s} -> {t_str}")


if __name__ == "__main__":
    main()
