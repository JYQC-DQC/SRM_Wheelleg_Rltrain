"""面向通用轮腿机器人的严格矢状面（y -> -y）左右镜像等变映射。"""

from __future__ import annotations

import re
from dataclasses import dataclass

import mujoco
import numpy as np
import torch

from .mdp import UniversalMDP
from .robot import RobotTopology

_POLAR_SIGN = (1.0, -1.0, 1.0)    # 机体系下的位置、线速度与重力等极矢量符号
_AXIAL_SIGN = (-1.0, 1.0, -1.0)   # 机体系下的角速度等轴矢量符号


def _swap_side_name(name: str) -> str:
    """按常见左右命名约定互换名称（left_/right_、L_/R_、_l/_r、末尾 L/R、左/右）。"""
    for a, b in (
        ("left_", "right_"),
        ("LEFT_", "RIGHT_"),
        ("_left", "_right"),
        ("_L", "_R"),
        ("左", "右"),
    ):
        if a in name:
            return name.replace(a, b, 1)
        if b in name:
            return name.replace(b, a, 1)
    # 边界锚定的 L_/R_ 或 l_/r_ 匹配（避免误匹配 'wheel_'）
    for pat_a, rep_a, pat_b, rep_b in (
        (r"(^|_)L_", r"\1R_", r"(^|_)R_", r"\1L_"),
        (r"(^|_)l_", r"\1r_", r"(^|_)r_", r"\1l_"),
    ):
        if re.search(pat_a, name):
            return re.sub(pat_a, rep_a, name, count=1)
        if re.search(pat_b, name):
            return re.sub(pat_b, rep_b, name, count=1)
    # 句首单字符前缀，如 Lq1 / Rq1
    m = re.match(r"^([LR])([A-Za-z0-9_]+)$", name)
    if m:
        return ("R" if m.group(1) == "L" else "L") + m.group(2)
    # 末尾单字符后缀，如 link2_bodyL / R 或 wheel_link1R / L
    m = re.match(r"^(.+[a-z0-9_])([LR])$", name)
    if m:
        return m.group(1) + ("R" if m.group(2) == "L" else "L")
    return name


def _reflection_joint_sign(axis_a: np.ndarray, axis_b: np.ndarray) -> float:
    """计算铰链轴矢量在矢状面镜像 y -> -y 下的符号（镜像后轴向为 (-ax, +ay, -az)）。"""
    reflected_a = np.array([-axis_a[0], axis_a[1], -axis_a[2]], dtype=np.float64)
    dot = float(np.dot(reflected_a, axis_b))
    return 1.0 if dot >= 0.0 else -1.0


def _infer_act_mirror(
    m: mujoco.MjModel,
    topo: RobotTopology,
    mirror_pairs: tuple[tuple[str, str, float], ...] = (),
) -> tuple[list[int], list[float], list[int], list[float], list[int], list[float]]:
    """根据显式配对或关节名称与轴向，自动推断 (leg_perm, leg_sign, wheel_perm, wheel_sign, act_perm, act_sign)。"""
    explicit: dict[str, tuple[str, float]] = {}
    for a, b, sgn in mirror_pairs:
        explicit[a] = (b, float(sgn))
        explicit[b] = (a, float(sgn))

    d = mujoco.MjData(m)
    mujoco.mj_forward(m, d)

    def _pair_group(joint_indices: tuple[int, ...]) -> tuple[list[int], list[float]]:
        names = [topo.joint_names[j] for j in joint_indices]
        axes = []
        for jn in names:
            jid = mujoco.mj_name2id(m, int(mujoco.mjtObj.mjOBJ_JOINT), jn)
            axes.append(np.array(d.xaxis[jid], dtype=np.float64) if jid >= 0 else np.array([0.0, 1.0, 0.0]))
        perm, sign = [], []
        for i, jn in enumerate(names):
            if jn in explicit and explicit[jn][0] in names:
                other, sgn = explicit[jn]
                perm.append(names.index(other))
                sign.append(sgn)
                continue
            other = _swap_side_name(jn)
            j_match = names.index(other) if other in names else i
            perm.append(j_match)
            sign.append(_reflection_joint_sign(axes[i], axes[j_match]))
        return perm, sign

    leg_perm, leg_sign = _pair_group(topo.act_leg_idx)
    wheel_perm, wheel_sign = _pair_group(topo.act_wheel_idx)
    n_leg = len(leg_perm)
    act_perm = list(leg_perm) + [n_leg + w for w in wheel_perm]
    act_sign = list(leg_sign) + list(wheel_sign)
    return leg_perm, leg_sign, wheel_perm, wheel_sign, act_perm, act_sign


@dataclass(frozen=True)
class WheelLegMirror:
    """驻留设备端的索引与符号镜像映射表，保证 pi(M o, M g) == M pi(o, g)。"""

    obs_perm: torch.Tensor
    obs_sign: torch.Tensor
    goal_perm: torch.Tensor
    goal_sign: torch.Tensor
    act_perm: torch.Tensor
    act_sign: torch.Tensor

    @classmethod
    def from_model(
        cls,
        m: mujoco.MjModel,
        topo: RobotTopology,
        mdp: UniversalMDP,
        goal_frames: int,
        cmd_dim: int,
        device: str | torch.device = "cpu",
        mirror_pairs: tuple[tuple[str, str, float], ...] = (),
    ) -> "WheelLegMirror":
        dev = torch.device(device)
        mp = mirror_pairs if mirror_pairs else mdp.robot_cfg.joints.mirror_pairs
        leg_p, leg_s, wh_p, wh_s, act_p, act_s = _infer_act_mirror(m, topo, mirror_pairs=mp)
        n_l, n_w, n_a = topo.n_leg, topo.n_wheel, topo.na

        # UniversalMDP.obs() 的观测通道布局：
        # [q_leg (n_l), qd_leg (n_l), qd_wheel (n_w), (可选 sin/cos 2*n_w), w_b (3), g_b (3), a_prev (n_a)]
        obs_perm: list[int] = []
        obs_sign: list[float] = []
        off = 0
        obs_perm += [off + p for p in leg_p]
        obs_sign += leg_s
        off += n_l
        obs_perm += [off + p for p in leg_p]
        obs_sign += leg_s
        off += n_l
        obs_perm += [off + p for p in wh_p]
        obs_sign += wh_s
        off += n_w
        if mdp.wheel_sincos:
            # 三角恒等式：sin(s*q) = s*sin(q)，cos(s*q) = cos(q)
            obs_perm += [off + p for p in wh_p]
            obs_sign += wh_s
            off += n_w
            obs_perm += [off + p for p in wh_p]
            obs_sign += [1.0] * n_w
            off += n_w
        obs_perm += [off, off + 1, off + 2]
        obs_sign += list(_AXIAL_SIGN)
        off += 3
        obs_perm += [off, off + 1, off + 2]
        obs_sign += list(_POLAR_SIGN)
        off += 3
        obs_perm += [off + p for p in act_p]
        obs_sign += act_s
        off += n_a
        if off != mdp.obs_dim:
            raise ValueError(f"WheelLegMirror obs layout mismatch: built {off} != mdp.obs_dim {mdp.obs_dim}")

        # 单帧目标指令符号：[vx (+1), vy (-1), wz (-1), h (+1), (可选 jump +1)]
        frame_sign = [1.0, -1.0, -1.0, 1.0] + [1.0] * max(0, cmd_dim - 4)
        frame_sign = frame_sign[:cmd_dim]
        goal_perm = list(range(goal_frames * cmd_dim))
        goal_sign = frame_sign * goal_frames

        return cls(
            obs_perm=torch.tensor(obs_perm, dtype=torch.long, device=dev),
            obs_sign=torch.tensor(obs_sign, dtype=torch.float32, device=dev),
            goal_perm=torch.tensor(goal_perm, dtype=torch.long, device=dev),
            goal_sign=torch.tensor(goal_sign, dtype=torch.float32, device=dev),
            act_perm=torch.tensor(act_p, dtype=torch.long, device=dev),
            act_sign=torch.tensor(act_s, dtype=torch.float32, device=dev),
        )

    def to(self, device: str | torch.device) -> "WheelLegMirror":
        dev = torch.device(device)
        return WheelLegMirror(
            obs_perm=self.obs_perm.to(dev),
            obs_sign=self.obs_sign.to(dev),
            goal_perm=self.goal_perm.to(dev),
            goal_sign=self.goal_sign.to(dev),
            act_perm=self.act_perm.to(dev),
            act_sign=self.act_sign.to(dev),
        )

    def mirror_obs(self, o: torch.Tensor) -> torch.Tensor:
        return o[..., self.obs_perm] * self.obs_sign

    def mirror_goal(self, g: torch.Tensor) -> torch.Tensor:
        return g[..., self.goal_perm] * self.goal_sign

    def mirror_act(self, a: torch.Tensor) -> torch.Tensor:
        return a[..., self.act_perm] * self.act_sign
