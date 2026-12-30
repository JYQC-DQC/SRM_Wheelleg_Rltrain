"""通用无量纲可微 MDP：零泄露 Actor 观测、DiffFK 奖励、PushGate 扰动门控与域随机化向量 xi。"""

from __future__ import annotations

import numpy as np
import torch

from .command import CommandLib
from .config import DRConfig, RobotConfig, TaskConfig
from .diff_fk import DiffFK
from .robot import RobotTopology
from .rotations import mat_to_6d, mat_to_quat, mv3, quat_to_mat, yaw_mat
from .terrain import ArenaTerrain

MAX_STEP_REWARD_PER_SEC = 5.0


class XiLayout:
    """逐环境域随机化向量布局（无弹簧时 dim=7，含弹簧偏置 spring_bias 时 dim=8）。"""

    def __init__(
        self,
        dr: DRConfig,
        has_spring: bool = False,
        spring_bias_range: float = 0.0,
        device: str | torch.device = "cpu",
    ):
        self.dr = dr
        self.has_spring = bool(has_spring)
        self.dim = 8 if self.has_spring else 7
        centers = [
            0.5 * (dr.friction[0] + dr.friction[1]),
            0.5 * (dr.mass_scale[0] + dr.mass_scale[1]),
            0.5 * (dr.pd_scale[0] + dr.pd_scale[1]),
            0.5 * (dr.delay_substeps[0] + dr.delay_substeps[1]),
            0.0, 0.0, 0.0,
        ]
        scales = [
            max(0.5 * (dr.friction[1] - dr.friction[0]), 1e-4),
            max(0.5 * (dr.mass_scale[1] - dr.mass_scale[0]), 1e-4),
            max(0.5 * (dr.pd_scale[1] - dr.pd_scale[0]), 1e-4),
            max(0.5 * (dr.delay_substeps[1] - dr.delay_substeps[0]), 1.0),
            max(dr.com_offset[1], 1e-3),
            max(dr.com_offset[1], 1e-3),
            max(dr.com_offset[1], 1e-3),
        ]
        if self.has_spring:
            centers.append(0.0)
            scales.append(max(float(spring_bias_range), 1.0))
        self.center = torch.tensor(centers, dtype=torch.float32, device=device)
        self.scale = torch.tensor(scales, dtype=torch.float32, device=device)

    def normalize(self, xi: torch.Tensor) -> torch.Tensor:
        return (xi - self.center) / self.scale

    def nominal(self, batch: int, device: str | torch.device) -> torch.Tensor:
        x = torch.zeros(batch, self.dim, dtype=torch.float32, device=device)
        x[:, 0] = 1.0
        x[:, 1] = 1.0
        x[:, 2] = 1.0
        return x


def invariant_features(S: tuple[torch.Tensor, ...], terrain: ArenaTerrain | None = None) -> torch.Tensor:
    """供 WorldModel 与特权 Critic 使用的偏航角与 XY 平移不变全状态特征。"""
    p, R, v, w, q, qd = S
    H = yaw_mat(R)
    Rt = R.transpose(-1, -2)
    if terrain is not None:
        h_g, dh = terrain.local_terrain_features(p, R)
        z_rel = p[..., 2:3] - h_g
        return torch.cat((z_rel, mat_to_6d(H.transpose(-1, -2) @ R), mv3(Rt, v), mv3(Rt, w), q, qd, dh), dim=-1)
    return torch.cat((p[..., 2:3], mat_to_6d(H.transpose(-1, -2) @ R), mv3(Rt, v), mv3(Rt, w), q, qd), dim=-1)


def flatten_state(S: tuple[torch.Tensor, ...]) -> torch.Tensor:
    p, R, v, w, q, qd = S
    return torch.cat((p, mat_to_quat(R), v, w, q, qd), dim=-1)


def unflatten_state(x: torch.Tensor, nj: int) -> tuple[torch.Tensor, ...]:
    p = x[..., 0:3]
    R = quat_to_mat(x[..., 3:7])
    v = x[..., 7:10]
    w = x[..., 10:13]
    q = x[..., 13 : 13 + nj]
    qd = x[..., 13 + nj : 13 + 2 * nj]
    return (p, R, v, w, q, qd)


class UniversalMDP:
    """适用于任意开链/闭链轮腿机器人的通用可微 MDP。"""

    def __init__(
        self,
        robot_cfg: RobotConfig,
        task_cfg: TaskConfig,
        topo: RobotTopology,
        diff_fk: DiffFK,
        cmd: CommandLib,
        q_default_leg: np.ndarray,
        z_stand: float,
        device: str | torch.device | None = None,
        terrain: ArenaTerrain | None = None,
    ):
        self.robot_cfg = robot_cfg
        self.task_cfg = task_cfg.with_overrides(robot_cfg.reward_overrides)
        self.rw = self.task_cfg.reward
        self.topo = topo
        self.diff_fk = diff_fk
        self.cmd = cmd
        self.terrain = terrain
        self.dev = torch.device(device) if device is not None else cmd.device
        self.diff_fk.to(self.dev)

        self.nj = topo.nj
        self.na = topo.na
        self.control_dt = float(robot_cfg.sim.control_dt)
        self.max_step_reward = MAX_STEP_REWARD_PER_SEC * self.control_dt
        self.z_stand = float(z_stand)
        self.wheel_sincos = bool(robot_cfg.commands.wheel_sincos)
        self.xi_dim = 8 if robot_cfg.spring.kind != "none" else 7

        self.act_leg_idx = torch.tensor(topo.act_leg_idx, dtype=torch.long, device=self.dev)
        self.act_wheel_idx = torch.tensor(topo.act_wheel_idx, dtype=torch.long, device=self.dev)
        self.act_joint_idx = torch.tensor(topo.act_joint_idx, dtype=torch.long, device=self.dev)
        self.q_default_leg = torch.tensor(q_default_leg, dtype=torch.float32, device=self.dev)
        # 计算标称车轮横向偏置与非俯仰（外展/横滚/偏航）髋关节掩码，以抑制腿部外八或交叉
        with torch.no_grad():
            q_nom = torch.zeros(1, self.nj, dtype=torch.float32, device=self.dev)
            for node in self.diff_fk.nodes:
                if node.q_idx >= 0:
                    q_nom[0, node.q_idx] = float(node.q_ref)
            q_nom[0, self.act_leg_idx] = self.q_default_leg
            w_nom, _ = self.diff_fk(
                torch.zeros(1, 3, dtype=torch.float32, device=self.dev),
                torch.eye(3, dtype=torch.float32, device=self.dev).unsqueeze(0),
                q_nom,
            )
            self.wheel_y_nom = w_nom[0, :, 1].detach().clone()
            # 在标称姿态下遍历 DiffFK 运动学树，获取各铰链关节在根坐标系下的轴向
            R_nodes: list[torch.Tensor] = []
            j_axis_y: dict[int, float] = {}
            eye3 = torch.eye(3, dtype=torch.float32, device=self.dev)
            for ni, node in enumerate(self.diff_fk.nodes):
                if node.parent_slot < 0:
                    R_nodes.append(eye3)
                    continue
                R_base = R_nodes[node.parent_slot] @ self.diff_fk.bmat[ni]
                if node.joint_type == 3 and node.q_idx >= 0:
                    ax_root = R_base @ self.diff_fk.jaxis[ni]
                    j_axis_y[node.q_idx] = abs(float(ax_root[1].item()))
                R_nodes.append(R_base)
            np_mask = [1.0 if j_axis_y.get(int(ji), 1.0) < 0.70 else 0.0 for ji in topo.act_leg_idx]
            self.non_pitch_leg_mask = torch.tensor(np_mask, dtype=torch.float32, device=self.dev)
            self.has_non_pitch_leg = bool(any(v > 0.5 for v in np_mask))
        self.pos_mask = torch.tensor(
            [1.0 if (not w or self.wheel_sincos) else 0.0 for w in topo.is_wheel],
            dtype=torch.float32,
            device=self.dev,
        )
        self.q_lo = torch.tensor(topo.q_lo, dtype=torch.float32, device=self.dev)
        self.q_hi = torch.tensor(topo.q_hi, dtype=torch.float32, device=self.dev)
        self.qd_max = torch.full((self.nj,), max(robot_cfg.wheel_act.vel_max * 1.5, 45.0), dtype=torch.float32, device=self.dev)
        leg_ps = [robot_cfg.leg_act.for_joint(topo.joint_names[ji]) for ji in topo.act_leg_idx]
        whl_ps = [robot_cfg.wheel_act.for_joint(topo.joint_names[ji]) for ji in topo.act_wheel_idx]
        self.leg_kp = torch.tensor([p["kp"] for p in leg_ps], dtype=torch.float32, device=self.dev)
        self.leg_kd = torch.tensor([p["kd"] for p in leg_ps], dtype=torch.float32, device=self.dev)
        self.leg_tau_max = torch.tensor([max(p["tau_max"], 1e-6) for p in leg_ps], dtype=torch.float32, device=self.dev)
        self.leg_vel_max = torch.tensor([max(p["vel_max"], 1e-6) for p in leg_ps], dtype=torch.float32, device=self.dev)
        self.leg_act_scale = torch.tensor([p["action_scale"] for p in leg_ps], dtype=torch.float32, device=self.dev)
        self.whl_kv = torch.tensor([p["kv"] for p in whl_ps], dtype=torch.float32, device=self.dev)
        self.whl_tau_max = torch.tensor([max(p["tau_max"], 1e-6) for p in whl_ps], dtype=torch.float32, device=self.dev)
        self.whl_vel_max = torch.tensor([max(p["vel_max"], 1e-6) for p in whl_ps], dtype=torch.float32, device=self.dev)
        self.whl_act_scale = torch.tensor([p["action_scale"] for p in whl_ps], dtype=torch.float32, device=self.dev)
        self.chassis_bottom_pts = torch.tensor(topo.chassis_bottom_pts[:5], dtype=torch.float32, device=self.dev)
        self.chassis_guard_pts = torch.tensor(topo.chassis_bottom_pts, dtype=torch.float32, device=self.dev)

        jcfg = robot_cfg.resolved_jump(z_stand, topo.chassis_bottom_offset)
        if self.task_cfg.use_terrain:
            self.term_height = float(jcfg["term_height"])
            self.term_tilt_cos = float(jcfg["tilt_cos"])
        else:
            h_lo = robot_cfg.commands.height_range[0]
            self.term_height = (
                float(robot_cfg.termination.term_height)
                if robot_cfg.termination.term_height is not None
                else max(h_lo - 0.05, topo.chassis_bottom_offset + 0.025)
            )
            self.term_tilt_cos = float(robot_cfg.termination.tilt_cos)
        self.term_chassis_clear = float(robot_cfg.termination.chassis_clear_m)
        self.term_speed = float(robot_cfg.termination.term_speed)

        # 贴合真实编码器与 IMU 噪声水平的本体感觉观测噪声配置
        n_l, n_w = topo.n_leg, topo.n_wheel
        noise_parts = [
            torch.full((n_l,), 0.015, device=self.dev),
            torch.full((n_l,), 0.35, device=self.dev),
            torch.full((n_w,), 0.60, device=self.dev),
        ]
        if self.wheel_sincos:
            noise_parts.append(torch.full((2 * n_w,), 0.02, device=self.dev))
        noise_parts.extend([
            torch.full((3,), 0.15, device=self.dev),
            torch.full((3,), 0.04, device=self.dev),
            torch.zeros(self.na, device=self.dev),
        ])
        self.obs_noise = torch.cat(noise_parts, dim=0)

    @property
    def terrain_feat_dim(self) -> int:
        return self.terrain.feat_dim if self.terrain is not None else 0

    @property
    def state_dim(self) -> int:
        return 13 + 2 * self.nj

    @property
    def inv_dim(self) -> int:
        return 13 + 2 * self.nj + self.terrain_feat_dim

    @property
    def obs_dim(self) -> int:
        sc = 2 * self.topo.n_wheel if self.wheel_sincos else 0
        return 2 * self.topo.n_leg + self.topo.n_wheel + sc + 6 + self.na

    @property
    def critic_extra_dim(self) -> int:
        return 4 + self.xi_dim

    def relative_height(self, p: torch.Tensor) -> torch.Tensor:
        if self.terrain is None:
            return p[..., 2]
        return p[..., 2] - self.terrain.ground_height(p[..., 0], p[..., 1])

    def chassis_clearance(
        self,
        p: torch.Tensor,
        R: torch.Tensor,
        h_cap: torch.Tensor | None = None,
        use_guard_margin: bool = False,
    ) -> torch.Tensor:
        pts_b = self.chassis_guard_pts if use_guard_margin else self.chassis_bottom_pts
        pts_w = p.unsqueeze(-2) + torch.einsum("...ij,kj->...ki", R, pts_b)
        z_pts = pts_w[..., 2]
        if self.terrain is not None:
            h_pt = self.terrain.ground_height(pts_w[..., 0], pts_w[..., 1])
            if h_cap is not None:
                h_pt = torch.minimum(h_pt, h_cap.unsqueeze(-1))
            return (z_pts - h_pt).min(dim=-1).values
        return z_pts.min(dim=-1).values

    def _chassis_h_cap(self, p: torch.Tensor) -> torch.Tensor | None:
        if self.terrain is None:
            return None
        # 将前后护杠角点处的地形高度上限截断为中心地面高度 + 0.08 m，避免接近 20 cm 垂直台阶
        # （或站在 30 cm 踏面前沿）时误触发离地终止，同时仍能检出真实的底盘触底、扎头、刮坡与重落地磕底。
        return self.terrain.ground_height(p[..., 0], p[..., 1]) + 0.08

    def _terrain_ahead_profile(
        self,
        p: torch.Tensor,
        H: torch.Tensor,
        h_g_center: torch.Tensor,
        vx_cmd: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        """特权地面高度不变地形剖面：(auto_climb, near_step, step_ahead_h, fly_crest, over_pit, drop_off)。"""
        if self.terrain is None:
            z = torch.zeros_like(vx_cmd, dtype=torch.bool)
            return z, z, torch.zeros_like(vx_cmd), z, z, z
        fwd_x, fwd_y = H[..., 0, 0], H[..., 1, 0]
        # 紧凑起跳区 [0.06..0.38 m] 对齐 20 cm 台阶抛物线起跳顶点；更宽预备区 [0.06..0.58 m]
        # 释放高度锁定与腿部静止约束，便于机器人在 30 cm 踏面上自由下蹲蓄力或伸展越障。
        hs = [
            self.terrain.ground_height(p[..., 0] + d_s * fwd_x, p[..., 1] + d_s * fwd_y)
            for d_s in (0.06, 0.14, 0.22, 0.32, 0.43, 0.58)
        ]
        step_rises = torch.stack([hs[0] - h_g_center] + [hs[k + 1] - hs[k] for k in range(len(hs) - 1)], dim=-1)
        max_local_rise_all = step_rises.max(dim=-1).values
        max_local_rise_launch = step_rises[..., :5].max(dim=-1).values
        total_ahead_rise = torch.stack(hs, dim=-1).max(dim=-1).values - h_g_center
        step_ahead_h = (torch.stack(hs[:5], dim=-1).max(dim=-1).values - h_g_center).clamp(0.0, 0.44)
        climb_vel = (vx_cmd > 0.25) & (vx_cmd <= 2.10) & (total_ahead_rise <= 0.85)
        near_step = climb_vel & (max_local_rise_all >= 0.11) & (max_local_rise_all <= 0.44)
        auto_climb = climb_vel & (max_local_rise_launch >= 0.11) & (max_local_rise_launch <= 0.44)

        h_near_min = torch.stack(
            [self.terrain.ground_height(p[..., 0] + d_s * fwd_x, p[..., 1] + d_s * fwd_y) for d_s in (0.20, 0.45, 0.70)],
            dim=-1,
        ).min(dim=-1).values
        h_far_max = torch.stack(
            [self.terrain.ground_height(p[..., 0] + d_s * fwd_x, p[..., 1] + d_s * fwd_y) for d_s in (0.90, 1.25, 1.60)],
            dim=-1,
        ).max(dim=-1).values
        fly_crest = (
            (vx_cmd > 0.85)
            & ((h_g_center - h_near_min) >= 0.28)
            & ((h_far_max - h_near_min) >= 0.14)
        )

        h_behind = torch.maximum(
            self.terrain.ground_height(p[..., 0] - 0.35 * fwd_x, p[..., 1] - 0.35 * fwd_y),
            self.terrain.ground_height(p[..., 0] - 0.70 * fwd_x, p[..., 1] - 0.70 * fwd_y),
        )
        h_ahead = torch.maximum(
            self.terrain.ground_height(p[..., 0] + 0.35 * fwd_x, p[..., 1] + 0.35 * fwd_y),
            self.terrain.ground_height(p[..., 0] + 0.70 * fwd_x, p[..., 1] + 0.70 * fwd_y),
        )
        over_pit = ((h_behind - h_g_center) >= 0.22) & ((h_ahead - h_g_center) >= 0.12)

        dir_sgn = torch.where(vx_cmd >= 0.0, 1.0, -1.0)
        h_drop_min = torch.stack(
            [self.terrain.ground_height(p[..., 0] + dir_sgn * d_s * fwd_x, p[..., 1] + dir_sgn * d_s * fwd_y) for d_s in (0.18, 0.36, 0.55)],
            dim=-1,
        ).min(dim=-1).values
        drop_off = (vx_cmd.abs() > 0.25) & ((h_g_center - h_drop_min) >= 0.18) & (~fly_crest) & (~over_pit)
        return auto_climb, near_step, step_ahead_h, fly_crest, over_pit, drop_off

    def _terrain_ahead_gates(
        self,
        p: torch.Tensor,
        H: torch.Tensor,
        h_g_center: torch.Tensor,
        vx_cmd: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        """特权地面高度不变地形检测器：(auto_climb, fly_crest, over_pit, drop_off)。"""
        ac, _, _, fc, op, do = self._terrain_ahead_profile(p, H, h_g_center, vx_cmd)
        return ac, fc, op, do

    def push_gate(self, p: torch.Tensor, R: torch.Tensor) -> torch.Tensor:
        """PushGate 扰动门控：仅在机身直立且着地时允许施加外力冲击。"""
        h_rel = self.relative_height(p)
        h_hi = self.robot_cfg.commands.height_range[1] + 0.045
        h_lo = self.term_height + 0.02
        return (R[..., 2, 2] >= self.robot_cfg.dr.push_gate_min_up_z) & (h_rel >= h_lo) & (h_rel <= h_hi)

    def sanitize(self, S: tuple[torch.Tensor, ...]) -> tuple[torch.Tensor, ...]:
        p, R, v, w, q, qd = S
        p = torch.stack((p[..., 0], p[..., 1], p[..., 2].clamp(0.03, 2.00)), dim=-1)
        v = v.clamp(-12.0, 12.0)
        w = w.clamp(-25.0, 25.0)
        q = torch.clamp(q, self.q_lo, self.q_hi) * self.pos_mask
        qd = torch.clamp(qd, -self.qd_max, self.qd_max)
        return (p, R, v, w, q, qd)

    def obs(self, S: tuple[torch.Tensor, ...], a_prev: torch.Tensor) -> torch.Tensor:
        """严格可真机部署的本体感觉 Actor 观测（编码器 + IMU + 上一拍动作）。"""
        p, R, _, w, q, qd = S
        Rt = R.transpose(-1, -2)
        q_leg = q[..., self.act_leg_idx] - self.q_default_leg
        qd_leg = qd[..., self.act_leg_idx]
        qd_wheel = qd[..., self.act_wheel_idx]
        w_b = mv3(Rt, w)
        g_b = -R[..., 2, :]
        parts = [q_leg, qd_leg, qd_wheel]
        if self.wheel_sincos:
            qw = q[..., self.act_wheel_idx]
            parts.extend([torch.sin(qw), torch.cos(qw)])
        parts.extend([w_b, g_b, a_prev])
        return torch.cat(parts, dim=-1)

    def add_noise(self, o: torch.Tensor) -> torch.Tensor:
        return o + (2.0 * torch.rand_like(o) - 1.0) * self.obs_noise

    def critic_features(self, S: tuple[torch.Tensor, ...], f: torch.Tensor, xi_n: torch.Tensor) -> torch.Tensor:
        p, R, v, w, _, _ = S
        cmd = self.cmd.cmd_at(f)
        H = yaw_mat(R)
        Rt = R.transpose(-1, -2)
        v_h = mv3(H.transpose(-1, -2), v)
        w_b = mv3(Rt, w)
        h_rel = self.relative_height(p)
        err = torch.stack(
            (v_h[..., 0] - cmd[..., 0], v_h[..., 1] - cmd[..., 1], w_b[..., 2] - cmd[..., 2], h_rel - cmd[..., 3]),
            dim=-1,
        )
        return torch.cat((invariant_features(S, self.terrain), err, xi_n), dim=-1)

    def fall_condition(self, S: tuple[torch.Tensor, ...]) -> torch.Tensor:
        """物理直立度与底盘离地跌倒判定（独立于 recovery_mode 训练终止条件）。"""
        p, R = S[0], S[1]
        h_rel = self.relative_height(p)
        ch_clear = self.chassis_clearance(p, R, h_cap=self._chassis_h_cap(p), use_guard_margin=False)
        too_low = (h_rel < self.term_height) | (ch_clear <= self.term_chassis_clear)
        tilted = R[..., 2, 2] < self.term_tilt_cos
        return too_low | tilted

    def termination(self, S: tuple[torch.Tensor, ...]) -> torch.Tensor:
        p, _, v, _, q, qd = S
        fast = v.norm(dim=-1) > self.term_speed
        bad = ~torch.isfinite(q).all(dim=-1) | ~torch.isfinite(qd).all(dim=-1) | (p[..., 2] < -0.20)
        if self.task_cfg.recovery_mode:
            return fast | bad
        return self.fall_condition(S) | fast | bad

    def actor_clearance_barrier(
        self,
        S: tuple[torch.Tensor, ...],
        margin: float = 0.05,
        weight: float = 1.0,
    ) -> torch.Tensor:
        """可靠区域底盘离地势垒惩罚（仅计入 Actor BPTT 损失，不计入 Critic 目标）。"""
        if weight <= 0.0 or margin <= 0.0:
            return torch.zeros_like(S[0][..., 0])
        ch_clear = self.chassis_clearance(S[0], S[1], h_cap=self._chassis_h_cap(S[0]), use_guard_margin=True)
        deficit = ((float(margin) - ch_clear) / float(margin)).clamp(0.0, 3.0)
        return float(weight) * self.max_step_reward * deficit

    def soft_termination(self, S: tuple[torch.Tensor, ...], tz: float = 0.008, tt: float = 0.025) -> torch.Tensor:
        p, R = S[0], S[1]
        if self.task_cfg.recovery_mode:
            return torch.zeros_like(p[..., 0])
        h_rel = self.relative_height(p)
        ch_clear = self.chassis_clearance(p, R, h_cap=self._chassis_h_cap(p), use_guard_margin=False)
        low = torch.sigmoid((self.term_height - h_rel) / tz)
        ch_hit = torch.sigmoid((self.term_chassis_clear + 0.010 - ch_clear) / 0.005)
        soft_tilt_cos = max(self.term_tilt_cos, 0.788)  # 在 53 度不可逆倾倒前约 38 度处提供早期 BPTT 预警
        tilt = torch.sigmoid((soft_tilt_cos - R[..., 2, 2]) / tt)
        return 1.0 - (1.0 - low) * (1.0 - ch_hit) * (1.0 - tilt)

    def _estimate_norm_torques(
        self,
        q: torch.Tensor,
        qd: torch.Tensor,
        a: torch.Tensor,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        n_l = self.topo.n_leg
        q_l = q[..., self.act_leg_idx]
        qd_l = qd[..., self.act_leg_idx]
        qd_w = qd[..., self.act_wheel_idx]

        q_tgt = self.q_default_leg + self.leg_act_scale * a[..., :n_l]
        tau_l = torch.clamp(self.leg_kp * (q_tgt - q_l) - self.leg_kd * qd_l, -self.leg_tau_max, self.leg_tau_max)
        w_tgt = torch.clamp(self.whl_act_scale * a[..., n_l:], -self.whl_vel_max, self.whl_vel_max)
        tau_w = torch.clamp(self.whl_kv * (w_tgt - qd_w), -self.whl_tau_max, self.whl_tau_max)

        tau_l_n = tau_l / self.leg_tau_max
        tau_w_n = tau_w / self.whl_tau_max
        qd_l_n = qd_l / self.leg_vel_max
        qd_w_n = qd_w / self.whl_vel_max
        return tau_l_n, tau_w_n, qd_l_n, qd_w_n

    def reward(
        self,
        S: tuple[torch.Tensor, ...],
        f: torch.Tensor,
        a: torch.Tensor,
        a_prev: torch.Tensor,
        terms: bool = False,
        include_term: bool = True,
        a_prev2: torch.Tensor | None = None,
    ):
        c = self.rw
        p, R, v, w, q, qd = S
        cmd = self.cmd.cmd_at(f)
        vx_cmd, vy_cmd, wz_cmd, h_cmd = cmd[..., 0], cmd[..., 1], cmd[..., 2], cmd[..., 3]
        jump_cmd = cmd[..., 4] if cmd.shape[-1] >= 5 else torch.zeros_like(vx_cmd)

        H = yaw_mat(R)
        Rt = R.transpose(-1, -2)
        v_h = mv3(H.transpose(-1, -2), v)
        v_b = mv3(Rt, v)
        w_b = mv3(Rt, w)

        e_lin = v_h[..., 0] - vx_cmd
        e_lat = v_h[..., 1] - vy_cmd
        e_lin2 = e_lin.pow(2) + e_lat.pow(2)
        e_ang = w_b[..., 2] - wz_cmd
        e_ang2 = e_ang.pow(2)

        # 通过通用 DiffFK 计算各车轮位置与轮下地面高度（支持独立横滚调平与平滑处理落差边缘）
        w_xpos, _ = self.diff_fk(p, R, q)  # 形状 (..., K, 3)
        w_rel_body = mv3(Rt.unsqueeze(-3), w_xpos - p.unsqueeze(-2))  # 形状 (..., K, 3)
        if self.terrain is not None:
            h_g_center = self.terrain.ground_height(p[..., 0], p[..., 1])
            w_hg = self.terrain.ground_height(w_xpos[..., 0], w_xpos[..., 1])
            h_ref = torch.maximum(h_g_center, w_hg.mean(dim=-1))
            fwd_x, fwd_y = H[..., 0, 0], H[..., 1, 0]
            h_land_ahead = torch.maximum(
                self.terrain.ground_height(p[..., 0] + 0.35 * fwd_x, p[..., 1] + 0.35 * fwd_y),
                self.terrain.ground_height(p[..., 0] + 0.70 * fwd_x, p[..., 1] + 0.70 * fwd_y),
            )
        else:
            h_g_center = torch.zeros_like(p[..., 2])
            w_hg = torch.zeros_like(w_xpos[..., 0])
            h_ref = h_g_center
            h_land_ahead = h_g_center

        auto_climb, near_step, step_ahead_h, fly_crest, over_pit, drop_off = self._terrain_ahead_profile(p, H, h_g_center, vx_cmd)
        # 飞跃凹坑飞坡期间以对岸着陆台为参考高度，避免将机身拉向坑底
        h_ref = torch.where(over_pit, torch.maximum(h_ref, h_land_ahead), h_ref)
        h_rel = p[..., 2] - h_ref
        e_h = h_rel - h_cmd

        up_z = R[..., 2, 2]
        if self.task_cfg.recovery_mode:
            upright_gate = torch.sigmoid((up_z - 0.70) / 0.08)
            rec_reg_scale = 0.10 + 0.90 * upright_gate
        else:
            upright_gate = torch.ones_like(up_z)
            rec_reg_scale = upright_gate

        vx_cap = max(abs(self.robot_cfg.commands.vx_range[0]), abs(self.robot_cfg.commands.vx_range[1]), 1.0)
        lin2_cap = max(1.5, 0.75 * vx_cap * vx_cap)
        r_lin = upright_gate * (c.w_track_lin * torch.exp(-e_lin2 / c.sigma_lin) + c.w_track_lin_sq * e_lin2.clamp(max=lin2_cap) / c.sigma_lin_sq)
        if c.w_stall < 0.0:
            cmd_spd = vx_cmd.abs()
            moving = (cmd_spd >= 0.40).to(e_lin.dtype)
            v_dir = v_h[..., 0] * torch.where(vx_cmd >= 0.0, 1.0, -1.0)
            stall_def = (torch.nn.functional.softplus(0.28 * cmd_spd - v_dir, beta=10.0) / cmd_spd.clamp(min=0.40)).clamp(max=1.5)
            obs_boost = 1.0 + (auto_climb | fly_crest).to(e_lin.dtype)
            r_lin = r_lin + c.w_stall * upright_gate * moving * obs_boost * stall_def
        ang_huber = 2.0 * (torch.sqrt(1.0 + e_ang2) - 1.0)
        r_ang = upright_gate * (c.w_track_ang * torch.exp(-e_ang2 / c.sigma_ang) + c.w_track_ang_sq * ang_huber / c.sigma_ang_sq)

        # 直立姿态保持 + 零偏移自主起身势能 + 180 度倒扣鞍点逃逸 + 三维护杠离地保护
        g_b = -R[..., 2, :]
        roll_sq = g_b[..., 1].pow(2)
        pitch_sq = g_b[..., 0].pow(2)
        v_cmd2 = vx_cmd.pow(2) + vy_cmd.pow(2)
        pitch_w = 0.35 + 0.65 * torch.exp(-v_cmd2 / 3.0)
        pitch_w = torch.where((jump_cmd > 0.1) | near_step | fly_crest, 0.35 * pitch_w, pitch_w)
        inv_gate = torch.sigmoid((-0.25 - up_z) / 0.15) if c.w_invert_escape > 0.0 else torch.zeros_like(up_z)
        w_xy_mag = torch.sqrt(w_b[..., 0].pow(2) + w_b[..., 1].pow(2) + 1e-4).clamp(max=4.0)
        ch_clear = self.chassis_clearance(p, R, h_cap=None, use_guard_margin=False)
        ch_pen = torch.nn.functional.softplus(0.050 - ch_clear, beta=80.0).clamp(max=0.40)
        r_ch_guard = -c.w_chassis_guard * upright_gate * ch_pen
        drop_or_pit = (drop_off | over_pit).to(e_lin.dtype)
        r_drop_lvl = c.w_drop_pitch * upright_gate * drop_or_pit * (pitch_sq + roll_sq)
        r_att = (
            c.w_roll_exp * torch.exp(-roll_sq / c.sigma_roll)
            + c.w_pitch_exp * torch.exp(-pitch_sq / (c.sigma_pitch / pitch_w))
            + c.w_roll_v * roll_sq
            + (c.w_pitch_v * pitch_w) * pitch_sq
            + c.w_upright * (up_z - 1.0)
            + c.w_recover_z * (1.0 - upright_gate) * ((h_rel / max(self.z_stand, 0.1)).clamp(0.0, 1.0) - 1.0)
            + c.w_invert_escape * inv_gate * w_xy_mag
            + r_ch_guard
            + r_drop_lvl
        )

        # 以地面为参考的轮对防劈叉约束与同相前后摆腿阻尼（抑制 4 Hz 腿部抽动）
        z2 = max(self.z_stand * self.z_stand, 1e-4)
        w_clear_each = w_xpos[..., 2] - w_hg
        split_x = torch.zeros_like(e_lin)
        split_z = torch.zeros_like(e_lin)
        splay_y = torch.zeros_like(e_lin)
        center_x = torch.zeros_like(e_lin)
        for i_l, i_r in self.topo.wheel_pairs:
            split_x = split_x + (w_rel_body[..., i_l, 0] - w_rel_body[..., i_r, 0]).pow(2) / z2
            split_z = split_z + (w_clear_each[..., i_l] - w_clear_each[..., i_r]).pow(2) / z2
            splay_y = splay_y + (w_rel_body[..., i_l, 1] - self.wheel_y_nom[i_l]).pow(2) / z2
            splay_y = splay_y + (w_rel_body[..., i_r, 1] - self.wheel_y_nom[i_r]).pow(2) / z2
            center_x = center_x + (0.5 * (w_rel_body[..., i_l, 0] + w_rel_body[..., i_r, 0])).pow(2) / z2
        if self.has_non_pitch_leg:
            dq_np = (q[..., self.act_leg_idx] - self.q_default_leg) * self.non_pitch_leg_mask
            splay_y = splay_y + 0.5 * dq_np.pow(2).sum(dim=-1)
        r_fork = rec_reg_scale * (c.w_no_fork_x * split_x + c.w_no_splay_y * splay_y) + upright_gate * (c.w_no_fork_z * split_z)

        # 前向速度门控的攀爬与飞坡起跳：静止或低速时保留 45% 下限，避免顶到台阶立面
        # 或落在 30 cm 踏面时停滞卡死，同时仍以前向跃升为主导。
        v_fwd = v_h[..., 0]
        climb_gate = auto_climb.to(e_lin.dtype) * (0.45 + 0.55 * torch.sigmoid((v_fwd - 0.25) / 0.12))
        near_step_f = near_step.to(e_lin.dtype)
        fly_gate = fly_crest.to(e_lin.dtype) * torch.sigmoid((v_fwd - 0.95) / 0.20)
        over_pit_f = over_pit.to(e_lin.dtype)
        drop_f = drop_off.to(e_lin.dtype)

        in_jump = (jump_cmd > 0.1).to(e_lin.dtype)
        in_air = (jump_cmd >= 0.75).to(e_lin.dtype)
        active_jump = torch.maximum(torch.maximum(in_jump, near_step_f), torch.maximum(fly_gate, over_pit_f))
        not_jump = (1.0 - torch.maximum(active_jump, drop_f)).clamp(min=0.0)
        jump_reg_scale = (1.0 - 0.85 * active_jump) * rec_reg_scale

        # 靠近台阶、坡道或落差时放宽平地紧高度锁定，便于在短 30 cm 踏面上
        # 下蹲蓄力或充分伸展，而不受 sigma_height=0.0005 或 h_ref 跳变牵制。
        height_release = torch.maximum(near_step_f, torch.maximum(fly_gate, over_pit_f))
        height_gate = 1.0 - 0.85 * height_release
        sig_h = torch.where(torch.maximum(active_jump, drop_f) > 0.1, c.sigma_jump_height, c.sigma_height)
        r_h = upright_gate * height_gate * (
            c.w_height * torch.exp(-e_h.pow(2) / sig_h) + c.w_height_sq * (e_h.clamp(-0.28, 0.28).pow(2)) * c.sigma_height_sq
        )

        air_cap = max(c.air_clear_cap, 0.65 * self.z_stand)
        wheel_clear = (w_clear_each - self.robot_cfg.wheel_radius).min(dim=-1).values.clamp(0.0, air_cap)
        air_scale = 0.30 / max(self.z_stand, 0.12)
        vz_up = torch.nn.functional.softplus(v[..., 2], beta=4.0).clamp(max=2.5)
        need_clear = (step_ahead_h + 0.05).clamp(0.14, 0.46)
        clear_frac = (wheel_clear / need_clear).clamp(0.0, 1.15)
        under_need = torch.sigmoid((need_clear - wheel_clear) / 0.03)
        # 主动爬楼梯时的连续前进奖励（鼓励连续衔接 1 -> 2 -> 3 -> 4 级台阶）
        r_climb_prog = near_step_f * (v_fwd.clamp(0.0, 2.2) / 1.4) * 1.8
        pit_drop = over_pit_f * torch.sigmoid((h_land_ahead - 0.02 - w_xpos[..., 2].min(dim=-1).values) / 0.025)
        r_air = upright_gate * (
            c.w_air_clear * wheel_clear * air_scale * in_air
            + c.w_jump_vz * in_air * vz_up * torch.sigmoid((h_cmd - h_rel) / 0.04)
            + c.w_climb_clear * clear_frac * climb_gate
            + c.w_climb_vz * vz_up * under_need * climb_gate
            + r_climb_prog
            + c.w_fly_clear * wheel_clear * fly_gate
            + c.w_fly_vz * vz_up * fly_gate
            + c.w_unreq_air * not_jump * wheel_clear
        ) + c.w_pit_fall * pit_drop

        # 地形与冲击门控的腿部平稳惩罚：平地巡航时保持稳健，遇到起伏、落地或踉跄时释放全速悬架响应
        if self.terrain is not None:
            _, dh_loc = self.terrain.local_terrain_features(p, R)
            flat_terr = torch.sigmoid((0.018 - dh_loc.abs().amax(dim=-1)) / 0.006)
        else:
            flat_terr = torch.ones_like(e_lin)
        calm_vz = torch.sigmoid((0.35 - v[..., 2].abs()) / 0.08)
        calm_tilt = torch.sigmoid((up_z - 0.965) / 0.015)  # 约 15 度
        grounded = torch.sigmoid((0.025 - wheel_clear) / 0.008)
        steady_flat = not_jump * flat_terr * calm_vz * calm_tilt * grounded * upright_gate
        leg_still_scale = 0.06 + 0.94 * steady_flat

        n_l = self.topo.n_leg
        tau_l_n, tau_w_n, qd_l_n, qd_w_n = self._estimate_norm_torques(q, qd, a)
        da_all = (a - a_prev).pow(2).mean(dim=-1)
        da_leg = (a[..., :n_l] - a_prev[..., :n_l]).pow(2).mean(dim=-1)
        da_wheel = (a[..., n_l:] - a_prev[..., n_l:]).pow(2).mean(dim=-1)
        dda_leg = (
            (a[..., :n_l] - 2.0 * a_prev[..., :n_l] + a_prev2[..., :n_l]).pow(2).mean(dim=-1)
            if (a_prev2 is not None and c.w_action_accel < 0.0)
            else torch.zeros_like(da_leg)
        )
        r_reg = (
            c.w_lin_vel_z * not_jump * upright_gate * v_b[..., 2].pow(2)
            + c.w_ang_vel_xy * rec_reg_scale * (w_b[..., 0].pow(2) + w_b[..., 1].pow(2))
            + jump_reg_scale * (
                c.w_action_rate * da_all
                + c.w_torque_norm * (tau_l_n.pow(2).mean(dim=-1) + tau_w_n.pow(2).mean(dim=-1))
            )
            + leg_still_scale * (
                c.w_leg_action_rate * da_leg
                + 0.06 * c.w_leg_action_rate * da_wheel
                + c.w_action_accel * dda_leg
                + c.w_leg_vel_norm * qd_l_n.pow(2).mean(dim=-1)
                + c.w_leg_center_x * center_x
            )
            + c.w_wheel_vel_norm * rec_reg_scale * qd_w_n.pow(2).mean(dim=-1)
            + c.w_wheel_power_norm * rec_reg_scale * (tau_w_n * qd_w_n).abs().mean(dim=-1)
        )

        total = r_lin + r_ang + r_h + r_att + r_fork + r_air + r_reg
        if include_term:
            total = total + c.w_termination * self.termination(S).to(total.dtype)
        rew = total * self.control_dt
        if not terms:
            return rew
        return rew, {
            "e_lin": e_lin,
            "e_ang": e_ang,
            "e_height": e_h,
            "wheel_clear": wheel_clear,
            "r_lin": r_lin * self.control_dt,
            "r_ang": r_ang * self.control_dt,
            "r_h": r_h * self.control_dt,
        }
