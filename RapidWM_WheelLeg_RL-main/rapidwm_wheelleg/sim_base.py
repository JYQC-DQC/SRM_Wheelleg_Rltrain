"""共享隐式 PD / 弹簧配置、四象限 PMSM 力矩限幅及无分支零同步 BaseWheelEnv 基类。"""

from __future__ import annotations

import math
from abc import ABC, abstractmethod

import mujoco
import numpy as np
import torch

from .command import CommandLib
from .config import RobotConfig
from .mdp import UniversalMDP, XiLayout, flatten_state
from .robot import ResetPoseTable, RobotTopology
from .springs import compute_spring_force
from .terrain import ArenaTerrain


def resolve_monitor_geom_ids(m: mujoco.MjModel, cfg: RobotConfig, topo: RobotTopology) -> tuple[int, ...]:
    """直接在当前激活的 MjModel 上解析触地终止监控几何体 ID（不受附加地形几何体影响）。"""
    if cfg.termination.contact_mode == "chassis_only":
        if cfg.chassis_geoms:
            c_ids: list[int] = []
            for gn in cfg.chassis_geoms:
                gid = int(mujoco.mj_name2id(m, int(mujoco.mjtObj.mjOBJ_GEOM), gn))
                if gid >= 0:
                    c_ids.append(gid)
                else:
                    pfx = f"{gn}_s"
                    c_ids.extend(
                        g
                        for g in range(m.ngeom)
                        if (mujoco.mj_id2name(m, int(mujoco.mjtObj.mjOBJ_GEOM), g) or "").startswith(pfx)
                    )
            return tuple(c_ids)
        return tuple(
            g
            for g in range(m.ngeom)
            if int(m.geom_bodyid[g]) == topo.root_body_id and (m.geom_contype[g] != 0 or m.geom_conaffinity[g] != 0)
        )

    if cfg.wheel_geoms:
        wheel_g_set = {
            gid
            for gn in cfg.wheel_geoms
            if (gid := int(mujoco.mj_name2id(m, int(mujoco.mjtObj.mjOBJ_GEOM), gn))) >= 0
        }
    else:
        wb_set = set(topo.wheel_body_ids)
        wheel_g_set = {
            g for g in range(m.ngeom) if int(m.geom_bodyid[g]) in wb_set and (m.geom_contype[g] != 0 or m.geom_conaffinity[g] != 0)
        }
    return tuple(
        g
        for g in range(m.ngeom)
        if int(m.geom_bodyid[g]) != 0
        and g not in wheel_g_set
        and (m.geom_contype[g] != 0 or m.geom_conaffinity[g] != 0)
    )


def prepare_mj_model(xml_path: str, cfg: RobotConfig, topo: RobotTopology) -> mujoco.MjModel:
    """加载已编译的 MJCF 并配置腿部隐式 PD、轮部速度伺服及弹簧力驱动执行器。"""
    m = mujoco.MjModel.from_xml_path(xml_path)
    m.opt.timestep = float(cfg.sim.physics_dt)
    m.opt.integrator = int(mujoco.mjtIntegrator.mjINT_IMPLICITFAST)
    m.opt.solver = int(mujoco.mjtSolver.mjSOL_NEWTON)
    m.opt.cone = int(
        mujoco.mjtCone.mjCONE_PYRAMIDAL if cfg.sim.cone == "pyramidal" else mujoco.mjtCone.mjCONE_ELLIPTIC
    )
    m.opt.iterations = int(cfg.sim.solver_iters)
    m.opt.ls_iterations = int(cfg.sim.ls_iters)
    if cfg.sim.ccd_iterations is not None:
        m.opt.ccd_iterations = int(cfg.sim.ccd_iterations)
    m.opt.noslip_iterations = 0

    m.actuator_gaintype[:] = int(mujoco.mjtGain.mjGAIN_FIXED)
    m.actuator_biastype[:] = int(mujoco.mjtBias.mjBIAS_NONE)
    m.actuator_gainprm[:] = 0.0
    m.actuator_biasprm[:] = 0.0
    m.actuator_ctrllimited[:] = 0
    m.actuator_forcelimited[:] = 1
    m.actuator_dyntype[:] = 0

    for ji, aid in zip(topo.act_leg_idx, topo.leg_act_ids):
        jp = cfg.leg_act.for_joint(topo.joint_names[ji])
        m.actuator_biastype[aid] = int(mujoco.mjtBias.mjBIAS_AFFINE)
        m.actuator_gainprm[aid, 0] = jp["kp"]
        m.actuator_biasprm[aid, 1] = -jp["kp"]
        m.actuator_biasprm[aid, 2] = -jp["kd"]
        m.actuator_forcerange[aid] = [-jp["tau_max"], jp["tau_max"]]
    for ji, aid in zip(topo.act_wheel_idx, topo.wheel_act_ids):
        jp = cfg.wheel_act.for_joint(topo.joint_names[ji])
        m.actuator_biastype[aid] = int(mujoco.mjtBias.mjBIAS_AFFINE)
        m.actuator_gainprm[aid, 0] = jp["kv"]
        m.actuator_biasprm[aid, 2] = -jp["kv"]
        m.actuator_forcerange[aid] = [-jp["tau_max"], jp["tau_max"]]
    for aid in topo.spring_act_ids:
        m.actuator_gainprm[aid, 0] = 1.0
        m.actuator_forcerange[aid] = [-2000.0, 2000.0]

    mujoco.mj_setConst(m, mujoco.MjData(m))
    return m


def apply_pmsm_clip_ctrl(
    a_exec: torch.Tensor,
    q_act: torch.Tensor,
    qd_act: torch.Tensor,
    q_default: torch.Tensor,
    kp_eff: torch.Tensor,
    kd_eff: torch.Tensor,
    kv_eff: torch.Tensor,
    tau_max: torch.Tensor,
    inv_wmax: torch.Tensor,
    wheel_mask: torch.Tensor,
    action_scale: torch.Tensor,
    vel_max: torch.Tensor,
    motor_knee: float,
    pmsm_clip: bool,
) -> torch.Tensor:
    """将归一化动作转换为以 q_default 为中心的隐式 PD 控制量，并施加四象限 PMSM 力矩限幅。"""
    u_pos = q_default + action_scale * a_exec
    u_vel = torch.clamp(action_scale * a_exec, -vel_max, vel_max)
    if pmsm_clip:
        k_m = max(1.0 - motor_knee, 1e-3)
        w_r = qd_act * inv_wmax
        tau_lo = tau_max * torch.clamp((-1.0 - w_r) / k_m, -1.0, 1.0)
        tau_hi = tau_max * torch.clamp((1.0 - w_r) / k_m, -1.0, 1.0)
        pos_lo = q_act + (tau_lo + kd_eff * qd_act) / kp_eff.clamp(min=1e-6)
        pos_hi = q_act + (tau_hi + kd_eff * qd_act) / kp_eff.clamp(min=1e-6)
        u_pos = torch.minimum(torch.maximum(u_pos, pos_lo), pos_hi)
        vel_lo = qd_act + tau_lo / kv_eff.clamp(min=1e-6)
        vel_hi = qd_act + tau_hi / kv_eff.clamp(min=1e-6)
        u_vel = torch.minimum(torch.maximum(u_vel, vel_lo), vel_hi)
    return torch.where(wheel_mask, u_vel, u_pos)


def _bin_ema_w(stat: torch.Tensor, bins: torch.Tensor, x: torch.Tensor, wt: torch.Tensor, old: float) -> torch.Tensor:
    sums = torch.zeros_like(stat).index_add_(0, bins, x * wt)
    cnt = torch.zeros_like(stat).index_add_(0, bins, wt)
    return torch.where(cnt > 0, old * stat + (1.0 - old) * sums / cnt.clamp(min=1.0), stat)


def _euler_zyx_to_quat(roll: torch.Tensor, pitch: torch.Tensor, yaw: torch.Tensor) -> torch.Tensor:
    cy, sy = torch.cos(0.5 * yaw), torch.sin(0.5 * yaw)
    cp, sp = torch.cos(0.5 * pitch), torch.sin(0.5 * pitch)
    cr, sr = torch.cos(0.5 * roll), torch.sin(0.5 * roll)
    return torch.stack(
        (
            cr * cp * cy + sr * sp * sy,
            sr * cp * cy - cr * sp * sy,
            cr * sp * cy + sr * cp * sy,
            cr * cp * sy - sr * sp * cy,
        ),
        dim=-1,
    )


class BaseWheelEnv(ABC):
    """后端无关的通用轮腿环境基类，支持无分支零同步掩码复位。"""

    def __init__(
        self,
        num_envs: int,
        robot_cfg: RobotConfig,
        xml_path: str,
        topo: RobotTopology,
        reset_table: ResetPoseTable,
        cmd: CommandLib,
        mdp: UniversalMDP,
        device: str | torch.device = "cpu",
        gamma: float = 0.99,
        max_episode_steps: int = 500,
        eval_mode: bool = False,
        randomize: bool | None = None,
        seed: int = 0,
        terrain: ArenaTerrain | None = None,
        step_spawn_prob: float = 0.5,
        eval_spawns: list[tuple[float, float, float]] | None = None,
        air_reset_prob: float = 0.0,
        air_reset_height: tuple[float, float] = (0.12, 0.40),
        air_reset_tilt_rad: float = 0.0,
        fall_reset_prob: float = 0.0,
        recovery_mode: bool = False,
    ):
        self.N = int(num_envs)
        self.robot_cfg = robot_cfg
        self.xml_path = xml_path
        self.topo = topo
        self.reset_table = reset_table
        self.cmd = cmd
        self.mdp = mdp
        self.dr = robot_cfg.dr
        self.device = torch.device(device)
        self.gamma = float(gamma)
        self.eval_mode = bool(eval_mode)
        self.randomize = (not eval_mode) if randomize is None else bool(randomize)
        self.max_episode_steps = 10**9 if eval_mode else int(max_episode_steps)
        self.decim = robot_cfg.sim.decimation
        self.seed = int(seed)
        self.terrain = terrain
        self.step_spawn_prob = float(step_spawn_prob) if (terrain is not None and (terrain.plateaus or terrain.spawn_zones)) else 0.0
        self.eval_spawns = eval_spawns
        self.air_reset_prob = max(0.0, min(1.0, float(air_reset_prob)))
        _air_s = min(1.0, float(reset_table.z_stand) / 0.25)
        self.air_reset_height = (float(air_reset_height[0]) * _air_s, float(air_reset_height[1]) * _air_s)
        self.air_reset_tilt_rad = max(0.0, float(air_reset_tilt_rad))
        self.fall_reset_prob = max(0.0, min(1.0, float(fall_reset_prob)))
        self.recovery_mode = bool(recovery_mode)
        self.obstacle_drill = bool(getattr(mdp.task_cfg, "obstacle_drill", False))
        self.has_spring = robot_cfg.spring.kind != "none" and topo.n_spring > 0
        self.gen = torch.Generator(device=self.device).manual_seed(seed)

        self.xi_layout = XiLayout(self.dr, has_spring=self.has_spring, spring_bias_range=robot_cfg.spring.bias_range, device=self.device)
        self.xi = self.xi_layout.nominal(self.N, self.device)
        self.delay_substeps = torch.zeros(self.N, dtype=torch.long, device=self.device)
        self.max_delay = max(int(self.dr.delay_substeps[1]), 0) if self.randomize else 0
        self._act_ring = torch.zeros(self.N, self.max_delay + 1, topo.na, device=self.device)
        self._env_ar = torch.arange(self.N, device=self.device)

        la, wa = robot_cfg.leg_act, robot_cfg.wheel_act
        leg_ps = [la.for_joint(topo.joint_names[ji]) for ji in topo.act_leg_idx]
        whl_ps = [wa.for_joint(topo.joint_names[ji]) for ji in topo.act_wheel_idx]
        n_l, n_w = topo.n_leg, topo.n_wheel
        wheel_b = [False] * n_l + [True] * n_w
        self.wheel_mask = torch.tensor(wheel_b, dtype=torch.bool, device=self.device)
        self.kp_base = torch.tensor([p["kp"] for p in leg_ps] + [0.0] * n_w, dtype=torch.float32, device=self.device)
        self.kd_base = torch.tensor([p["kd"] for p in leg_ps] + [0.0] * n_w, dtype=torch.float32, device=self.device)
        self.kv_base = torch.tensor([0.0] * n_l + [p["kv"] for p in whl_ps], dtype=torch.float32, device=self.device)
        self.tau_max = torch.tensor(
            [p["tau_max"] for p in leg_ps] + [p["tau_max"] for p in whl_ps], dtype=torch.float32, device=self.device
        )
        self.vel_max = torch.tensor(
            [p["vel_max"] for p in leg_ps] + [p["vel_max"] for p in whl_ps], dtype=torch.float32, device=self.device
        )
        self.inv_wmax = 1.0 / self.vel_max.clamp(min=1e-6)
        self.act_scale = torch.tensor(
            [p["action_scale"] for p in leg_ps] + [p["action_scale"] for p in whl_ps], dtype=torch.float32, device=self.device
        )
        self.q_default_act = torch.cat(
            (mdp.q_default_leg.to(device=self.device, dtype=torch.float32), torch.zeros(n_w, dtype=torch.float32, device=self.device)),
            dim=0,
        )
        self.pmsm_clip = bool(la.pmsm_clip or wa.pmsm_clip)
        self.motor_knee = float(la.motor_knee)
        self.action_clip = float(robot_cfg.commands.action_clip)

        # 回合状态与统计追踪器
        self.f = torch.zeros(self.N, dtype=torch.long, device=self.device)
        self.ep_step = torch.zeros(self.N, dtype=torch.long, device=self.device)
        self.start_bin = torch.zeros(self.N, dtype=torch.long, device=self.device)
        self.a_prev = torch.zeros(self.N, topo.na, dtype=torch.float32, device=self.device)
        self.a_prev2 = torch.zeros(self.N, topo.na, dtype=torch.float32, device=self.device)
        self.ep_disc_ret = torch.zeros(self.N, dtype=torch.float32, device=self.device)
        self.ep_ret = torch.zeros(self.N, dtype=torch.float32, device=self.device)

        self.G_max = mdp.max_step_reward / (1.0 - self.gamma)
        self.bin_G = torch.zeros(cmd.num_bins, dtype=torch.float32, device=self.device)
        self.bin_w_avg = torch.full((cmd.num_bins,), 1.0 / max(cmd.num_bins, 1), dtype=torch.float32, device=self.device)

        self.push_every = (
            max(1, int(round(self.dr.push_interval_s / robot_cfg.sim.control_dt)))
            if (self.randomize and self.dr.push_interval_s > 0.0)
            else 0
        )
        self._push_countdown = torch.randint(1, max(2, self.push_every + 1), (self.N,), device=self.device, generator=self.gen)

        # 预计算复位姿态表与静态 GPU 缓冲区（CUDA Graph 内零主机到设备传输）
        self._reset_q_table = torch.tensor(reset_table.q_table, dtype=torch.float32, device=self.device)
        self._reset_z_table = torch.tensor(reset_table.heights, dtype=torch.float32, device=self.device)
        self._nom_q = torch.tensor(reset_table.q_stand, dtype=torch.float32, device=self.device)
        self._nom_z = float(reset_table.z_stand)
        self._ident_quat = torch.tensor([1.0, 0.0, 0.0, 0.0], dtype=torch.float32, device=self.device)
        if terrain is not None and terrain.terrain_mode == "all" and len(cmd.names) >= 6:
            fwd_mods = (0, 5) if self.obstacle_drill else (0, 3, 5)
            fwd_list = [i for i in range(len(cmd.names)) if i % 6 in fwd_mods]
            self._fwd_clips = torch.tensor(fwd_list, dtype=torch.long, device=self.device)
        elif len(cmd.names) >= 4:
            self._fwd_clips = torch.arange(0, len(cmd.names), 4, device=self.device)
        else:
            self._fwd_clips = None
        if terrain is not None and terrain.spawn_zones:
            zs = terrain.spawn_zones
            self._zone_x0 = torch.tensor([z.x_lo for z in zs], dtype=torch.float32, device=self.device)
            self._zone_x1 = torch.tensor([z.x_hi for z in zs], dtype=torch.float32, device=self.device)
            self._zone_y0 = torch.tensor([z.y_lo for z in zs], dtype=torch.float32, device=self.device)
            self._zone_y1 = torch.tensor([z.y_hi for z in zs], dtype=torch.float32, device=self.device)
            self._zone_yaw0 = torch.tensor([z.yaw_lo for z in zs], dtype=torch.float32, device=self.device)
            self._zone_yaw1 = torch.tensor([z.yaw_hi for z in zs], dtype=torch.float32, device=self.device)
        else:
            self._zone_x0 = self._zone_x1 = self._zone_y0 = self._zone_y1 = self._zone_yaw0 = self._zone_yaw1 = None
        if eval_spawns is not None:
            self._eval_spawns_t = torch.tensor(
                [eval_spawns[i % len(eval_spawns)] for i in range(self.N)], dtype=torch.float32, device=self.device
            )
        else:
            self._eval_spawns_t = None

        # 触地终止监控几何体集合（由具体后端根据实际加载的 xml_path MjModel 覆盖）
        self.monitor_geom_ids = (
            topo.chassis_geom_ids if robot_cfg.termination.contact_mode == "chassis_only" else topo.non_wheel_geom_ids
        )

    # --- 后端抽象钩子 ---
    @abstractmethod
    def state(self) -> tuple[torch.Tensor, ...]:
        """返回状态元组 S = (p(N,3), R(N,3,3), v_world(N,3), w_world(N,3), q_masked(N,nj), qd(N,nj))。"""

    @abstractmethod
    def _apply_masked_reset_to_sim(
        self,
        mask: torch.Tensor,
        root_pos: torch.Tensor,
        root_quat: torch.Tensor,
        root_vel_world: torch.Tensor,
        root_ang_body: torch.Tensor,
        q_joints: torch.Tensor,
        qd_joints: torch.Tensor,
    ) -> None:
        """对 mask==True 的环境执行无分支复位，避免 CPU-GPU 同步。"""

    @abstractmethod
    def _step_physics_substep(self, policy_ctrl: torch.Tensor, spring_ctrl: torch.Tensor | None) -> None:
        """施加策略控制量 policy_ctrl (N, na) 及可选弹簧控制量 spring_ctrl (N, n_spring)，并推进 1 个 physics_dt。"""

    @abstractmethod
    def _read_act_and_spring_q_qd(self) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor | None]:
        """返回驱动关节位置、速度及可选弹簧关节位置：(q_act (N, na), qd_act (N, na), q_spring (N, n_spring) | None)。"""

    @abstractmethod
    def _apply_masked_velocity_push(self, mask: torch.Tensor, dv_world: torch.Tensor, dw_body: torch.Tensor) -> None:
        """对 mask==True 的环境执行无分支外力速度扰动。"""

    def _begin_step_contact_monitor(self) -> None:
        pass

    def _get_step_contact_hit(self) -> torch.Tensor:
        return torch.zeros(self.N, dtype=torch.bool, device=self.device)

    # --- 共享无分支 RL 接口 ---
    def sample_frames(self, n: int) -> tuple[torch.Tensor, torch.Tensor]:
        c = self.cmd
        ratio = torch.nan_to_num(self.bin_G / max(self.G_max, 1e-6), nan=0.0, posinf=2.0, neginf=-2.0).clamp(-2.0, 2.0)
        soft = torch.softmax(-10.0 * ratio, dim=0)
        self.bin_w_avg.mul_(0.995).add_(0.005 * soft)
        probs = 0.5 / c.num_bins + 0.4 * soft + 0.1 * self.bin_w_avg / self.bin_w_avg.sum().clamp(min=1e-8)
        probs = torch.nan_to_num(probs, nan=1.0 / max(c.num_bins, 1)).clamp(min=1e-8)
        bins = torch.multinomial(probs, n, replacement=True)
        starts = c.bin_start[bins]
        ends = c.bin_end[bins]
        offsets = (torch.rand(n, device=self.device) * (ends - starts).float()).long()
        return (starts + offsets).clamp(max=c.num_frames - 1), bins

    def _sample_reset_batch(self, frames: torch.Tensor | None = None):
        N, dev = self.N, self.device
        if frames is None:
            if self.eval_mode:
                clip_idx = self._env_ar % len(self.cmd.names)
                frames = self.cmd.clip_start[clip_idx]
                bins = self.cmd.frame_bin[frames]
            else:
                frames, bins = self.sample_frames(N)
        else:
            bins = self.cmd.frame_bin[frames]

        if self.randomize:
            tbl_idx = torch.randint(0, self._reset_z_table.shape[0], (N,), device=dev)
            q_j = self._reset_q_table[tbl_idx]
            z0 = self._reset_z_table[tbl_idx]
            yaw = (torch.rand(N, device=dev) * 2.0 - 1.0) * math.pi
            pitch = (torch.rand(N, device=dev) * 2.0 - 1.0) * 0.08
            roll = (torch.rand(N, device=dev) * 2.0 - 1.0) * 0.05
            quat = _euler_zyx_to_quat(roll, pitch, yaw)
            v_w = torch.zeros(N, 3, device=dev)
            v_w[:, 0] = (torch.rand(N, device=dev) * 2.0 - 1.0) * 0.20
            w_b = (torch.rand(N, 3, device=dev) * 2.0 - 1.0) * 0.25
        else:
            q_j = self._nom_q.unsqueeze(0).expand(N, -1)
            z0 = torch.full((N,), self._nom_z, dtype=torch.float32, device=dev)
            quat = self._ident_quat.unsqueeze(0).expand(N, -1)
            v_w = torch.zeros(N, 3, device=dev)
            w_b = torch.zeros(N, 3, device=dev)

        qd_j = torch.zeros(N, self.topo.nj, device=dev)
        root_pos = torch.zeros(N, 3, device=dev)

        if self.eval_mode and self._eval_spawns_t is not None:
            sp = self._eval_spawns_t
            root_pos[:, 0] = sp[:, 0]
            root_pos[:, 1] = sp[:, 1]
            h_g = self.terrain.ground_height(sp[:, 0], sp[:, 1]) if self.terrain is not None else torch.zeros_like(z0)
            root_pos[:, 2] = z0 + h_g
            yaw_e = sp[:, 2]
            quat = torch.stack((torch.cos(0.5 * yaw_e), torch.zeros_like(yaw_e), torch.zeros_like(yaw_e), torch.sin(0.5 * yaw_e)), dim=-1)
        elif self._zone_x0 is not None and self.terrain is not None and self.step_spawn_prob > 0.0:
            on_step = torch.rand(N, device=dev) < self.step_spawn_prob
            n_zones = self._zone_x0.shape[0]
            z_idx = torch.randint(0, n_zones, (N,), device=dev)

            sx_zone = self._zone_x0[z_idx] + (self._zone_x1[z_idx] - self._zone_x0[z_idx]) * torch.rand(N, device=dev)
            sy_zone = self._zone_y0[z_idx] + (self._zone_y1[z_idx] - self._zone_y0[z_idx]) * torch.rand(N, device=dev)
            sx_flat = (torch.rand(N, device=dev) * 2.0 - 1.0) * 1.0
            sy_flat = (torch.rand(N, device=dev) * 2.0 - 1.0) * 1.0
            rx = torch.where(on_step, sx_zone, sx_flat)
            ry = torch.where(on_step, sy_zone, sy_flat)
            h_g = self.terrain.ground_height(rx, ry)
            root_pos[:, 0] = rx
            root_pos[:, 1] = ry
            root_pos[:, 2] = z0 + h_g

            if self.randomize:
                yaw_s = self._zone_yaw0[z_idx] + (self._zone_yaw1[z_idx] - self._zone_yaw0[z_idx]) * torch.rand(N, device=dev)
                quat_s = torch.stack((torch.cos(0.5 * yaw_s), torch.zeros_like(yaw_s), torch.zeros_like(yaw_s), torch.sin(0.5 * yaw_s)), dim=-1)
                quat = torch.where(on_step.unsqueeze(-1), quat_s, quat)
            if not self.eval_mode and self._fwd_clips is not None and self.cmd.cmd_dim == 5:
                fwd_prob = 0.75 if self.obstacle_drill else 0.50
                use_fwd = on_step & (torch.rand(N, device=dev) < fwd_prob)
                pick = self._fwd_clips[torch.randint(0, self._fwd_clips.shape[0], (N,), device=dev)]
                c_len = self.cmd.clip_len[pick]
                f_step = self.cmd.clip_start[pick] + (torch.rand(N, device=dev) * (c_len - 80).clamp(min=1).float()).long()
                frames = torch.where(use_fwd, f_step, frames)
                bins = self.cmd.frame_bin[frames]
        else:
            root_pos[:, 2] = z0

        if not self.eval_mode and self.randomize and self.air_reset_prob > 0.0:
            air_mask = torch.rand(N, device=dev) < self.air_reset_prob
            dh_lo, dh_hi = self.air_reset_height
            dz_air = dh_lo + (dh_hi - dh_lo) * torch.rand(N, device=dev)
            root_pos[:, 2] = root_pos[:, 2] + torch.where(air_mask, dz_air, torch.zeros_like(dz_air))
            if self.air_reset_tilt_rad > 0.0:
                yaw_a = (torch.rand(N, device=dev) * 2.0 - 1.0) * math.pi
                pit_a = (torch.rand(N, device=dev) * 2.0 - 1.0) * self.air_reset_tilt_rad
                rol_a = (torch.rand(N, device=dev) * 2.0 - 1.0) * self.air_reset_tilt_rad
                quat = torch.where(air_mask.unsqueeze(-1), _euler_zyx_to_quat(rol_a, pit_a, yaw_a), quat)
                dw_air = (torch.rand(N, 3, device=dev) * 2.0 - 1.0) * 1.5
                w_b = torch.where(air_mask.unsqueeze(-1), dw_air, w_b)
            else:
                yaw_a = (torch.rand(N, device=dev) * 2.0 - 1.0) * math.pi
            if self.obstacle_drill:
                v_fwd_air = 0.4 + 2.0 * torch.rand(N, device=dev)
                v_lat_air = (torch.rand(N, device=dev) * 2.0 - 1.0) * 0.25
                ca, sa = torch.cos(yaw_a), torch.sin(yaw_a)
                dv_air = torch.stack((v_fwd_air * ca - v_lat_air * sa, v_fwd_air * sa + v_lat_air * ca), dim=-1)
            else:
                dv_air = (torch.rand(N, 2, device=dev) * 2.0 - 1.0) * 0.65
            v_w[:, :2] = torch.where(air_mask.unsqueeze(-1), dv_air, v_w[:, :2])

        if not self.eval_mode and self.randomize and self.fall_reset_prob > 0.0:
            fall_mask = torch.rand(N, device=dev) < self.fall_reset_prob
            # 在开阔平地（x ∈ [-3, -0.5], y ∈ [-1, 1]）生成倾倒/侧翻初始状态，并使用闭环有效的 q_table
            fx = -3.0 + 2.5 * torch.rand(N, device=dev)
            fy = (torch.rand(N, device=dev) * 2.0 - 1.0) * 1.0
            fh_g = self.terrain.ground_height(fx, fy) if self.terrain is not None else torch.zeros(N, device=dev)
            regime = torch.rand(N, device=dev)
            sgn_p = torch.where(torch.rand(N, device=dev) < 0.5, 1.0, -1.0)
            sgn_r = torch.where(torch.rand(N, device=dev) < 0.5, 1.0, -1.0)
            # 35% 完全倒扣（135..180°）、30% 前后俯仰倾倒（60..135°）、25% 侧翻（48..125°）、10% 失衡踉跄
            is_inv = regime < 0.35
            is_pitch = (regime >= 0.35) & (regime < 0.65)
            is_roll = (regime >= 0.65) & (regime < 0.90)
            inv_pitch = torch.rand(N, device=dev) < 0.60
            pit_inv = torch.where(inv_pitch, sgn_p * (2.35 + 0.79 * torch.rand(N, device=dev)), (torch.rand(N, device=dev) * 2.0 - 1.0) * 0.45)
            rol_inv = torch.where(inv_pitch, (torch.rand(N, device=dev) * 2.0 - 1.0) * 0.45, sgn_r * (2.20 + 0.94 * torch.rand(N, device=dev)))
            pit_f = torch.where(
                is_inv,
                pit_inv,
                torch.where(
                    is_pitch,
                    sgn_p * (1.05 + 1.30 * torch.rand(N, device=dev)),
                    torch.where(is_roll, (torch.rand(N, device=dev) * 2.0 - 1.0) * 0.40, sgn_p * (0.60 + 0.45 * torch.rand(N, device=dev))),
                ),
            )
            rol_f = torch.where(
                is_inv,
                rol_inv,
                torch.where(
                    is_roll,
                    sgn_r * (0.85 + 1.30 * torch.rand(N, device=dev)),
                    torch.where(is_pitch, (torch.rand(N, device=dev) * 2.0 - 1.0) * 0.35, sgn_r * (0.55 + 0.45 * torch.rand(N, device=dev))),
                ),
            )
            yaw_f = (torch.rand(N, device=dev) * 2.0 - 1.0) * math.pi
            fz_base = fh_g + max(self.topo.chassis_bottom_offset, 0.12) + 0.05 + 0.09 * torch.rand(N, device=dev)
            fz = torch.where(is_inv, fh_g + 0.28 + 0.08 * torch.rand(N, device=dev), fz_base)
            fpos = torch.stack((fx, fy, fz), dim=-1)
            fquat = _euler_zyx_to_quat(rol_f, pit_f, yaw_f)
            fm1 = fall_mask.unsqueeze(-1)
            root_pos = torch.where(fm1, fpos, root_pos)
            quat = torch.where(fm1, fquat, quat)
            v_w = torch.where(fm1, (torch.rand(N, 3, device=dev) * 2.0 - 1.0) * 0.35, v_w)
            w_b = torch.where(fm1, (torch.rand(N, 3, device=dev) * 2.0 - 1.0) * 1.80, w_b)

        return frames, bins, root_pos, quat, v_w, w_b, q_j, qd_j

    def reset_masked(self, mask: torch.Tensor, frames: torch.Tensor | None = None) -> None:
        """零主机同步的无分支掩码复位（兼容 CUDA Graph）。"""
        frames_n, bins_n, rpos, rquat, rv, rw, qj, qdj = self._sample_reset_batch(frames)
        self._apply_masked_reset_to_sim(mask, rpos, rquat, rv, rw, qj, qdj)

        m1 = mask.unsqueeze(-1)
        self.f.copy_(torch.where(mask, frames_n, self.f))
        self.start_bin.copy_(torch.where(mask, bins_n, self.start_bin))
        self.ep_step.masked_fill_(mask, 0)
        self.a_prev.masked_fill_(m1, 0.0)
        self.a_prev2.masked_fill_(m1, 0.0)
        self.ep_disc_ret.masked_fill_(mask, 0.0)
        self.ep_ret.masked_fill_(mask, 0.0)
        self._act_ring.masked_fill_(m1.unsqueeze(1), 0.0)
        if self.has_spring and self.randomize:
            sb = (torch.rand(self.N, device=self.device) * 2.0 - 1.0) * self.robot_cfg.spring.bias_range
            self.xi[:, 7].copy_(torch.where(mask, sb, self.xi[:, 7]))
        if self.push_every > 0:
            cd = torch.randint(1, self.push_every + 1, (self.N,), device=self.device)
            self._push_countdown.copy_(torch.where(mask, cd, self._push_countdown))

    def reset(self, env_ids: torch.Tensor | None = None, frames: torch.Tensor | None = None) -> None:
        if env_ids is None:
            mask = torch.ones(self.N, dtype=torch.bool, device=self.device)
        else:
            mask = torch.zeros(self.N, dtype=torch.bool, device=self.device)
            mask[env_ids] = True
        self.reset_masked(mask, frames=frames)

    def observe(self, add_noise: bool | None = None) -> torch.Tensor:
        o = self.mdp.obs(self.state(), self.a_prev)
        noisy = self.randomize if add_noise is None else bool(add_noise)
        return self.mdp.add_noise(o) if noisy else o

    def _maybe_push_masked(self, S: tuple[torch.Tensor, ...]) -> None:
        if self.push_every <= 0:
            return
        self._push_countdown.sub_(1)
        due = self._push_countdown <= 0
        # 推力门控：仅对直立且触地的环境施加外力扰动
        fire = due & self.mdp.push_gate(S[0], S[1])
        dv = torch.zeros(self.N, 3, device=self.device)
        dv[:, :2] = (torch.rand(self.N, 2, device=self.device) * 2.0 - 1.0) * self.dr.push_vel_xy
        dv[:, 2] = (torch.rand(self.N, device=self.device) * 2.0 - 1.0) * (0.25 * self.dr.push_vel_xy)
        dw = torch.zeros(self.N, 3, device=self.device)
        dw[:, :2] = (torch.rand(self.N, 2, device=self.device) * 2.0 - 1.0) * self.dr.push_ang_xy
        dw[:, 2] = (torch.rand(self.N, device=self.device) * 2.0 - 1.0) * (1.50 * self.dr.push_ang_xy)
        self._apply_masked_velocity_push(fire, dv, dw)
        self._push_countdown.copy_(torch.where(due, torch.full_like(self._push_countdown, self.push_every), self._push_countdown))

    def step_core(self, a: torch.Tensor) -> dict[str, torch.Tensor]:
        """推进 1 个控制步物理仿真且不复位已结束环境（兼容 CUDA Graph）。"""
        a = torch.clamp(a.to(device=self.device, dtype=torch.float32), -self.action_clip, self.action_clip)
        S = self.state()
        f_cur = self.f.clone()
        xi_cur = self.xi.clone()
        a_prev_cur = self.a_prev.clone()
        a_prev2_cur = self.a_prev2.clone()

        self._maybe_push_masked(S)
        self._begin_step_contact_monitor()

        ps = self.xi[:, 2:3]
        kp_eff = self.kp_base.unsqueeze(0) * ps
        kd_eff = self.kd_base.unsqueeze(0) * ps
        kv_eff = self.kv_base.unsqueeze(0) * ps
        d_idx = self.delay_substeps.clamp(0, self.max_delay)
        spring_bias = self.xi[:, 7:8] if self.has_spring else None

        for _ in range(self.decim):
            if self.max_delay > 0:
                self._act_ring.copy_(torch.cat((a.unsqueeze(1), self._act_ring[:, :-1]), dim=1))
                a_exec = self._act_ring[self._env_ar, d_idx]
            else:
                a_exec = a
            q_act, qd_act, q_sp = self._read_act_and_spring_q_qd()
            p_ctrl = apply_pmsm_clip_ctrl(
                a_exec=a_exec,
                q_act=q_act,
                qd_act=qd_act,
                q_default=self.q_default_act.unsqueeze(0),
                kp_eff=kp_eff,
                kd_eff=kd_eff,
                kv_eff=kv_eff,
                tau_max=self.tau_max.unsqueeze(0),
                inv_wmax=self.inv_wmax.unsqueeze(0),
                wheel_mask=self.wheel_mask.unsqueeze(0),
                action_scale=self.act_scale.unsqueeze(0),
                vel_max=self.vel_max.unsqueeze(0),
                motor_knee=self.motor_knee,
                pmsm_clip=self.pmsm_clip,
            )
            sp_ctrl = (
                compute_spring_force(self.robot_cfg.spring, q_sp, spring_bias)
                if (self.has_spring and q_sp is not None and spring_bias is not None)
                else None
            )
            self._step_physics_substep(p_ctrl, sp_ctrl)

        S1 = self.state()
        clip_end = self.cmd.clip_end[self.cmd.clip_id[f_cur]]
        f1 = torch.minimum(f_cur + 1, clip_end)
        contact_hit = self._get_step_contact_hit()
        rew = self.mdp.reward(S1, f1, a, a_prev_cur, a_prev2=a_prev2_cur)
        term_state = self.mdp.termination(S1)
        if self.recovery_mode and not self.eval_mode:
            # 恢复模式回合不提前终止，但对直立状态下的底盘/连杆刮地施加严格惩罚
            upright_hit = contact_hit & (S1[1][:, 2, 2] > 0.75)
            rew = rew - 12.0 * self.mdp.control_dt * upright_hit.to(rew.dtype)
            term = term_state
        elif self.obstacle_drill and not self.eval_mode:
            # 障碍训练阶段，底盘轻触与落地瞬间压缩改为施加强连续惩罚而非单帧即死，
            # 以便策略跨过第 1 级台阶后继续衔接第 2/3/4 级台阶；仅在真正翻车（>60°）、重度触底或数值发散时终止。
            hit_w = self.mdp.rw.w_contact_hit if self.mdp.rw.w_contact_hit < 0.0 else -16.0
            rew = rew + hit_w * self.mdp.control_dt * contact_hit.to(rew.dtype)
            h_rel = self.mdp.relative_height(S1[0])
            overturn = S1[1][:, 2, 2] < 0.50
            belly_crash = h_rel < 0.125
            fast = S1[2].norm(dim=-1) > self.mdp.term_speed
            bad = ~torch.isfinite(S1[4]).all(dim=-1) | ~torch.isfinite(S1[5]).all(dim=-1) | (S1[0][:, 2] < -0.20)
            term = overturn | belly_crash | fast | bad
        else:
            extra_hit = contact_hit & (~term_state)
            hit_w = self.mdp.rw.w_contact_hit if self.mdp.rw.w_contact_hit < 0.0 else self.mdp.rw.w_termination
            rew = rew + hit_w * self.mdp.control_dt * extra_hit.to(rew.dtype)
            term = term_state | contact_hit

        self.ep_step.add_(1)
        trunc = (self.ep_step >= self.max_episode_steps) | (f1 >= clip_end)
        done = term | trunc

        self.ep_disc_ret.add_((self.gamma ** (self.ep_step.float() - 1.0)) * rew)
        self.ep_ret.add_(rew)
        self.a_prev2.copy_(a_prev_cur)
        self.a_prev.copy_(a)
        self.f.copy_(f1)

        return {
            "s": flatten_state(S),
            "s1": flatten_state(S1),
            "a": a,
            "a_prev": a_prev_cur,
            "r": rew,
            "done": done,
            "term": term,
            "contact_hit": contact_hit,
            "f": f_cur,
            "xi": xi_cur,
        }

    def step_tail_masked(self, out: dict[str, torch.Tensor]) -> dict[str, torch.Tensor]:
        """零主机同步的无分支回合统计更新与掩码复位（兼容 CUDA Graph）。"""
        done, term = out["done"], out["term"]
        dw = done.float()
        T = self.ep_step.float().clamp(min=1.0)
        G = self.ep_disc_ret + torch.where(term, 0.0, (self.gamma ** T) * (self.ep_ret / T) / (1.0 - self.gamma))
        self.bin_G.copy_(_bin_ema_w(self.bin_G, self.start_bin, G, dw, 0.85))
        n_done = dw.sum()
        out["n_done"] = n_done
        out["ep_len_sum"] = (T * dw).sum()
        out["ep_ret_norm_sum"] = (self.ep_ret / (T * self.mdp.max_step_reward) * dw).sum()
        self.reset_masked(done)
        return out

    def step(self, a: torch.Tensor) -> dict[str, torch.Tensor]:
        out = self.step_core(a)
        if not self.eval_mode:
            return self.step_tail_masked(out)
        return out
