"""通用确定性 CPU MuJoCo 评估器（自动按机器人尺度缩放的平地与跳跃台阶评估套件）。"""

from __future__ import annotations

import argparse
import json
import math
import os

from dataclasses import replace

import mujoco
import numpy as np
import torch

from .assets import compile_robot_xml
from .command import JUMP_CMD_DIM, CommandLib, eval_scenarios_for_robot, inject_jump_pulse, inject_spin_translation
from .config import RobotConfig, load_robot_config, load_task_config, robot_config_from_dict
from .diff_fk import DiffFK
from .env_cpu import CpuWheelEnv
from .mdp import UniversalMDP
from .networks import POLICY_ARCHS, Policy
from .robot import RobotTopology, calibrate_reset_table
from .terrain import ArenaTerrain, build_arena_xml_for_robot


def load_policy_bundle(
    ckpt_path: str,
    robot_override: str | None = None,
    device: str | torch.device = "cpu",
) -> tuple[Policy, RobotConfig, dict]:
    """从任意 rapidwm_wheelleg 检查点加载 EMA 策略、内嵌 RobotConfig 与 policy_meta。"""
    ck = torch.load(ckpt_path, map_location=device, weights_only=False)
    meta = dict(ck.get("policy_meta") or {})
    if robot_override:
        robot_cfg = load_robot_config(robot_override)
    elif "robot_cfg" in ck:
        robot_cfg = robot_config_from_dict(ck["robot_cfg"])
    else:
        robot_cfg = load_robot_config("wheelbipe_v14_2")

    arch_name = str(meta.get("arch", "standard"))
    pi = Policy(
        obs_dim=int(meta["obs_dim"]),
        goal_dim=int(meta["goal_dim"]),
        act_dim=int(meta["act_dim"]),
        hist=int(meta.get("hist", 8)),
        **POLICY_ARCHS[arch_name],
    ).to(device)
    sd = ck.get("pi_ema", ck.get("pi", ck))
    pi.load_state_dict(sd)
    pi.eval()
    return pi, robot_cfg, ck


def build_jump_step_eval_suite(
    cfg: RobotConfig,
    z_stand: float,
    terrain: ArenaTerrain,
    jcfg: dict,
    steps: int = 250,
):
    clips, names, spawns, kinds = [], [], [], []
    vx_max = float(cfg.commands.vx_range[1])
    wz_max = float(cfg.commands.wz_range[1]) * 0.90
    h_lo, h_hi = cfg.commands.height_range
    h_crouch, h_land = jcfg["h_crouch"], jcfg["h_land"]
    pk_lo, pk_hi = jcfg["peak_range"]
    pk_mid = 0.5 * (pk_lo + pk_hi)

    def _add(name: str, kind: str, spawn: tuple[float, float, float], vx: float, wz: float, h: float, pulses: list[tuple[int, float]]):
        blk = torch.zeros(steps, JUMP_CMD_DIM)
        blk[:, 0], blk[:, 2], blk[:, 3] = vx, wz, h
        for t0, h_pk in pulses:
            inject_jump_pulse(blk, t0, h, h_pk, h_crouch=h_crouch, h_land=h_land)
        clips.append(blk)
        names.append(name)
        spawns.append(spawn)
        kinds.append(kind)

    _add("jump_small", "jump", (0.0, 0.0, 0.0), 0.0, 0.0, z_stand, [(40, pk_lo)])
    _add("jump_high", "jump", (0.0, 0.0, 0.0), 0.0, 0.0, z_stand, [(40, pk_hi)])
    _add("jump_run", "jump", (0.0, 0.0, 0.0), 0.6 * vx_max, 0.0, z_stand, [(45, pk_mid)])
    _add("jump_double", "jump", (0.0, 0.0, 0.0), 0.0, 0.0, z_stand, [(35, pk_mid), (135, pk_hi)])

    for plat in terrain.plateaus:
        _add(f"drop_{plat.name}_slow", "drop", (-0.10, plat.y_center, 0.0), 0.45 * vx_max, 0.0, z_stand, [])
        _add(f"drop_{plat.name}_fast", "drop", (-0.10, plat.y_center, 0.0), 0.80 * vx_max, 0.0, z_stand, [])

    p_ref = terrain.plateaus[min(2, len(terrain.plateaus) - 1)]
    _add("drop_yaw15", "drop", (-0.10, p_ref.y_center, math.radians(15.0)), 0.60 * vx_max, 0.0, z_stand, [])
    _add("drop_jump", "drop", (-0.10, p_ref.y_center, 0.0), 0.65 * vx_max, 0.0, z_stand, [(48, pk_mid)])

    _add("reg_stand", "reg", (0.0, 0.0, 0.0), 0.0, 0.0, z_stand, [])
    _add("reg_fwd", "reg", (0.0, 0.0, 0.0), 0.70 * vx_max, 0.0, z_stand, [])
    _add("reg_spin", "reg", (0.0, 0.0, 0.0), 0.0, wz_max, z_stand, [])
    _add("reg_crouch", "reg", (0.0, 0.0, 0.0), 0.0, 0.0, h_lo + 0.05 * (h_hi - h_lo), [])
    return torch.cat(clips, dim=0), [steps] * len(clips), names, spawns, kinds


def build_all_in_one_eval_suite(
    cfg: RobotConfig,
    z_stand: float,
    terrain: ArenaTerrain,
    jcfg: dict,
    steps: int = 250,
):
    """覆盖平地、小陀螺、跳跃、落差、坡道、楼梯与飞坡等场景的单策略综合评估套件。"""
    clips, names, spawns, kinds = [], [], [], []
    vx_max = float(cfg.commands.vx_range[1])
    wz_max = float(cfg.commands.wz_range[1]) * 0.90
    h_lo, h_hi = cfg.commands.height_range
    h_crouch, h_land = jcfg["h_crouch"], jcfg["h_land"]
    pk_lo, pk_hi = jcfg["peak_range"]
    pk_mid = 0.5 * (pk_lo + pk_hi)
    h_tall = h_hi - 0.08 * (h_hi - h_lo)
    dt = float(cfg.sim.control_dt)

    def _add(name: str, kind: str, spawn: tuple[float, float, float], vx: float, wz: float, h: float, pulses: list[tuple[int, float]]):
        blk = torch.zeros(steps, JUMP_CMD_DIM)
        blk[:, 0], blk[:, 2], blk[:, 3] = vx, wz, h
        for t0, h_pk in pulses:
            inject_jump_pulse(blk, t0, h, h_pk, h_crouch=h_crouch, h_land=h_land)
        clips.append(blk)
        names.append(name)
        spawns.append(spawn)
        kinds.append(kind)

    def _add_spin_trans(name: str, vx_w: float, vy_w: float, wz: float, h: float):
        blk = torch.zeros(steps, JUMP_CMD_DIM)
        inject_spin_translation(blk, 0, steps, vx_w, vy_w, wz, dt=dt)
        blk[:, 3] = h
        clips.append(blk)
        names.append(name)
        spawns.append((0.0, 0.0, 0.0))
        kinds.append("spin_trans")

    # 1) 高速平地运动与全高度包络（6 项）——朝向 -X（yaw=pi）驶入无障碍平地通道
    _add("flat_stand", "flat", (0.0, 0.0, 0.0), 0.0, 0.0, z_stand, [])
    _add("flat_fwd_mid", "flat", (-0.5, 0.0, math.pi), 0.65 * vx_max, 0.0, z_stand, [])
    _add("flat_fwd_max", "flat", (-0.5, 0.0, math.pi), vx_max, 0.0, z_stand, [])
    _add("flat_bwd_max", "flat", (-0.5, 0.0, 0.0), -0.90 * vx_max, 0.0, z_stand, [])
    _add("flat_crouch", "flat", (-0.5, 0.0, math.pi), 0.50 * vx_max, 0.0, h_lo + 0.05 * (h_hi - h_lo), [])
    _add("flat_tall", "flat", (-0.5, 0.0, math.pi), 0.50 * vx_max, 0.0, h_hi - 0.05 * (h_hi - h_lo), [])

    # 2) 小陀螺（中速与高速旋转）及自旋平移（3 项）
    _add("spin_mid", "spin", (0.0, 0.0, 0.0), 0.0, 0.55 * wz_max, z_stand, [])
    _add("spin_ultra", "spin", (0.0, 0.0, 0.0), 0.0, wz_max, z_stand, [])
    _add_spin_trans("spin_trans_fwd", -0.45 * vx_max, 0.0, 0.65 * wz_max, z_stand)

    # 3) 原地跳、行进跳与连续双跳（4 项）
    _add("jump_small", "jump", (0.0, 0.0, 0.0), 0.0, 0.0, z_stand, [(40, pk_lo)])
    _add("jump_high", "jump", (0.0, 0.0, 0.0), 0.0, 0.0, z_stand, [(40, pk_hi)])
    _add("jump_run", "jump", (-0.5, 0.0, math.pi), 0.55 * vx_max, 0.0, z_stand, [(45, pk_mid)])
    _add("jump_double", "jump", (0.0, 0.0, 0.0), 0.0, 0.0, z_stand, [(35, pk_mid), (135, pk_hi)])

    # 4) 4 级按机器人尺度缩放的高台盲下缓冲（15–40 cm，4 项）
    for plat in terrain.plateaus[: len(jcfg["step_heights"])]:
        _add(f"drop_{plat.name}", "drop", (-0.10, plat.y_center, 0.0), 0.55 * vx_max, 0.0, z_stand, [])

    # 5) 坡道通行（10° 缓坡、24° 陡坡直上、陡坡起跳与陡坡下行，4 项）
    _add("ramp_gentle_up", "ramp", (-0.80, 14.5, 0.0), 0.55 * vx_max, 0.0, z_stand, [])
    _add("ramp_steep_up", "ramp", (-0.80, -14.5, 0.0), 0.55 * vx_max, 0.0, z_stand, [])
    _add("ramp_steep_jump", "ramp", (-0.80, -14.5, 0.0), 0.55 * vx_max, 0.0, z_stand, [(55, pk_mid)])
    steep_r = next((r for r in terrain.ramps if r.name == "ramp_steep_up"), None)
    x_crest = (steep_r.x_end + 0.65) if steep_r is not None else 2.0
    _add("ramp_steep_down", "ramp", (x_crest, -14.5, 0.0), 0.45 * vx_max, 0.0, z_stand, [])

    # 6) 连续缓阶梯、飞坡跨坑、两级等高台阶跳跃（80 cm 踏面）及横板跨越（4 项）
    _add("stair_gentle_up", "stair", (-0.80, 19.5, 0.0), 0.45 * vx_max, 0.0, h_tall, [])
    _add("fly_ramp_speed", "fly", (-2.10, 40.0, 0.0), 0.90 * vx_max, 0.0, z_stand, [])
    _add("climb_2step_80cm_cmd", "climb", (-1.15, 45.5, 0.0), 0.55 * vx_max, 0.0, z_stand, [(15, pk_hi), (50, pk_hi)])
    _add("jump_beam", "beam", (-1.35, -45.5, 0.0), 0.60 * vx_max, 0.0, z_stand, [(26, pk_hi)])

    return torch.cat(clips, dim=0), [steps] * len(clips), names, spawns, kinds


@torch.no_grad()
def evaluate_policy(
    ckpt_path: str,
    seconds: float = 5.0,
    push_vel: float = 0.0,
    robot_override: str | None = None,
    device: str = "cpu",
) -> dict:
    pi, robot_cfg, ck = load_policy_bundle(ckpt_path, robot_override=robot_override, device=device)
    meta = dict(ck.get("policy_meta") or {})
    task_name = str((ck.get("task_cfg") or {}).get("name", "flat"))
    task_cfg = load_task_config(task_name)
    goal_frames = int(meta.get("goal_frames", 5))

    flat_xml = compile_robot_xml(robot_cfg)
    base_mj = mujoco.MjModel.from_xml_path(flat_xml)
    topo = RobotTopology.from_mj_model(base_mj, robot_cfg)
    table = calibrate_reset_table(base_mj, robot_cfg, topo)
    q_def = np.array(meta.get("q_default_leg", table.q_default_leg.tolist()), dtype=np.float32)
    z_stand = float(meta.get("z_stand", table.z_stand))
    steps = int(round(seconds / robot_cfg.sim.control_dt))

    if task_cfg.use_terrain:
        jcfg = robot_cfg.resolved_jump(z_stand, topo.chassis_bottom_offset)
        xml_path = build_arena_xml_for_robot(
            robot_cfg, jcfg["step_heights"], terrain_mode=task_cfg.terrain_mode, z_stand=z_stand
        )
        terrain = ArenaTerrain.from_step_heights(
            jcfg["step_heights"],
            device=device,
            terrain_mode=task_cfg.terrain_mode,
            z_stand=z_stand,
            wheel_radius=robot_cfg.wheel_radius,
        )
        suite_fn = build_all_in_one_eval_suite if task_cfg.terrain_mode == "all" else build_jump_step_eval_suite
        cmd_cat, lens, names, spawns, _ = suite_fn(robot_cfg, z_stand, terrain, jcfg, steps=steps + 5)
        cmd_lib = CommandLib(cmd_cat, lens, device=device, names=names)
    else:
        xml_path = flat_xml
        terrain = None
        spawns = None
        cmds, names = eval_scenarios_for_robot(robot_cfg, z_stand)
        cmd_lib = CommandLib.fixed(cmds, device=device, frames=steps + 5, names=names)

    fk = DiffFK.from_mj_model(base_mj, topo, device=device)
    mdp = UniversalMDP(robot_cfg, task_cfg, topo, fk, cmd_lib, q_default_leg=q_def, z_stand=z_stand, device=device, terrain=terrain)
    env = CpuWheelEnv(
        num_envs=len(names),
        robot_cfg=robot_cfg,
        xml_path=xml_path,
        topo=topo,
        reset_table=table,
        cmd=cmd_lib,
        mdp=mdp,
        device=device,
        eval_mode=True,
        randomize=False,
        terrain=terrain,
        eval_spawns=spawns,
    )
    if push_vel > 0.0:
        env.dr = replace(robot_cfg.dr, push_vel_xy=float(push_vel), push_ang_xy=float(push_vel))
        env.push_every = max(1, int(round(1.5 / robot_cfg.sim.control_dt)))

    N = len(names)
    obs_ring = env.observe(add_noise=False).unsqueeze(1).repeat(1, pi.hist, 1)
    S_init = env.state()
    p_init_xy = S_init[0][:, :2].clone()
    hg_init = (
        terrain.ground_height(S_init[0][:, 0], S_init[0][:, 1]).clone()
        if terrain is not None
        else torch.zeros(N, device=device)
    )
    hg_max = hg_init.clone()
    dist_max = torch.zeros(N, device=device)
    fell = torch.zeros(N, dtype=torch.bool, device=device)
    ret_sum = torch.zeros(N, device=device)
    vx_err = torch.zeros(N, device=device)
    wz_err = torch.zeros(N, device=device)
    h_err = torch.zeros(N, device=device)
    live = torch.zeros(N, device=device)

    for _ in range(steps):
        o = env.observe(add_noise=False)
        obs_ring = torch.cat((obs_ring[:, 1:], o.unsqueeze(1)), dim=1)
        g = cmd_lib.goal(env.f, goal_frames)
        raw_act = pi(obs_ring, g)
        act = torch.clamp(raw_act, -robot_cfg.commands.action_clip, robot_cfg.commands.action_clip)
        out = env.step(act)
        S1 = env.state()
        _, parts = mdp.reward(S1, env.f, act, out["a_prev"], terms=True)
        alive = (~fell).float()
        ret_sum += out["r"] * alive
        vx_err += parts["e_lin"].abs() * alive
        wz_err += parts["e_ang"].abs() * alive
        h_err += parts["e_height"].abs() * alive
        live += alive
        if terrain is not None:
            hg_now = terrain.ground_height(S1[0][:, 0], S1[0][:, 1])
            hg_max = torch.where(~fell, torch.maximum(hg_max, hg_now), hg_max)
        d_now = (S1[0][:, :2] - p_init_xy).norm(dim=-1)
        dist_max = torch.where(~fell, torch.maximum(dist_max, d_now), dist_max)
        fell |= out["term"] | mdp.fall_condition(S1)

    results = []
    for i, name in enumerate(names):
        st = max(float(live[i].item()), 1.0)
        results.append(
            {
                "name": name,
                "fell": bool(fell[i].item()),
                "steps": int(live[i].item()),
                "norm_ret": float(ret_sum[i].item() / (st * mdp.max_step_reward)),
                "mae_vx": float(vx_err[i].item() / st),
                "mae_wz": float(wz_err[i].item() / st),
                "mae_h": float(h_err[i].item() / st),
                "dz_m": float((hg_max[i] - hg_init[i]).item()),
                "dist_m": float(dist_max[i].item()),
            }
        )

    return {
        "ckpt": ckpt_path,
        "robot": robot_cfg.id,
        "task": task_cfg.name,
        "z_stand": round(float(z_stand), 4),
        "iteration": int(ck.get("iteration", -1)),
        "push_vel": float(push_vel),
        "num_scenarios": N,
        "num_fell": int(fell.sum().item()),
        "mean_norm_ret": float(np.mean([r["norm_ret"] for r in results])),
        "mean_mae_vx": float(np.mean([r["mae_vx"] for r in results])),
        "mean_mae_wz": float(np.mean([r["mae_wz"] for r in results])),
        "mean_mae_h": float(np.mean([r["mae_h"] for r in results])),
        "scenarios": results,
    }


@torch.no_grad()
def evaluate_recovery(
    ckpt_path: str,
    seconds: float = 3.5,
    robot_override: str | None = None,
    device: str = "cpu",
) -> dict:
    """评估从多种倾倒/翻转姿态（俯仰 ±85°/+120°、横滚 ±65°/+90° 及倒扣）自主起身恢复的能力。"""
    from .sim_base import _euler_zyx_to_quat

    pi, robot_cfg, ck = load_policy_bundle(ckpt_path, robot_override=robot_override, device=device)
    meta = dict(ck.get("policy_meta") or {})
    task_name = str((ck.get("task_cfg") or {}).get("name", "all_in_one"))
    task_cfg = load_task_config(task_name)
    goal_frames = int(meta.get("goal_frames", 5))
    cmd_dim = int(meta.get("cmd_dim", task_cfg.cmd_dim))

    flat_xml = compile_robot_xml(robot_cfg)
    base_mj = mujoco.MjModel.from_xml_path(flat_xml)
    topo = RobotTopology.from_mj_model(base_mj, robot_cfg)
    table = calibrate_reset_table(base_mj, robot_cfg, topo)
    q_def = np.array(meta.get("q_default_leg", table.q_default_leg.tolist()), dtype=np.float32)
    z_stand = float(meta.get("z_stand", table.z_stand))
    steps = int(round(seconds / robot_cfg.sim.control_dt))

    cases = (
        ("rec_pitch_fwd_85", 0.0, math.radians(85.0), 0.21),
        ("rec_pitch_bwd_85", 0.0, math.radians(-85.0), 0.21),
        ("rec_pitch_fwd_120", 0.0, math.radians(120.0), 0.23),
        ("rec_roll_L_65", math.radians(65.0), 0.0, 0.21),
        ("rec_roll_R_65", math.radians(-65.0), 0.0, 0.21),
        ("rec_roll_L_90", math.radians(90.0), 0.0, 0.22),
        ("rec_inverted_p165", 0.0, math.radians(165.0), 0.30),
        ("rec_inverted_r175", math.radians(175.0), 0.0, 0.30),
    )
    N = len(cases)
    row = [0.0, 0.0, 0.0, z_stand, 0.0] if cmd_dim == JUMP_CMD_DIM else [0.0, 0.0, 0.0, z_stand]
    cmd_lib = CommandLib.fixed([row for _ in range(N)], device=device, frames=steps + 5, names=[c[0] for c in cases])
    fk = DiffFK.from_mj_model(base_mj, topo, device=device)
    mdp = UniversalMDP(robot_cfg, task_cfg, topo, fk, cmd_lib, q_default_leg=q_def, z_stand=z_stand, device=device)
    env = CpuWheelEnv(
        num_envs=N, robot_cfg=robot_cfg, xml_path=flat_xml, topo=topo, reset_table=table,
        cmd=cmd_lib, mdp=mdp, device=device, eval_mode=True, randomize=False, recovery_mode=True,
    )
    rolls = torch.tensor([c[1] for c in cases], dtype=torch.float32, device=device)
    pitches = torch.tensor([c[2] for c in cases], dtype=torch.float32, device=device)
    yaws = torch.zeros(N, dtype=torch.float32, device=device)
    rpos = torch.zeros(N, 3, device=device)
    rpos[:, 2] = torch.tensor([c[3] for c in cases], dtype=torch.float32, device=device)
    rquat = _euler_zyx_to_quat(rolls, pitches, yaws)
    q_stand = torch.tensor(table.q_stand, dtype=torch.float32, device=device).unsqueeze(0).expand(N, -1)
    env._apply_masked_reset_to_sim(
        torch.ones(N, dtype=torch.bool, device=device), rpos, rquat, torch.zeros(N, 3, device=device),
        torch.zeros(N, 3, device=device), q_stand, torch.zeros(N, topo.nj, device=device),
    )

    obs_ring = env.observe(add_noise=False).unsqueeze(1).repeat(1, pi.hist, 1)
    rec_step = torch.full((N,), -1, dtype=torch.long, device=device)
    hold_cnt = torch.zeros(N, dtype=torch.long, device=device)
    h_min_ok = max(0.18, robot_cfg.commands.height_range[0] - 0.02)
    for k in range(steps):
        o = env.observe(add_noise=False)
        obs_ring = torch.cat((obs_ring[:, 1:], o.unsqueeze(1)), dim=1)
        g = cmd_lib.goal(env.f, goal_frames)
        act = torch.clamp(pi(obs_ring, g), -robot_cfg.commands.action_clip, robot_cfg.commands.action_clip)
        env.step(act)
        S1 = env.state()
        ok_now = (S1[1][:, 2, 2] >= 0.90) & (S1[0][:, 2] >= h_min_ok)
        hold_cnt = torch.where(ok_now, hold_cnt + 1, torch.zeros_like(hold_cnt))
        newly = (rec_step < 0) & (hold_cnt >= 10)
        rec_step = torch.where(newly, torch.full_like(rec_step, k + 1), rec_step)

    S_end = env.state()
    results = []
    for i, (name, _, _, _) in enumerate(cases):
        rs = int(rec_step[i].item())
        tilt_end = math.degrees(math.acos(max(-1.0, min(1.0, float(S_end[1][i, 2, 2].item())))))
        results.append({
            "name": name,
            "recovered": rs > 0 and tilt_end <= 25.0,
            "recovery_time_s": round(rs * robot_cfg.sim.control_dt, 2) if rs > 0 else -1.0,
            "final_tilt_deg": round(tilt_end, 1),
            "final_z": round(float(S_end[0][i, 2].item()), 3),
        })
    return {
        "ckpt": ckpt_path,
        "robot": robot_cfg.id,
        "num_cases": N,
        "num_recovered": sum(1 for r in results if r["recovered"]),
        "cases": results,
    }


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Universal deterministic CPU MuJoCo evaluator")
    p.add_argument("--ckpt", type=str, required=True)
    p.add_argument("--robot", type=str, default=None, help="Optional robot TOML override")
    p.add_argument("--seconds", type=float, default=5.0)
    p.add_argument("--push_vel", type=float, default=0.0)
    p.add_argument("--eval-recovery", action="store_true", help="Run 6-pose fall-recovery benchmark")
    p.add_argument("--out_json", type=str, default=None)
    args = p.parse_args(argv)

    if args.eval_recovery:
        rec = evaluate_recovery(args.ckpt, seconds=min(args.seconds, 5.0), robot_override=args.robot)
        print(f"\n[RECOVERY] robot={rec['robot']} recovered={rec['num_recovered']}/{rec['num_cases']}")
        for r in rec["cases"]:
            print(f"  {r['name']:18s} ok={str(r['recovered']):5s} t={r['recovery_time_s']:5.2f}s end_tilt={r['final_tilt_deg']:5.1f}deg z={r['final_z']:.3f}m")
        if args.out_json:
            os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
            with open(args.out_json, "w", encoding="utf-8") as fh:
                json.dump(rec, fh, indent=2)
        return

    summary = evaluate_policy(args.ckpt, seconds=args.seconds, push_vel=args.push_vel, robot_override=args.robot)
    print(
        f"\n[EVAL] robot={summary['robot']} task={summary['task']} iter={summary['iteration']} "
        f"fell={summary['num_fell']}/{summary['num_scenarios']} norm_ret={summary['mean_norm_ret']:.3f} "
        f"mae_vx={summary['mean_mae_vx']:.3f}m/s mae_wz={summary['mean_mae_wz']:.3f}rad/s "
        f"mae_h={summary['mean_mae_h'] * 1000:.1f}mm"
    )
    for r in summary["scenarios"]:
        print(
            f"  {r['name']:24s} fell={str(r['fell']):5s} ret={r['norm_ret']:+6.3f} "
            f"vx={r['mae_vx']:.3f} wz={r['mae_wz']:.3f} h={r['mae_h'] * 1000:.1f}mm "
            f"dz={r['dz_m']*100:+5.1f}cm d={r['dist_m']:.2f}m"
        )
    if args.out_json:
        os.makedirs(os.path.dirname(os.path.abspath(args.out_json)), exist_ok=True)
        with open(args.out_json, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=2)


if __name__ == "__main__":
    main()
