#!/usr/bin/env python3
"""通用 MuJoCo 3D 手柄与键盘遥操作运行器，支持任意已训练的 rapidwm_wheelleg 检查点。"""

from __future__ import annotations

import argparse
import math
import queue
import time
from dataclasses import dataclass, replace

import mujoco
import mujoco.viewer
import numpy as np
import torch

from .assets import compile_robot_xml
from .command import JUMP_CMD_DIM, CommandLib, inject_jump_pulse
from .config import load_task_config
from .diff_fk import DiffFK
from .env_cpu import CpuWheelEnv
from .eval import load_policy_bundle
from .gamepad import LinuxJoystick, StickReading, TeleopCommand, TeleopConfig, TeleopMapper, probe_gamepad_cli
from .mdp import UniversalMDP
from .networks import POLICY_ARCHS, Policy
from .robot import RobotTopology, calibrate_reset_table
from .rotations import mv3
from .terrain import ArenaTerrain, build_arena_xml_for_robot


def build_goal_tensor(
    vx: float,
    wz: float,
    height: float,
    goal_frames: int,
    cmd_dim: int,
    future_override: list[tuple[float, float]] | None = None,
    vy: float = 0.0,
    spin_translate_yaw: float | None = None,
    dt: float = 0.02,
) -> torch.Tensor:
    rows = []
    for k in range(goal_frames):
        hk, jk = height, 0.0
        if future_override:
            hk, jk = future_override[min(k, len(future_override) - 1)]
        if spin_translate_yaw is not None:
            ang = -(spin_translate_yaw + (k + 1) * wz * dt)
            c, s = math.cos(ang), math.sin(ang)
            vx_k = vx * c - vy * s
            vy_k = vx * s + vy * c
        else:
            vx_k, vy_k = vx, vy
        rows.append([vx_k, vy_k, wz, hk, jk] if cmd_dim == JUMP_CMD_DIM else [vx_k, vy_k, wz, hk])
    return torch.tensor(rows, dtype=torch.float32).reshape(1, goal_frames * cmd_dim)


def _resolve_spin_active(spin_translate: bool, vx: float, vy: float, wz: float) -> bool:
    """仅在显式开启自旋平移开关且转速足够时进入世界系自旋平移，不干扰常规转向。"""
    del vx, vy
    return bool(spin_translate and abs(wz) >= 1.5)


class UniversalPolicyRunner:
    """单机器人 CPU MuJoCo 运行器，从检查点还原编译 XML、辅助弹簧、PMSM 电机与默认关节角 q_default。"""

    def __init__(
        self,
        ckpt_path: str,
        robot_override: str | None = None,
        use_arena: bool = False,
        arena_mode: str | None = None,
        spawn: tuple[float, float, float] | None = None,
        device: str = "cpu",
    ):
        self.device = torch.device(device)
        self.pi, self.robot_cfg, self.ck = load_policy_bundle(ckpt_path, robot_override=robot_override, device=self.device)
        meta = dict(self.ck.get("policy_meta") or {})
        task_name = str((self.ck.get("task_cfg") or {}).get("name", "flat"))
        self.task_cfg = load_task_config(task_name)
        self.goal_frames = int(meta.get("goal_frames", 5))
        self.cmd_dim = int(meta.get("cmd_dim", self.task_cfg.cmd_dim))

        flat_xml = compile_robot_xml(self.robot_cfg)
        base_mj = mujoco.MjModel.from_xml_path(flat_xml)
        self.topo = RobotTopology.from_mj_model(base_mj, self.robot_cfg)
        self.table = calibrate_reset_table(base_mj, self.robot_cfg, self.topo)
        self.q_default_leg = np.array(meta.get("q_default_leg", self.table.q_default_leg.tolist()), dtype=np.float32)
        self.z_stand = float(meta.get("z_stand", self.table.z_stand))
        self.jcfg = self.robot_cfg.resolved_jump(self.z_stand, self.topo.chassis_bottom_offset)

        want_arena = bool(use_arena or arena_mode is not None or self.task_cfg.use_terrain)
        if want_arena:
            t_mode = arena_mode or (self.task_cfg.terrain_mode if self.task_cfg.terrain_mode != "none" else "all")
            self.xml_path = build_arena_xml_for_robot(
                self.robot_cfg, self.jcfg["step_heights"], terrain_mode=t_mode, z_stand=self.z_stand
            )
            self.terrain = ArenaTerrain.from_step_heights(
                self.jcfg["step_heights"],
                device=self.device,
                terrain_mode=t_mode,
                z_stand=self.z_stand,
                wheel_radius=self.robot_cfg.wheel_radius,
            )
        else:
            self.xml_path = flat_xml
            self.terrain = None

        dummy = [0.0, 0.0, 0.0, self.z_stand, 0.0] if self.cmd_dim == JUMP_CMD_DIM else [0.0, 0.0, 0.0, self.z_stand]
        cmd_lib = CommandLib.fixed([dummy], device=self.device, frames=100, names=["teleop"])
        fk = DiffFK.from_mj_model(base_mj, self.topo, device=self.device)
        self.mdp = UniversalMDP(
            self.robot_cfg, self.task_cfg, self.topo, fk, cmd_lib,
            q_default_leg=self.q_default_leg, z_stand=self.z_stand,
            device=self.device, terrain=self.terrain,
        )
        eval_spawns = [spawn] if spawn is not None else None
        self.env = CpuWheelEnv(
            num_envs=1,
            robot_cfg=self.robot_cfg,
            xml_path=self.xml_path,
            topo=self.topo,
            reset_table=self.table,
            cmd=cmd_lib,
            mdp=self.mdp,
            device=self.device,
            eval_mode=True,
            randomize=False,
            terrain=self.terrain,
            eval_spawns=eval_spawns,
        )
        self.model = self.env.models[0]
        self.data = self.env.datas[0]
        self.obs_ring = self.env.observe(add_noise=False).unsqueeze(1).repeat(1, self.pi.hist, 1)
        self.jump_queue: list[tuple[float, float]] = []
        self.sim_time = 0.0

    def reset(self) -> None:
        self.env.reset()
        o0 = self.env.observe(add_noise=False)
        self.obs_ring = o0.unsqueeze(1).repeat(1, self.pi.hist, 1)
        self.jump_queue.clear()
        self.sim_time = 0.0

    def set_spawn(self, spawn: tuple[float, float, float]) -> None:
        self.env._eval_spawns_t = torch.tensor([spawn], dtype=torch.float32, device=self.device)
        self.reset()

    def trigger_jump(self, h_base: float) -> bool:
        if self.cmd_dim != JUMP_CMD_DIM or self.jump_queue:
            return False
        blk = torch.zeros(60, JUMP_CMD_DIM)
        pk = 0.5 * (self.jcfg["peak_range"][0] + self.jcfg["peak_range"][1])
        end_t = inject_jump_pulse(blk, 0, h_base, pk, h_crouch=self.jcfg["h_crouch"], h_land=self.jcfg["h_land"])
        self.jump_queue = [(float(blk[i, 3]), float(blk[i, 4])) for i in range(end_t)]
        return True

    def apply_push(self, vel_xy: float = 0.45) -> tuple[float, float]:
        ang = float(torch.rand(1).item() * 2.0 * math.pi)
        dv = torch.tensor([[vel_xy * math.cos(ang), vel_xy * math.sin(ang), 0.0]], device=self.device)
        dw = torch.tensor([[vel_xy * math.sin(ang), -vel_xy * math.cos(ang), 0.0]], device=self.device)
        self.env._apply_masked_velocity_push(torch.tensor([True], device=self.device), dv, dw)
        return float(dv[0, 0]), float(dv[0, 1])

    @torch.no_grad()
    def step(self, cmd: TeleopCommand, spin_translate: bool = False) -> dict:
        o = self.env.observe(add_noise=False)
        self.obs_ring = torch.cat((self.obs_ring[:, 1:], o.unsqueeze(1)), dim=1)
        future = self.jump_queue[: self.goal_frames] if self.jump_queue else None
        if self.jump_queue:
            self.jump_queue.pop(0)
        p_cur, R_cur, _, _, _, _ = self.env.state()
        spin_active = _resolve_spin_active(spin_translate, cmd.vx, cmd.vy, cmd.wz)
        yaw_now = (
            math.atan2(float(R_cur[0, 1, 0].item()), float(R_cur[0, 0, 0].item()))
            if spin_active
            else None
        )
        goal = build_goal_tensor(
            cmd.vx,
            cmd.wz,
            cmd.height,
            self.goal_frames,
            self.cmd_dim,
            future_override=future,
            vy=(cmd.vy if spin_active else 0.0),
            spin_translate_yaw=yaw_now,
            dt=self.robot_cfg.sim.control_dt,
        ).to(self.device)
        raw_act = self.pi(self.obs_ring, goal)
        mode = "loco"

        act = torch.clamp(raw_act, -self.robot_cfg.commands.action_clip, self.robot_cfg.commands.action_clip)
        out = self.env.step(act)
        self.sim_time += self.robot_cfg.sim.control_dt

        p, R, v_w, w_w, _, _ = self.env.state()
        Rt = R.transpose(-1, -2)
        v_b, w_b = mv3(Rt, v_w)[0], mv3(Rt, w_w)[0]
        return {
            "t": self.sim_time,
            "vx": float(v_b[0].item()),
            "wz": float(w_b[2].item()),
            "height": float(self.mdp.relative_height(p)[0].item()),
            "tilt_deg": math.degrees(math.acos(max(-1.0, min(1.0, float(R[0, 2, 2].item()))))),
            "fell": bool(out["term"][0].item()),
            "mode": mode,
        }


def run_headless(
    ckpt_path: str,
    seconds: float = 2.0,
    robot_override: str | None = None,
    arena_mode: str | None = None,
    quiet: bool = False,
) -> dict:
    runner = UniversalPolicyRunner(ckpt_path, robot_override=robot_override, arena_mode=arena_mode)
    cfg = runner.robot_cfg
    mapper = TeleopMapper(
        TeleopConfig(vx_range=cfg.commands.vx_range, wz_range=cfg.commands.wz_range, height_range=cfg.commands.height_range, nominal_height=runner.z_stand)
    )
    dt = cfg.sim.control_dt
    steps = int(round(seconds / dt))
    fell = False
    for k in range(steps):
        cmd = mapper.update(StickReading(ry=-0.5 if k > 25 else 0.0), dt)
        info = runner.step(cmd)
        fell = fell or info["fell"]
        if not quiet and (k % 25 == 0 or k == steps - 1):
            print(f"t={info['t']:5.2f}s vx={info['vx']:+.2f} wz={info['wz']:+.2f} h={info['height']:.3f} tilt={info['tilt_deg']:.1f}deg")
    return {"robot": cfg.id, "steps": steps, "fell": fell}


@dataclass
class _GuiState:
    paused: bool = False
    spin_translate: bool = False


def _resolve_arena_mode(args: argparse.Namespace) -> str | None:
    if args.arena_all:
        return "all"
    return "step" if args.arena else None


def run_gui(args: argparse.Namespace) -> int:
    # 单线程运行 PyTorch，避免 batch=1 CPU 推理时的 OpenMP 同步抖动（延迟约降低 20%）
    torch.set_num_threads(1)
    arena_mode = _resolve_arena_mode(args)
    runner = UniversalPolicyRunner(
        args.ckpt,
        robot_override=args.robot,
        use_arena=args.arena,
        arena_mode=arena_mode,
    )
    cfg = runner.robot_cfg
    h_span = cfg.commands.height_range[1] - cfg.commands.height_range[0]
    mapper = TeleopMapper(
        TeleopConfig(
            vx_range=cfg.commands.vx_range,
            wz_range=cfg.commands.wz_range,
            height_range=cfg.commands.height_range,
            nominal_height=runner.z_stand,
            height_rate=max(0.08, 0.55 * h_span),
            vx_scale=float(args.vx_scale),
            wz_drive_max=float(args.wz_max),
            expo=float(args.expo),
            stick_mode=args.stick_mode,
        )
    )
    js = LinuxJoystick(device=args.js_dev)
    key_q: queue.SimpleQueue[int] = queue.SimpleQueue()
    state = _GuiState()
    dt = cfg.sim.control_dt

    print(
        f"[play_gamepad] robot={cfg.id} arena={arena_mode or 'flat'} ckpt={args.ckpt} "
        f"mode={args.stick_mode} joy={'ON:' + js.name if js.connected else 'keyboard'}"
    )
    try:
        with mujoco.viewer.launch_passive(runner.model, runner.data, key_callback=key_q.put) as viewer:
            viewer.cam.type = mujoco.mjtCamera.mjCAMERA_TRACKING
            viewer.cam.trackbodyid = runner.topo.root_body_id
            viewer.cam.distance = max(1.0, runner.z_stand * 5.5)
            viewer.cam.azimuth = 145
            viewer.cam.elevation = -15
            last_wall = time.perf_counter()
            sim_accum = 0.0
            step_dt_wall = dt / max(args.speed, 0.05)
            render_dt = 1.0 / 30.0
            last_render = 0.0
            while viewer.is_running():
                while not key_q.empty():
                    kk = key_q.get_nowait()
                    if kk == 32:
                        state.paused = not state.paused
                    elif kk == 82:
                        runner.reset(); mapper.reset()
                    elif kk == 80:
                        runner.apply_push(args.push_vel)
                    elif kk == 88:
                        mapper.zero_velocity()
                    elif kk == 74:
                        runner.trigger_jump(mapper.height)
                    elif kk == 84:
                        state.spin_translate = not state.spin_translate
                        print(f"[play_gamepad] spin_translate={'ON' if state.spin_translate else 'OFF'}")
                    elif kk == 87:
                        mapper.nudge_kb(dvx=0.15)
                    elif kk == 83:
                        mapper.nudge_kb(dvx=-0.15)
                    elif kk == 65:
                        mapper.nudge_kb(dwz=0.8)
                    elif kk == 68:
                        mapper.nudge_kb(dwz=-0.8)
                    elif kk == 81:
                        mapper.nudge_kb(dheight=-0.025)
                    elif kk == 69:
                        mapper.nudge_kb(dheight=0.025)
                conn = js.poll()
                for act in js.pressed_actions():
                    if act == "start":
                        state.paused = not state.paused
                    elif act == "back":
                        runner.reset(); mapper.reset()
                    elif act == "push":
                        runner.apply_push(args.push_vel)
                    elif act == "zero_vel":
                        mapper.zero_velocity()
                    elif act == "reset_h":
                        mapper.reset_height()
                    elif act == "jump":
                        runner.trigger_jump(mapper.height)
                now = time.perf_counter()
                sim_accum = min(sim_accum + (now - last_wall), 3.0 * step_dt_wall)
                last_wall = now
                if not state.paused:
                    n_sub = max(1, int(sim_accum / step_dt_wall)) if sim_accum >= step_dt_wall else 0
                    for _ in range(n_sub):
                        cmd = mapper.update(js.sticks() if conn else StickReading(), dt, spin_mode=state.spin_translate)
                        if state.spin_translate and abs(cmd.wz) < 2.0:
                            wz_auto = min(5.5, 0.75 * cfg.commands.wz_range[1])
                            cmd = TeleopCommand(vx=cmd.vx, vy=cmd.vy, wz=wz_auto, height=cmd.height, jump=cmd.jump)
                        runner.step(cmd, spin_translate=state.spin_translate)
                        sim_accum -= step_dt_wall
                else:
                    sim_accum = 0.0
                now_r = time.perf_counter()
                if now_r - last_render >= render_dt:
                    viewer.sync()
                    last_render = now_r
                sl = step_dt_wall - sim_accum
                if sl > 0.001:
                    time.sleep(min(sl, 0.005))
    finally:
        js.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Universal MuJoCo gamepad teleop for rapidwm_wheelleg checkpoints")
    p.add_argument("--ckpt", type=str, default="")
    p.add_argument("--robot", type=str, default=None)
    p.add_argument("--arena", action="store_true", help="Load stepped plateau arena")
    p.add_argument("--arena-all", action="store_true", help="Load full all_in_one arena (steps, ramps, stairs, rough)")
    p.add_argument("--stick-mode", choices=["trigger", "robomaster", "fps"], default="trigger")
    p.add_argument("--vx-scale", type=float, default=0.70, help="Left-stick max speed scale (default 0.70 for smooth control)")
    p.add_argument("--wz-max", type=float, default=3.2, help="Normal-driving right-stick yaw rate cap in rad/s (T toggles spin)")
    p.add_argument("--expo", type=float, default=1.8, help="Stick exponential response curve >= 1.0 (higher = gentler center)")
    p.add_argument("--push-vel", type=float, default=0.45)
    p.add_argument("--speed", type=float, default=1.0)
    p.add_argument("--js-dev", type=str, default=None)
    p.add_argument("--probe-gamepad", action="store_true")
    p.add_argument("--headless", type=float, default=0.0)
    args = p.parse_args(argv)
    if args.probe_gamepad:
        return probe_gamepad_cli(args.js_dev)
    if not args.ckpt:
        p.error("--ckpt is required unless --probe-gamepad is set")
    if args.headless > 0.0:
        run_headless(args.ckpt, seconds=args.headless, robot_override=args.robot, arena_mode=_resolve_arena_mode(args))
        return 0
    return run_gui(args)


if __name__ == "__main__":
    raise SystemExit(main())
