"""SHU v4 J001 replay on the training atlas or archived SCUT course. Use --panel for letter keys."""

import argparse
import json
import math
import time
from dataclasses import fields
from pathlib import Path
from queue import SimpleQueue

import mujoco as mj
import numpy as np
import torch
import yaml

from shu_train.tools.mj_plant import MJPlant
from shu_train.tools.mj_scut_map import DEFAULT_PROFILE, DEFAULT_ROW, SCUT_TERRAIN_GROUP, scut_tiles, select_spawn
from shu_train.wheelleg.actor import policy_contract
from shu_train.wheelleg.checkpoints import load_actor
from shu_train.wheelleg.config import load_policy, load_robot
from shu_train.wheelleg.direct_asset import DIRECT_ASSETS, MODEL_1129
from shu_train.wheelleg.direct_spawn import DIRECT_JOINT_NAMES
from shu_train.wheelleg.history import HistoryBuffer
from shu_train.wheelleg.safety import leaky_termination
from shu_train.wheelleg.shu_spawn import AIR, DirectSpawnConfig, sample_direct_spawn
from shu_train.wheelleg.tensor_ops import observation_tensor

# Ported from SRM_Wheelleg_Rltrain/tools/play_stairs.py and sim2sim/play.py.
# The old viewers assigned different meanings to the same six keypad keys.
KP = {str(i): 320 + i for i in range(10)}
DECIMAL, DIVIDE, MULTIPLY, SUBTRACT, ADD, ENTER = range(330, 336)
SLOW_MOTION = (1.0, 0.5, 0.25, 0.1)
# The robot starts in the middle and travels outward, so raised centers are descents.
TRAINING_LABELS = {
    "flat": "平地",
    "rough": "粗糙地面",
    "grid": "井字障碍",
    "slope": "下坡（中心高）",
    "slope_inverted": "上坡（中心低）",
    "pyramid_down": "上楼梯",
    "pyramid_up": "下楼梯",
    "pyramid_down_lip": "凸沿上楼梯",
    "pyramid_up_lip": "凸沿下楼梯",
    "flat_replay": "独立平地训练层",
}
COMMON = {
    KP["8"]: "forward",
    KP["2"]: "backward",
    KP["4"]: "left",
    KP["6"]: "right",
    KP["9"]: "higher",
    KP["3"]: "lower",
    KP["5"]: "stop",
    KP["7"]: "slow",
    KP["1"]: "camera",
    DIVIDE: "pause",
}
COURSE = {KP["0"]: "tile", DECIMAL: "tile", ENTER: "reverse", MULTIPLY: "reverse", ADD: "next", SUBTRACT: "prev"}
AIR_KEYS = {KP["0"]: "air", DECIMAL: "ground", ENTER: "drop", MULTIPLY: "random", ADD: "raise", SUBTRACT: "lower_air"}
LETTERS = {
    "w": KP["8"],
    "s": KP["2"],
    "a": KP["4"],
    "d": KP["6"],
    "r": KP["9"],
    "f": KP["3"],
    "space": KP["5"],
    "p": DIVIDE,
    "z": KP["7"],
    "c": KP["1"],
    "1": KP["0"],
    "2": ENTER,
    "3": DECIMAL,
    "plus": ADD,
    "equal": ADD,
    "minus": SUBTRACT,
    "x": MULTIPLY,
}


class CoursePlayer:
    def __init__(
        self,
        checkpoint: Path,
        params: Path,
        xml: Path | None,
        profile: str | None,
        row: int | None,
        reverse: bool,
        controls: str,
        spawn_height: float,
        seed: int,
        training_stairs: bool = False,
        *,
        stair_course=None,
    ):
        rp, pp = params / "robot.yaml", params / "policy_meta.yaml"
        run = json.loads((params / "run.json").read_text(encoding="utf-8"))
        raw = yaml.safe_load(rp.read_text(encoding="utf-8"))
        meta = yaml.safe_load(pp.read_text(encoding="utf-8"))
        self.robot, self.policy = load_robot(rp), load_policy(pp)
        asset, shared = raw["asset"], raw["training"]
        self.model_id = asset["model_id"]
        if run.get("asset_model_id") != self.model_id or self.model_id not in DIRECT_ASSETS:
            raise ValueError(f"{params}: expected matching J001 model id in robot.yaml and run.json")
        if (
            run["task"] not in ("p1-flat", "p1-stairs")
            or meta["policy_family"] != "p1"
            or run["obs_version"] != 4
            or run["policy_contract"] != policy_contract(self.policy)
            or (run["control_hz"], run["policy_hz"]) != (self.robot.control_hz, self.robot.policy_hz)
            or (self.robot.control_hz, self.robot.policy_hz) != (500, 100)
        ):
            raise ValueError(f"{params}: expected matching P1 flat/stairs v4 params at 500/100 Hz")
        if xml is None:
            xml = checkpoint.parent / "model" / "demo_J001.xml"
            if not xml.is_file():
                variant = "1129_fixed_gimbal" if self.model_id == MODEL_1129 else "1127_chassis"
                xml = Path(__file__).resolve().parents[1] / "assets" / "mujoco_j001" / variant / "demo_J001.xml"
        self.checkpoint = checkpoint
        self.actor = load_actor(checkpoint, self.policy, source_task=run["task"])
        self.stair_course = stair_course
        if training_stairs and stair_course is None:
            from shu_train.tools.mj_training_stairs import StairCourse

            self.stair_course = StairCourse(meta, mixed=True)
        self.profiles = (
            self.stair_course.profiles if self.stair_course else tuple(dict.fromkeys(t.profile for t in scut_tiles()))
        )
        self.rows = self.stair_course.rows if self.stair_course else tuple(sorted({t.row for t in scut_tiles()}))
        if profile is None:
            profile = "flat" if self.stair_course else DEFAULT_PROFILE
        if profile not in self.profiles:
            raise ValueError(f"Unknown terrain {profile!r}. Choose from {', '.join(self.profiles)}")
        if training_stairs:
            rows = self.valid_rows(profile)
            if row is None:
                row = rows[len(rows) // 2]
            if row not in rows:
                raise ValueError(f"{profile} requires a row in {rows}")
        elif row is None:
            row = DEFAULT_ROW
        self.plant = MJPlant(xml, rp, pp, seed, scut_map=True, training_stairs=self.stair_course)
        self.model, self.data = self.plant.model, self.plant.data
        self.base = self.model.body(asset["base_body_name"]).id
        self.wheels = [self.model.body(n).id for n in asset["wheel_body_names"]]
        self.terminal_bodies = {self.model.body(n).id for n in asset["termination_contact_body_names"]}
        self.termination = shared["termination"]
        self.birth_q = self.data.qpos.copy()
        self.root_q = int(self.model.joint("floating_base").qposadr[0])
        self.root_v = int(self.model.joint("floating_base").dofadr[0])
        joint_ids = [self.model.joint(n).id for n in DIRECT_JOINT_NAMES]
        self.joint_q, self.joint_v = self.model.jnt_qposadr[joint_ids], self.model.jnt_dofadr[joint_ids]
        limits = self.model.jnt_range[joint_ids].copy()
        limits[~self.model.jnt_limited[joint_ids].astype(bool)] = [-np.inf, np.inf]
        self.joint_limits = torch.from_numpy(limits)
        spawn = shared["shu_spawn"]
        self.spawn_cfg = DirectSpawnConfig(
            **{
                f.name: spawn[f.name] if f.name in spawn else shared[f.name]
                for f in fields(DirectSpawnConfig)
                if f.name in spawn or f.name in shared
            }
        )
        self.bounds = meta["training"]["commands"]
        self.height = float(np.mean(self.bounds["height_range_m"]))
        self.cmd, self.previous = torch.zeros(1, 3), torch.zeros(1, 6)
        self.history, self.jump = HistoryBuffer(1, "cpu"), torch.zeros(1, 1)
        self.profile, self.row, self.reverse, self.controls = profile, row, reverse, controls
        self.spawn_height, self.random_spawn = spawn_height, True
        self.tracking, self.camera_request = True, True
        self.slow = 0
        self.terrain_mask = np.zeros(6, dtype=np.uint8)
        self.terrain_mask[SCUT_TERRAIN_GROUP] = 1
        self.respawn("tile")

    def valid_rows(self, profile: str) -> tuple[int, ...]:
        return self.stair_course.valid_rows(profile) if self.stair_course else self.rows

    def respawn(self, kind: str) -> None:
        q, v = self.birth_q.copy(), np.zeros(self.model.nv)
        r, s = self.root_q, self.root_v
        if kind == "calibration":
            from shu_train.tools.mj_calibration import calibration_pose

            q = calibration_pose(self)
            self.cmd.zero_()
            self.profile, self.row, self.reverse = "flat", 0 if self.stair_course else 1, False
        elif kind == "tile":
            if self.stair_course:
                x, y, z = self.stair_course.spawn(self.profile, self.row)
                self.height = sum(self.stair_course.height_ranges[self.profile, self.row]) / 2
            else:
                x, y, z = select_spawn(self.profile, self.row)
            yaw = math.pi if self.reverse else 0.0
            self.cmd.zero_()
        else:
            x, y = self.data.qpos[r : r + 2]
            rot = self.data.xmat[self.base].reshape(3, 3)
            yaw = math.atan2(rot[1, 0], rot[0, 0])
            if self.profile == "flat_replay":
                # A ray from above the atlas would hit the tiles overhead instead of the lower plane.
                z = self.stair_course.spawn("flat_replay", self.row)[2]
            else:
                # Query the current surface, including raised platforms and hfields.
                top = self.model.stat.center[2] + self.model.stat.extent + abs(self.data.qpos[r + 2])
                distance = mj.mj_ray(self.model, self.data, [x, y, top], [0, 0, -1], self.terrain_mask, True, -1, None)
                if distance < 0:
                    raise ValueError(f"No terrain below ({x}, {y})")
                z = top - distance
        if kind != "calibration":
            q[r : r + 2] = (x, y)
            q[r + 2] += z
            q[r + 3 : r + 7] = [math.cos(yaw / 2), 0, 0, math.sin(yaw / 2)]
        if kind == "air" and self.random_spawn:
            state = sample_direct_spawn(
                torch.tensor([AIR]),
                torch.tensor([self.spawn_height], dtype=torch.float64),
                self.spawn_cfg,
                range(len(DIRECT_JOINT_NAMES)),
                self.joint_limits,
            )
            root = state.root_state[0].numpy()
            q[self.joint_q], v[self.joint_v] = state.q[0].numpy(), state.qd[0].numpy()
            q[r + 2] = z + root[2]
            rot = np.empty(9)
            mj.mju_quat2Mat(rot, root[3:7])
            rot = rot.reshape(3, 3)
            delta = yaw - math.atan2(rot[1, 0], rot[0, 0])
            spin = np.array([math.cos(delta / 2), 0, 0, math.sin(delta / 2)])
            mj.mju_mulQuat(q[r + 3 : r + 7], spin, root[3:7])
            mj.mju_rotVecQuat(v[s : s + 3], root[7:10], spin)
            v[s + 3 : s + 6] = rot.T @ root[10:13]  # MJ freejoint angular velocity is body-local.
        elif kind in ("air", "drop"):
            q[r + 2] += self.spawn_height
        self.plant.reset(qpos=q, qvel=v)
        self.history.reset(torch.tensor([0]))
        self.previous.zero_()
        self.wheel_fz = np.zeros(2)
        self.fall_steps = torch.zeros(1)
        self.failed, self.paused = False, kind == "calibration"
        self.spawn_desc = {
            "calibration": "long-end calibration (flat)",
            "tile": "tile start",
            "ground": "ground here",
            "air": "air here",
            "drop": "straight drop",
        }[kind]
        self.recenter = True
        self.budget = 0.0

    def key(self, code: int) -> None:
        action = COMMON.get(code) or (COURSE if self.controls == "course" else AIR_KEYS).get(code)
        if action:
            self.command(action)

    def command(self, action: str) -> None:
        if action in ("forward", "backward", "left", "right"):
            i, delta, bound = {
                "forward": (0, 0.25, "vx_range_m_s"),
                "backward": (0, -0.25, "vx_range_m_s"),
                "left": (2, 0.5, "wz_range_rad_s"),
                "right": (2, -0.5, "wz_range_rad_s"),
            }[action]
            self.cmd[0, i] = float(np.clip(self.cmd[0, i].item() + delta, *self.bounds[bound]))
        elif action in ("higher", "lower"):
            self.height = float(
                np.clip(self.height + (0.02 if action == "higher" else -0.02), *self.bounds["height_range_m"])
            )
        elif action == "stop":
            self.cmd.zero_()
        elif action == "slow":
            self.slow = (self.slow + 1) % len(SLOW_MOTION)
        elif action == "camera":
            self.tracking, self.camera_request = not self.tracking, True
        elif action == "pause":
            self.paused = not self.paused
        elif action in ("raise", "lower_air"):
            self.spawn_height = float(
                np.clip(round(self.spawn_height + (0.05 if action == "raise" else -0.05), 2), 0, 1)
            )
        elif action == "random":
            self.random_spawn = not self.random_spawn
        elif action in ("next", "prev", "reverse"):
            if action == "reverse":
                self.reverse = not self.reverse
            else:
                ix = self.profiles.index(self.profile) + (1 if action == "next" else -1)
                self.profile = self.profiles[ix % len(self.profiles)]
                self.row = min(self.valid_rows(self.profile), key=lambda r: abs(r - self.row))
            self.respawn("tile")
        elif action in ("air", "drop", "tile", "ground", "calibration"):
            self.respawn(action)

    @torch.inference_mode()
    def step(self) -> None:
        if self.paused or self.failed:
            return
        sensors = {k: torch.from_numpy(v)[None] for k, v in self.plant.frame_state().items()}
        frame = observation_tensor(
            self.robot,
            self.policy,
            dict(sensors, command=self.cmd, height=torch.tensor([[self.height]]), previous_action=self.previous),
        )
        self.history.update(frame, True)
        action = self.actor(torch.cat((frame, self.jump), dim=-1), self.history.flat())
        if not torch.isfinite(action).all():
            raise RuntimeError("Non-finite policy output")
        self.plant.step(action[0].numpy())
        self.previous.copy_(action)
        if not np.isfinite(self.data.qpos).all() or self.data.warning.number.any():
            raise RuntimeError("Invalid MuJoCo state")
        self.wheel_fz.fill(0)
        terminal_hit = False
        term = self.termination
        for i, contact in enumerate(self.data.contact):
            a, b = self.model.geom_bodyid[contact.geom]
            if a and b:
                continue
            body = b if a == 0 else a
            force = np.empty(6)
            mj.mj_contactForce(self.model, self.data, i, force)
            if body in self.wheels:
                world_z = contact.frame.reshape(3, 3)[:, 2] @ force[:3]
                self.wheel_fz[self.wheels.index(body)] += world_z if a == 0 else -world_z
            elif body in self.terminal_bodies and np.linalg.norm(force[:3]) > term["contact_force_n"]:
                terminal_hit = True
        tilted = self.data.xmat[self.base, 8] < math.cos(term["tilt_rad"])
        self.fall_steps, fell = leaky_termination(
            self.fall_steps,
            torch.tensor([bool(tilted or terminal_hit)]),
            self.plant.step_dt,
            term["duration_s"],
            term["decay_s"],
        )
        self.failed = bool(fell.item())

    def texts(self) -> list:
        rot = self.data.xmat[self.base].reshape(3, 3)
        yaw = math.atan2(rot[1, 0], rot[0, 0])
        s = self.root_v
        vx = self.data.qvel[s] * math.cos(yaw) + self.data.qvel[s + 1] * math.sin(yaw)
        pitch = math.degrees(math.asin(np.clip(-rot[2, 0], -1, 1)))
        roll = math.degrees(math.atan2(rot[2, 1], rot[2, 2]))
        state = "FELL - respawn" if self.failed else "PAUSED" if self.paused else "RUNNING"
        hud = (
            f"{self.profile} row {self.row} | {self.checkpoint.stem} | {state} x{SLOW_MOTION[self.slow]}\n"
            f"vx/wz/h cmd: {self.cmd[0, 0]:+.2f} m/s  {self.cmd[0, 2]:+.2f} rad/s  {self.height:.3f} m\n"
            f"actual vx {vx:+.2f} m/s | roll/pitch {roll:+.1f}/{pitch:+.1f} deg\n"
            f"wheel Fz L/R {self.wheel_fz[0]:.0f}/{self.wheel_fz[1]:.0f} N | time {self.data.time:.2f} s\n"
            f"{self.spawn_desc} | next drop +{self.spawn_height:.2f} m | random {self.random_spawn}"
        )
        help_keys = (
            "KP0/. reset | KP+/- terrain | KP Enter/* reverse"
            if self.controls == "course"
            else "KP0 air | KP Enter drop | KP. ground | KP+/- drop height | KP* random"
        )
        help_keys += "\nKP8/2 vx | KP4/6 yaw | KP9/3 height | KP5 stop | KP7 slow | KP/ pause | KP1 camera"
        return [
            (mj.mjtFontScale.mjFONTSCALE_150, mj.mjtGridPos.mjGRID_TOPLEFT, hud, ""),
            (mj.mjtFontScale.mjFONTSCALE_100, mj.mjtGridPos.mjGRID_BOTTOMLEFT, help_keys, ""),
        ]


def run_viewer(player: CoursePlayer, letter_keys: bool) -> None:
    import tkinter as tk
    from tkinter import ttk

    import mujoco.viewer

    # The render thread only enqueues input. Physics, Tk and model resets all run on the main thread.
    keys = SimpleQueue()
    # MuJoCo scales znear by the full atlas extent. Keep close inspection possible at 1 cm.
    player.model.vis.map.znear = 0.01 / player.model.stat.extent
    with mujoco.viewer.launch_passive(
        player.model, player.data, key_callback=keys.put, show_left_ui=False, show_right_ui=False
    ) as viewer:
        with viewer.lock():
            viewer.cam.distance, viewer.cam.elevation, viewer.cam.azimuth = 3.0, -20.0, 135.0
            viewer.opt.geomgroup[SCUT_TERRAIN_GROUP] = 1
            viewer.opt.flags[mj.mjtVisFlag.mjVIS_STATIC] = 1
        root = tk.Tk()
        map_name = "混合训练地图" if player.stair_course else "SCUT 地图"
        root.title(f"SHU sim2sim · {map_name} · {player.checkpoint.stem}")
        root.protocol("WM_DELETE_WINDOW", viewer.close)
        controls = ttk.Frame(root, padding=10)
        controls.pack(fill="x")
        ttk.Label(controls, text="地形").grid(row=0, column=0)
        labels = [TRAINING_LABELS[name] for name in player.profiles] if player.stair_course else player.profiles
        profile = ttk.Combobox(controls, values=labels, state="readonly", width=18)
        profile.grid(row=0, column=1, padx=6)
        ttk.Label(controls, text="地形行").grid(row=0, column=2)
        row = ttk.Combobox(controls, state="readonly", width=5)
        row.grid(row=0, column=3, padx=6)
        reverse = tk.BooleanVar(value=player.reverse)
        ttk.Checkbutton(controls, text="反向出生", variable=reverse).grid(row=0, column=4)

        def select_rows(preferred: int) -> None:
            rows = player.valid_rows(player.profiles[profile.current()])
            row.configure(values=rows)
            row.set(min(rows, key=lambda r: abs(r - preferred)))

        def sync_selection() -> None:
            profile.current(player.profiles.index(player.profile))
            select_rows(player.row)
            reverse.set(player.reverse)

        sync_selection()
        profile.bind("<<ComboboxSelected>>", lambda event: select_rows(int(row.get())))

        def spawn():
            with viewer.lock():
                player.profile = player.profiles[profile.current()]
                player.row, player.reverse = int(row.get()), reverse.get()
                player.respawn("tile")

        ttk.Button(controls, text="到所选地形出生点", command=spawn).grid(row=0, column=5, padx=6)
        mode = tk.StringVar(value=player.controls)
        for i, (label, value) in enumerate((("地形键位", "course"), ("空生键位", "air"))):
            ttk.Radiobutton(
                controls,
                text=label,
                value=value,
                variable=mode,
                command=lambda: setattr(player, "controls", mode.get()),
            ).grid(row=1, column=1 + i, pady=(8, 0))

        def command(action):
            with viewer.lock():
                player.command(action)

        ttk.Button(controls, text="上一地形  −", command=lambda: command("prev")).grid(row=1, column=4, pady=(8, 0))
        ttk.Button(controls, text="下一地形  +", command=lambda: command("next")).grid(row=1, column=5, pady=(8, 0))
        buttons = ttk.Frame(root, padding=6)
        buttons.pack()
        for i, (label, action) in enumerate(
            (
                ("KP8 前进 +0.25", "forward"),
                ("KP2 后退 −0.25", "backward"),
                ("KP4 左转 +0.5", "left"),
                ("KP6 右转 −0.5", "right"),
                ("KP9 抬高 +0.02", "higher"),
                ("KP3 降低 −0.02", "lower"),
                ("KP5 停车", "stop"),
                ("KP/ 暂停", "pause"),
                ("KP7 慢放", "slow"),
                ("KP1 跟随相机", "camera"),
                ("原地地面复位", "ground"),
                ("长端标定姿态（暂停）", "calibration"),
                ("原地空生", "air"),
                ("垂直落下", "drop"),
                ("随机姿态 开/关", "random"),
                ("空生高度 +0.05", "raise"),
                ("空生高度 −0.05", "lower_air"),
            )
        ):
            ttk.Button(buttons, text=label, command=lambda a=action: command(a), width=19).grid(
                row=i // 4, column=i % 4, padx=2, pady=3, sticky="ew"
            )

        def show_map():
            with viewer.lock():
                viewer.opt.geomgroup[SCUT_TERRAIN_GROUP] = 1
                viewer.opt.flags[mj.mjtVisFlag.mjVIS_STATIC] = 1
            viewer.sync()

        map_controls = ttk.Frame(root)
        map_controls.pack()
        ttk.Button(map_controls, text="恢复地图显示", command=show_map).pack(side="left", padx=3)
        close_view = None

        def toggle_overview() -> None:
            nonlocal close_view
            if close_view is not None:
                player.recenter = True
                return
            with viewer.lock():
                cam = viewer.cam
                close_view = cam.distance, cam.elevation, cam.azimuth
                cam.type = mj.mjtCamera.mjCAMERA_FREE
                cam.lookat[:] = 0
                cam.elevation, cam.azimuth = -89.9, 90.0
                half_fov = math.radians(player.model.vis.global_.fovy) / 2
                cam.distance = 0.56 * player.stair_course.size[0] * len(player.rows) / math.tan(half_fov)
                player.tracking = player.camera_request = player.recenter = False
            overview.configure(text="回到车体")

        if player.stair_course:
            overview = ttk.Button(map_controls, text="俯视全图", command=toggle_overview)
            overview.pack(side="left", padx=3)
        headlight = player.model.vis.headlight
        ambient = headlight.ambient.copy()

        def brightness(value: str) -> None:
            with viewer.lock():
                headlight.ambient[:] = np.clip(ambient + float(value) - 1, 0, 1)

        ttk.Label(map_controls, text="环境亮度").pack(side="left", padx=(16, 4))
        ttk.Scale(map_controls, from_=0.7, to=1.45, value=1.0, command=brightness, length=155).pack(side="left")
        status = tk.StringVar()
        ttk.Label(root, textvariable=status, justify="left", padding=7).pack()
        ttk.Label(
            root,
            justify="left",
            padding=7,
            text=(
                "MuJoCo 窗口使用数字小键盘，开启 NumLock。速度按次累加，KP5 停车。\n"
                "地形：KP0/. 出生点，KP+/- 地形，KP Enter/* 换向。\n"
                "空生：KP0 空生，KP Enter 垂直落下，KP. 地面复位，KP+/- 空生高度，KP* 随机姿态。\n"
                "鼠标拖动旋转/平移，滚轮缩放；双击选中刚体，再 Ctrl+右键拖动施力。\n"
                + (
                    "本面板：W/S 速度，A/D 转向，R/F 高度，空格停车，Z 慢放，P 暂停，C 相机。\n"
                    "1/2/3 对应 KP0/Enter/.，+/- 和 X 对应 KP+/- 和 KP*。"
                    if letter_keys
                    else "此面板支持鼠标和数字小键盘。启动时加 --panel 可使用字母键。"
                )
            ),
        ).pack()

        mapping = {f"kp_{n}": code for n, code in KP.items()}
        mapping.update(
            kp_decimal=DECIMAL, kp_divide=DIVIDE, kp_enter=ENTER, kp_add=ADD, kp_subtract=SUBTRACT, kp_multiply=MULTIPLY
        )
        if letter_keys:
            mapping.update(LETTERS)

        def key(event):
            code = mapping.get(event.keysym.lower())
            # Windows Tk may label VK_NUMPAD8 "8" even with NumLock on.
            if root.tk.call("tk", "windowingsystem") == "win32" and 96 <= event.keycode <= 105:
                code = 320 + event.keycode - 96
            if code is not None:
                keys.put(code)
                return "break"

        # play_stairs: consume Space before a focused button's activation binding.
        root.bind_class("CourseInput", "<KeyPress>", key)
        widgets = [root]
        while widgets:
            widget = widgets.pop()
            widget.bindtags(("CourseInput", *widget.bindtags()))
            widgets.extend(widget.winfo_children())
        last, refresh = time.perf_counter(), 0.0
        last_tile = (player.profile, player.row, player.reverse)
        try:
            while viewer.is_running():
                root.update()
                if not viewer.is_running():
                    break
                now = time.perf_counter()
                with viewer.lock():
                    while not keys.empty():
                        player.key(keys.get())
                    tile = (player.profile, player.row, player.reverse)
                    if tile != last_tile:
                        sync_selection()
                        last_tile = tile
                    if close_view is not None and (player.recenter or player.camera_request):
                        viewer.cam.distance, viewer.cam.elevation, viewer.cam.azimuth = close_view
                        close_view = None
                        overview.configure(text="俯视全图")
                        player.tracking = player.camera_request = player.recenter = True
                    if player.recenter:
                        viewer.cam.lookat[:] = player.data.xpos[player.base]
                        player.recenter = False
                    if player.camera_request:
                        viewer.cam.type = (
                            mj.mjtCamera.mjCAMERA_TRACKING if player.tracking else mj.mjtCamera.mjCAMERA_FREE
                        )
                        viewer.cam.trackbodyid = player.base
                        player.camera_request = False
                    player.tracking = viewer.cam.type == mj.mjtCamera.mjCAMERA_TRACKING
                    if not (player.paused or player.failed):
                        player.budget = min(player.budget + (now - last) * SLOW_MOTION[player.slow], 0.1)
                        if player.budget >= player.plant.step_dt:
                            player.step()
                            player.budget -= player.plant.step_dt
                    last = now
                if now >= refresh:
                    refresh = now + 1 / 40
                    # Both methods acquire the native UI mutex internally (Windows).
                    viewer.set_texts(player.texts())
                    viewer.sync()
                    status.set(
                        f"{labels[player.profiles.index(player.profile)]} · 第 {player.row} 行 · "
                        f"{'跌倒，需复位' if player.failed else '暂停' if player.paused else '运行'} · "
                        f"{SLOW_MOTION[player.slow]} 倍速\n"
                        f"目标 vx {player.cmd[0, 0]:+.2f} m/s · wz {player.cmd[0, 2]:+.2f} rad/s · "
                        f"高度 {player.height:.3f} m · 空生 +{player.spawn_height:.2f} m · "
                        f"随机姿态{'开' if player.random_spawn else '关'}"
                    )
                time.sleep(0.002)
        finally:
            root.destroy()


def smoke(player: CoursePlayer) -> None:
    """Exercise the same command, actor and physics entry points without Tk or a renderer."""
    player.command("tile")
    start = player.data.qpos[player.root_q : player.root_q + 2].copy()
    for tick in range(130):
        if tick == 25:
            for _ in range(4):
                player.command("forward")
        if tick == 95:
            player.command("stop")
        player.step()
        if player.failed:
            raise RuntimeError(f"Drive smoke fell on {player.profile} row {player.row} at tick {tick}")
    distance = np.linalg.norm(player.data.qpos[player.root_q : player.root_q + 2] - start)
    if distance < 0.1:
        raise RuntimeError(f"Drive smoke travelled only {distance:.3f} m")
    player.command("next")
    player.command("reverse")
    touchdown = {}
    for kind in ("drop", "air"):
        player.command(kind)
        for _ in range(player.robot.policy_hz):
            player.step()
            if np.any(player.wheel_fz > 0):
                touchdown[kind] = player.data.time
                break
        else:
            raise RuntimeError(f"No wheel touchdown within 1 s after {kind} reset")
    player.command("ground")
    player.step()
    print(
        f"PASS {player.model_id} {player.checkpoint.name}: drive displacement {distance:.3f} m; "
        f"straight/random touchdown {touchdown['drop']:.2f}/{touchdown['air']:.2f} s; "
        "terrain, reverse and ground resets"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path, required=True, help="matching SHU v4 P1 flat/stairs model_N.pt")
    parser.add_argument("--params", type=Path, help="saved params directory (default: checkpoint sibling params/)")
    parser.add_argument(
        "--xml", type=Path, help="J001 robot/demo XML (default: sibling model/demo_J001.xml or repo asset)"
    )
    parser.add_argument("--profile", help="initial terrain, e.g. flat, grid, rough, slope, pyramid_down_lip")
    parser.add_argument("--row", type=int, help="initial terrain row (training starts at 0, SCUT starts at 1)")
    parser.add_argument("--reverse", action="store_true", help="start facing backwards at the selected tile")
    parser.add_argument("--controls", choices=("course", "air"), default="course", help="initial numeric keypad layout")
    parser.add_argument("--panel", action="store_true", help="enable W/S A/D and letter shortcuts in the mouse panel")
    parser.add_argument("--spawn-height", type=float, default=0.25, help="air drop offset in metres (0..1)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--smoke", action="store_true", help="headless drive and reset sequence")
    parser.add_argument("--calibration", action="store_true", help="start paused in the supported long-end pose")
    parser.add_argument(
        "--training-mixed",
        "--training-stairs",
        dest="training_stairs",
        action="store_true",
        help="load the SHU mixed training map from saved params, starting on the middle flat tile by default",
    )
    args = parser.parse_args()
    if not 0 <= args.spawn_height <= 1:
        parser.error("--spawn-height must be in [0, 1] metres")
    torch.set_num_threads(1)
    torch.manual_seed(args.seed)
    params = args.params or args.checkpoint.parent / "params"
    player = CoursePlayer(
        args.checkpoint,
        params,
        args.xml,
        args.profile,
        args.row,
        args.reverse,
        args.controls,
        args.spawn_height,
        args.seed,
        args.training_stairs,
    )
    print(
        f"MODEL_READY {player.model_id} | checkpoint={args.checkpoint} params={params} | "
        f"{player.profile} row {player.row}, {len(player.profiles)} profiles | v4 500/100 Hz",
        flush=True,
    )
    if args.calibration:
        player.command("calibration")
    if args.smoke:
        smoke(player)
    else:
        run_viewer(player, args.panel)


if __name__ == "__main__":
    main()
