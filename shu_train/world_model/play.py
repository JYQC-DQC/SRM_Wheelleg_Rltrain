"""Interactive J001 Sim2Sim. Uses the selected single-policy ONNX, never the PPO playback path."""

import argparse
import json
import math
import time
from pathlib import Path
from queue import SimpleQueue

import mujoco as mj
import numpy as np
import onnxruntime as ort
import torch

from . import j001_asset as asset
from . import reference, rise, stairs
from .j001_actuator import IdentifiedDrive, configure_losses
from .play_map import FLIGHTS, RISE, TUNNEL, TUNNEL_X, PlayMap

MODEL = asset.ROOT.parent / "runs/shu_train/remote_j001_1230/runs/j001_quality/export1500/policy.onnx"
GIMBAL_RUNS = asset.ROOT.parent / "runs/shu_train/remote_1129"
MODEL_1129 = GIMBAL_RUNS / "selected/policy.onnx"
BALANCED = GIMBAL_RUNS / "sweep_v2/exports/balance_450/policy.onnx"
KEYS = {key: key for key in "wsadqefjzxrpcmt"}
KEYS.update({"k": " ", " ": " ", "u": "-", "i": "+"})


def policy_frames(session: ort.InferenceSession) -> tuple[int, int]:
    shapes = {v.name: v.shape for v in session.get_inputs()}
    if set(shapes) != {"obs_hist_flat", "goal"} or [v.shape for v in session.get_outputs()] != [[1, 6]]:
        raise ValueError("Expected J001 RapidWM inputs obs_hist_flat and goal, and one 6-action output")
    frames = []
    for name, width in (("obs_hist_flat", 22), ("goal", 5)):
        shape = shapes[name]
        if len(shape) != 2 or shape[0] != 1 or type(shape[1]) is not int or shape[1] <= 0 or shape[1] % width:
            raise ValueError(f"{name}: expected [1, N × {width}] with a fixed positive frame count, got {shape}")
        frames.append(shape[1] // width)
    return frames[0], frames[1]


class Player:
    def __init__(self, policy: Path, robot: str = "shu_j001", *, up_speed: float = 1.8) -> None:
        if not 1.0 <= up_speed <= 2.0:
            raise ValueError("Use an ascent speed within the 1.0 to 2.0 m/s training range")
        self.up_speed = up_speed
        torch.set_num_threads(1)
        opt = ort.SessionOptions()
        opt.intra_op_num_threads = opt.inter_op_num_threads = 1
        self.policy_path = policy.resolve(strict=True)
        self.press_tick = 125 if self.policy_path == BALANCED.resolve() else 120
        timing = self.policy_path.with_name("tunnel_eval.json")
        if timing.is_file():
            sweep = json.loads(timing.read_text(encoding="utf-8"))
            if sweep["vx_cmd_m_s"] == 2.5 and sweep["beam_top_m"] == 0.30 and sweep["passed_press_s"]:
                self.press_tick = round(100 * sweep["passed_press_s"][0])
        self.policy = ort.InferenceSession(str(self.policy_path), sess_options=opt, providers=["CPUExecutionProvider"])
        self.hist, self.goal_frames = policy_frames(self.policy)
        self.cfg = asset.load_robot(robot)
        self.variant = "1129 固定云台" if robot == "shu_j001_1129" else "1127 无云台"
        self.map = PlayMap(fixed_gimbal=robot == "shu_j001_1129")
        scene = Path(self.cfg.resolved_asset_path).with_name("demo_J001.xml")
        spec = mj.MjSpec.from_file(str(scene))
        ground = spec.geom("ground")
        ground.friction[:] = [1, 0.01, 0.001]
        ground.group = 0
        ground.rgba[3] = 1
        self.map.apply(spec)
        for name in self.cfg.joints.spring:
            spec.add_actuator(name=name + "_axial", target=name, trntype=mj.mjtTrn.mjTRN_JOINT)
        spec.add_texture(
            type=mj.mjtTexture.mjTEXTURE_SKYBOX,
            builtin=mj.mjtBuiltin.mjBUILTIN_GRADIENT,
            width=256,
            height=1536,
            rgb1=[0.37, 0.52, 0.69],
            rgb2=[0.88, 0.91, 0.95],
        )
        m = self.model = spec.compile()
        m.vis.map.znear = 0.01 / m.stat.extent
        m.vis.map.zfar = 600 / m.stat.extent
        m.vis.map.fogstart, m.vis.map.fogend = 350 / m.stat.extent, 580 / m.stat.extent
        m.opt.integrator = mj.mjtIntegrator.mjINT_IMPLICITFAST
        m.opt.solver = mj.mjtSolver.mjSOL_NEWTON
        m.opt.cone = mj.mjtCone.mjCONE_PYRAMIDAL
        m.opt.iterations = self.cfg.sim.solver_iters
        m.opt.ls_iterations = self.cfg.sim.ls_iters
        configure_losses(m, asset.TRAINING)
        self.data = mj.MjData(m)
        topo = asset.robot.RobotTopology.from_mj_model(m, self.cfg)
        self.table = asset.make_reset_table(m, self.cfg, topo)
        self.jumps = self.cfg.resolved_jump(self.table.z_stand, topo.chassis_bottom_offset)
        self.all_q = np.array(topo.qpos_adr)
        self.all_v = np.array(topo.qvel_adr)
        self.act_q = self.all_q[list(topo.act_joint_idx)]
        self.act_v = np.array(topo.qvel_adr)[list(topo.act_joint_idx)]
        self.sl_q = self.all_q[list(topo.spring_idx)]
        self.sl_v = np.array(topo.qvel_adr)[list(topo.spring_idx)]
        self.motors = np.array(topo.policy_act_ids)
        self.sliders = np.array(topo.spring_act_ids)
        self.drive = IdentifiedDrive(asset.TRAINING, 1, "cpu", self.table.q_default_leg, asset.HIP_SIGN, asset.SHARED)
        self.history = np.empty((self.hist, 22), np.float32)
        self.goal = np.empty((self.goal_frames, 5), np.float32)
        self.previous = np.zeros(6, np.float32)
        self.profile, self.row = TUNNEL, 0
        self.rate, self.peak = 1.0, self.jumps["peak_range"][1]
        self.reset()

    def observation(self) -> np.ndarray:
        # RapidWM UniversalMDP.obs uses body-frame free-joint angular velocity and projected gravity.
        d = self.data
        r = np.empty(9)
        mj.mju_quat2Mat(r, d.qpos[3:7])
        return np.concatenate(
            (d.qpos[self.act_q[:4]] - self.table.q_default_leg, d.qvel[self.act_v], d.qvel[3:6], -r[6:], self.previous)
        ).astype(np.float32)

    def reset(self) -> None:
        x, y, z, yaw = self.map.spawn(self.profile, self.row)
        d = self.data
        mj.mj_resetData(self.model, d)
        d.qpos[:7] = (x, y, z + self.table.z_stand, math.cos(yaw / 2), 0, 0, math.sin(yaw / 2))
        d.qpos[self.all_q] = self.table.q_stand
        if self.profile in RISE:
            i = RISE.index(self.profile)
            pos, quat, vel, ang, q, qd, hysteresis, delta = (t[i] for t in rise._table(self.cfg.id, 4, 11291))
            d.qpos[:3] = pos.numpy() + np.array([x, y, z])
            d.qpos[3:7], d.qpos[self.all_q] = quat.numpy(), q.numpy()
            d.qvel[:3], d.qvel[3:6], d.qvel[self.all_v] = vel.numpy(), ang.numpy(), qd.numpy()
        mj.mj_forward(self.model, d)
        self.drive.reset(torch.ones(1, dtype=torch.bool), torch.from_numpy(d.qpos[self.act_q[:4]]).float()[None])
        if self.profile in RISE:
            self.drive.z[0].copy_(hysteresis)
            self.drive.previous_delta[0].copy_(delta)
        self.previous.fill(0)
        self.history[:] = self.observation()
        self.vx = self.wz = 0.0
        self.height = self.table.z_stand
        if self.profile == FLIGHTS[0]:
            self.height, self.vx = 0.30, self.up_speed
        elif self.profile in FLIGHTS:
            self.height = 0.24
            self.vx = -1.8 if self.profile == FLIGHTS[2] else 1.8
        self.pulse = np.empty((0, 2), np.float32)
        self.paused = self.recenter = True
        self.failed = False
        self.trial_tick = None

    def jump(self) -> None:
        if len(self.pulse) or self.failed:
            return
        block = torch.zeros(60, 5)
        n = reference.command.inject_jump_pulse(
            block,
            0,
            self.height,
            self.peak,
            h_crouch=self.jumps["h_crouch"],
            h_land=self.jumps["h_land"],
            air_steps=self.jumps["air_steps"],
        )
        self.pulse = block[:n, 3:5].repeat_interleave(2, dim=0).numpy()
        self.paused = False

    def command(self, key: str) -> None:
        if key in ("w", "s", "a", "d", "q", "e", "z", "x", "f", "j", " "):
            self.trial_tick = None
        if key == "t":
            self.profile, self.row = TUNNEL, 0
            self.reset()
            self.trial_tick = 0
            self.vx = 2.5
            self.paused = False
        elif key == "r":
            self.reset()
        elif key in ("+", "-"):
            names = self.map.profiles
            self.profile = names[(names.index(self.profile) + (1 if key == "+" else -1)) % len(names)]
            self.row = min(self.map.valid_rows(self.profile), key=lambda r: abs(r - self.row))
            self.reset()
        elif key == "p":
            self.paused = not self.paused
        elif key == "j":
            self.jump()
        elif key == " ":
            self.vx = self.wz = 0.0
        elif key in ("w", "s", "a", "d", "q", "e", "z", "x", "f"):
            if key in ("w", "s"):
                if abs(self.wz) > 4:
                    self.wz = 0.0
                self.vx = float(np.clip(self.vx + (0.25 if key == "w" else -0.25), *self.cfg.commands.vx_range))
            elif key in ("a", "d"):
                limit = 4 if self.vx else self.cfg.commands.wz_range[1]
                self.wz = float(np.clip(self.wz + (0.5 if key == "a" else -0.5), -limit, limit))
            elif key in ("q", "e"):
                self.vx, self.wz = 0, 10 if key == "q" else -10
            elif key == "f":
                self.vx, self.wz = 1.8, 0.0
            else:
                self.height = float(
                    np.clip(self.height + (0.02 if key == "x" else -0.02), *self.cfg.commands.height_range)
                )
            self.paused = False

    @torch.inference_mode()
    def step(self) -> None:
        d, m = self.data, self.model
        # Reproduce the checked approach. The actual six actions still come from the ONNX policy.
        if self.trial_tick == self.press_tick:
            self.peak = self.jumps["peak_range"][1]
            self.jump()
        self.history[:-1] = self.history[1:]
        self.history[-1] = self.observation()
        self.goal[:] = (self.vx, 0, self.wz, self.height, 0)
        n = min(self.goal_frames, len(self.pulse))
        if n:
            self.goal[:n, 3:5] = self.pulse[:n]
            self.pulse = self.pulse[1:]
        result = self.policy.run(
            None, {"obs_hist_flat": self.history.reshape(1, -1), "goal": self.goal.reshape(1, -1)}
        )[0]
        if not np.isfinite(result).all():
            raise FloatingPointError("Non-finite J001 policy action")
        cap = self.cfg.commands.action_clip
        self.previous[:] = result[0].clip(-cap, cap)
        action = torch.from_numpy(self.previous)[None]
        for _ in range(self.cfg.sim.decimation):
            q, qd = (
                torch.from_numpy(d.qpos[self.act_q]).float()[None],
                torch.from_numpy(d.qvel[self.act_v]).float()[None],
            )
            sq, sd = (
                torch.from_numpy(d.qpos[self.sl_q]).float()[None],
                torch.from_numpy(d.qvel[self.sl_v]).float()[None],
            )
            tau, force = self.drive.step(action, q, qd, sq, sd)
            m.dof_frictionloss[self.act_v[:4]] = self.drive.hip_friction[0].numpy()
            d.ctrl[self.motors] = tau[0].numpy()
            d.ctrl[self.sliders] = force[0].numpy()
            mj.mj_step(m, d)
        if self.trial_tick is not None:
            self.trial_tick += 1
            if self.trial_tick >= 400:
                self.trial_tick = None
                self.paused = True
        if not np.isfinite(d.qpos).all() or d.warning.number.any() or self.observation()[15] > -self.jumps["tilt_cos"]:
            self.failed = self.paused = True

    def status(self) -> str:
        state = "已倾倒，按 R 复位" if self.failed else "已暂停" if self.paused else "运行中"
        info = f"距横梁前缘 {TUNNEL_X - self.data.qpos[0]:.2f} m" if self.profile == TUNNEL else f"第 {self.row} 行"
        if self.profile in FLIGHTS:
            c = stairs.COURSES[self.row]
            info = f"{c.count} 级 × {100 * c.rise:.0f} cm" + (" 带沿" if c.lip else "")
        return (
            f"{state}   ·   {self.data.time:.2f} s   ·   {info}\n"
            f"指令   {self.vx:+.2f} m/s     {self.wz:+.1f} rad/s     站高 {100 * self.height:.1f} cm"
        )


class DisplayPose:
    """Interpolate the root and joints on a separate clock, one policy tick behind physics."""

    def __init__(self, player: Player):
        self.player = player
        self.display = mj.MjData(player.model)
        self.velocity = np.zeros(player.model.nv)
        self.previous = player.data.qpos.copy()
        self.reset()

    def reset(self) -> None:
        self.previous[:] = self.player.data.qpos
        self.velocity.fill(0)
        self.remainder = 0.0
        self.display.qpos[:] = self.previous
        mj.mj_forward(self.player.model, self.display)

    def advance(self, elapsed: float) -> mj.MjData:
        p = self.player
        dt = p.cfg.sim.control_dt
        if p.paused:
            return self.display
        self.remainder += elapsed * p.rate
        while self.remainder >= dt and not p.paused:
            self.previous[:] = p.data.qpos
            p.step()
            self.remainder -= dt
            mj.mj_differentiatePos(p.model, self.velocity, dt, self.previous, p.data.qpos)
        self.display.qpos[:] = self.previous
        mj.mj_integratePos(p.model, self.display.qpos, self.velocity, self.remainder)
        if p.paused:
            self.reset()
        mj.mj_forward(p.model, self.display)
        return self.display


def view(player: Player) -> None:
    import tkinter as tk
    from tkinter import ttk

    import glfw

    if not glfw.init():
        raise RuntimeError("GLFW initialization failed")
    mode = glfw.get_video_mode(glfw.get_primary_monitor())
    width, height = mode.size
    window = glfw.create_window(
        min(1480, int(width * 0.72)), min(980, int(height * 0.8)), f"Sim2Sim · {player.variant} · RapidWM", None, None
    )
    if not window:
        glfw.terminate()
        raise RuntimeError("Cannot open the MuJoCo window")
    glfw.set_window_pos(window, max(30, (width - glfw.get_window_size(window)[0]) * 3 // 4), max(40, height // 12))
    glfw.make_context_current(window)
    glfw.swap_interval(1)
    m = player.model
    cam, opt = mj.MjvCamera(), mj.MjvOption()
    opt.geomgroup[3:] = 0
    scene = mj.MjvScene(m, maxgeom=m.ngeom + 256)
    ctx = mj.MjrContext(m, mj.mjtFontScale.mjFONTSCALE_150)
    events = SimpleQueue()

    def press(win, key, scan, action, mods):
        if action == glfw.PRESS:
            if key == glfw.KEY_ESCAPE:
                glfw.set_window_should_close(win, True)
            elif not mods & (glfw.MOD_CONTROL | glfw.MOD_ALT | glfw.MOD_SUPER):
                # Only our bindings receive letters. Do not forward to any MuJoCo UI key handler.
                key_name = chr(key).lower() if 32 <= key < 127 else ""
                if key_name in KEYS:
                    events.put(KEYS[key_name])

    mouse = glfw.get_cursor_pos(window)

    def rotate(win, x, y):
        nonlocal mouse
        if glfw.get_mouse_button(win, glfw.MOUSE_BUTTON_LEFT):
            cam.azimuth -= (x - mouse[0]) * 0.28
            cam.elevation = np.clip(cam.elevation - (y - mouse[1]) * 0.24, -89.9, 70)
        mouse = x, y

    def zoom(win, dx, dy):
        cam.distance = np.clip(cam.distance * math.exp(-dy * 0.12), 0.35, 450)

    glfw.set_key_callback(window, press)
    glfw.set_cursor_pos_callback(window, rotate)
    glfw.set_scroll_callback(window, zoom)
    try:
        root = tk.Tk()
        root.title(f"J001 · {player.variant} · Sim2Sim")
        root.geometry("+24+60")
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", lambda: glfw.set_window_should_close(window, True))
        frame = ttk.Frame(root, padding=14)
        frame.pack()
        ttk.Label(
            frame, text=f"J001 {player.variant}    /    全地形回放", font=("Microsoft YaHei UI", 14, "bold")
        ).pack(anchor="w")
        ttk.Label(frame, text=f"历史 {player.hist} 帧    ·    目标 {player.goal_frames} 帧").pack(anchor="w")
        ttk.Label(frame, text=f"{player.policy_path.parent.name}  /  {player.policy_path.name}").pack(anchor="w")
        ttk.Label(frame, text=f"{len(player.map.profiles)} 个地形入口    ·    500 Hz 物理    ·    100 Hz 策略").pack(
            anchor="w", pady=(2, 10)
        )
        terrain = ttk.Frame(frame)
        terrain.pack(fill="x")
        profile = ttk.Combobox(terrain, values=player.map.profiles, width=23, state="readonly", height=19)
        profile.pack(side="left")
        ttk.Label(terrain, text="行").pack(side="left", padx=5)
        row = ttk.Combobox(terrain, width=4, state="readonly")
        row.pack(side="right")

        def rows(event=None):
            values = player.map.valid_rows(profile.get())
            row.configure(values=values)
            row.set(values[len(values) // 2])

        def select(event=None):
            events.put((profile.get(), int(row.get())))

        profile.set(player.profile)
        profile.bind("<<ComboboxSelected>>", rows)
        rows()
        ttk.Button(frame, text="到所选地形出生点", command=select).pack(fill="x", pady=6)
        ttk.Button(
            frame,
            text=f"T    30 cm 隧道试跳   ·   2.5 m/s   ·   {player.press_tick / 100:.2f} s 按键",
            command=lambda: events.put("t"),
        ).pack(fill="x", pady=(0, 4))
        actions = ttk.Frame(frame)
        actions.pack(fill="x")
        for i, (label, key) in enumerate(
            (
                ("W  加速", "w"),
                ("S  减速", "s"),
                ("F  助跑", "f"),
                ("A  左转", "a"),
                ("D  右转", "d"),
                ("K  停车", " "),
                ("Q  左旋", "q"),
                ("E  右旋", "e"),
                ("J  跳跃", "j"),
                ("Z  降低", "z"),
                ("X  升高", "x"),
                ("R  复位", "r"),
                ("P  暂停/继续", "p"),
                ("C  视角", "c"),
                ("M  慢放", "m"),
            )
        ):
            ttk.Button(actions, text=label, command=lambda k=key: events.put(k), width=13).grid(
                row=i // 3, column=i % 3, padx=2, pady=3, sticky="ew"
            )
        level = ttk.Frame(frame)
        level.pack(fill="x", pady=8)
        ttk.Label(level, text="跳高目标 (cm)").pack(side="left")
        peak = tk.IntVar(value=round(100 * player.peak))
        tk.Scale(level, from_=46, to=71, variable=peak, orient="horizontal", length=177, highlightthickness=0).pack(
            side="right"
        )
        ttk.Separator(frame).pack(fill="x")
        label = tk.StringVar()
        ttk.Label(frame, textvariable=label, justify="left").pack(anchor="w", pady=(10, 3))
        ttk.Label(
            frame, text="W/S 每次 0.25 m/s    ·    A/D 每次 0.5 rad/s\nU/I 上一地形/下一地形    ·    K 或空格停车"
        ).pack(anchor="w")

        def keypress(e):
            if e.state & 0x0004:
                return
            k = " " if e.keysym == "space" else e.keysym.lower()
            if k in KEYS:
                events.put(KEYS[k])
                return "break"
            if len(k) == 1 and k.isalpha():
                return "break"

        root.bind_class("ReplayInput", "<KeyPress>", keypress)
        children = [root]
        while children:
            w = children.pop()
            w.bindtags(("ReplayInput", *w.bindtags()))
            children.extend(w.winfo_children())
        overview, ready = False, False
        clock = DisplayPose(player)
        last = time.perf_counter()
        refresh = 0.0
        hud = ""
        while not glfw.window_should_close(window):
            glfw.poll_events()
            root.update()
            if glfw.window_should_close(window):
                break
            now = time.perf_counter()
            player.peak = peak.get() / 100
            was_paused = player.paused
            while not events.empty():
                event = events.get()
                if isinstance(event, tuple):
                    player.profile, player.row = event
                    player.reset()
                    continue
                if event == "c":
                    overview = not overview
                    if overview:
                        cam.lookat[:] = [22, 0, 0]
                        cam.distance, cam.azimuth, cam.elevation = 292, 90, -89.9
                    else:
                        cam.distance, cam.elevation = 4.4, -21
                        cam.azimuth = 56 + math.degrees(player.map.spawn(player.profile, player.row)[3])
                elif event == "m":
                    player.rate = 0.25 if player.rate == 1 else 1.0
                else:
                    if event == "t":
                        peak.set(71)
                    player.command(event)
                refresh = 0.0
            if player.recenter:
                profile.set(player.profile)
                rows()
                row.set(player.row)
                overview = player.recenter = False
                cam.distance, cam.elevation = 4.4, -21
                cam.azimuth = 56 + math.degrees(player.map.spawn(player.profile, player.row)[3])
                clock.reset()
                last = now
            # An OS window drag can block event pumping indefinitely. Do not fast-forward across it.
            dt = 0.0 if was_paused else min(now - last, 0.05)
            last = now
            pose = clock.advance(dt)
            if not overview:
                cam.lookat[:] = pose.qpos[:3]
                if player.profile == TUNNEL:
                    cam.lookat[0] += 0.95
            if now >= refresh:
                refresh = now + 0.1
                label.set(f"{player.profile}    ·    ×{player.rate:g}\n{player.status()}")
                state = "FELL" if player.failed else "PAUSED" if player.paused else "LIVE"
                hud = (
                    f"{player.cfg.id}  |  RapidWM  {player.hist}/{player.goal_frames}     {state}   {player.rate:g}x\n"
                    f"vx {player.vx:+.2f} m/s   yaw {player.wz:+.1f} rad/s    jump {player.peak:.2f} m"
                )
            w, h = glfw.get_framebuffer_size(window)
            if w and h:
                rect = mj.MjrRect(0, 0, w, h)
                mj.mjv_updateScene(m, pose, opt, None, cam, mj.mjtCatBit.mjCAT_ALL, scene)
                mj.mjr_render(rect, scene, ctx)
                mj.mjr_overlay(mj.mjtFont.mjFONT_NORMAL, mj.mjtGridPos.mjGRID_TOPLEFT, rect, hud, "", ctx)
                glfw.swap_buffers(window)
            if not ready:
                root.lift()
                root.focus_force()
                print(
                    f"READY {player.profile} profiles={len(player.map.profiles)} geoms={m.ngeom} "
                    f"robot={player.cfg.id} hist={player.hist} goal={player.goal_frames} "
                    f"policy={player.policy_path} display={mode.refresh_rate}Hz",
                    flush=True,
                )
                ready = True
            if player.paused or not (w and h):
                glfw.wait_events_timeout(0.025)
    finally:
        root.destroy()
        ctx.free()
        glfw.destroy_window(window)
        glfw.terminate()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--robot", choices=("shu_j001", "shu_j001_1129"))
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--up_speed", type=float, default=1.8, help="Initial blind ascent speed in m/s (1.0 to 2.0)")
    args = parser.parse_args()
    if args.policy is None and args.robot != "shu_j001":
        args.robot = "shu_j001_1129"
        args.policy = BALANCED if BALANCED.is_file() else MODEL_1129
    if args.policy is not None and args.policy.resolve().is_relative_to(GIMBAL_RUNS.resolve()):
        if args.robot == "shu_j001":
            parser.error("A fixed-gimbal policy cannot be paired with a bare chassis")
        args.robot = "shu_j001_1129"
    view(Player(args.policy or MODEL, args.robot or "shu_j001", up_speed=args.up_speed))
