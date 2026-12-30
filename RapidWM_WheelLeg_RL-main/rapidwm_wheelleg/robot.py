"""RobotTopology 拓扑解析器与基于物理仿真的多高度复位标定（无需手写 IK）。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass

import mujoco
import numpy as np
import torch

from .config import PKG_ROOT, RobotConfig
from .diff_fk import DiffFK
from .rotations import quat_to_mat
from .springs import compute_spring_force

RESET_CACHE_DIR = os.path.join(PKG_ROOT, ".cache", "reset_tables")


def _match_joints(all_names: list[str], patterns: tuple[str, ...]) -> list[int]:
    matched: list[int] = []
    for pat in patterns:
        for i, name in enumerate(all_names):
            if re.fullmatch(pat, name) and i not in matched:
                matched.append(i)
    return matched


def _geom_bottom_points(m: mujoco.MjModel, gids: list[int], root_body_id: int) -> np.ndarray:
    """在 root_body 坐标系下提取底面离地间隙采样点（不含焊接子 body）。"""
    pts: list[np.ndarray] = []
    min_z = float("inf")
    x_lo, x_hi, y_lo, y_hi = float("inf"), float("-inf"), float("inf"), float("-inf")
    for gid in gids:
        if int(m.geom_bodyid[gid]) != root_body_id:
            continue
        pos = np.array(m.geom_pos[gid], dtype=np.float64)
        rot = np.zeros(9, dtype=np.float64)
        mujoco.mju_quat2Mat(rot, m.geom_quat[gid])
        R = rot.reshape(3, 3)
        gtype = int(m.geom_type[gid])
        sz = np.array(m.geom_size[gid], dtype=np.float64)
        if gtype == int(mujoco.mjtGeom.mjGEOM_BOX):
            corners = np.array(
                [[sx * sz[0], sy * sz[1], sz_ * sz[2]] for sx in (-1, 1) for sy in (-1, 1) for sz_ in (-1, 1)],
                dtype=np.float64,
            )
            w = pos[None, :] + corners @ R.T
        elif gtype in (int(mujoco.mjtGeom.mjGEOM_SPHERE), int(mujoco.mjtGeom.mjGEOM_CAPSULE), int(mujoco.mjtGeom.mjGEOM_CYLINDER)):
            r = float(sz[0])
            h = float(sz[1]) if gtype != int(mujoco.mjtGeom.mjGEOM_SPHERE) else 0.0
            w = np.array(
                [
                    pos + np.array([0.0, 0.0, -(r + h)]),
                    pos + np.array([r, r, -r]),
                    pos + np.array([-r, -r, -r]),
                ],
                dtype=np.float64,
            )
        else:
            w = pos[None, :]
        min_z = min(min_z, float(w[:, 2].min()))
        x_lo = min(x_lo, float(w[:, 0].min()))
        x_hi = max(x_hi, float(w[:, 0].max()))
        y_lo = min(y_lo, float(w[:, 1].min()))
        y_hi = max(y_hi, float(w[:, 1].max()))

    if not math.isfinite(min_z):
        min_z, x_lo, x_hi, y_lo, y_hi = -0.04, -0.06, 0.06, -0.06, 0.06
    xc, yc = 0.5 * (x_lo + x_hi), 0.5 * (y_lo + y_hi)
    pts = [
        np.array([xc, yc, min_z], dtype=np.float32),
        np.array([x_hi, y_hi, min_z], dtype=np.float32),
        np.array([x_hi, y_lo, min_z], dtype=np.float32),
        np.array([x_lo, y_hi, min_z], dtype=np.float32),
        np.array([x_lo, y_lo, min_z], dtype=np.float32),
        # 索引 5..8：防刮擦缓冲裕度探测点（仅用于 r_ch_guard，不触发硬摔倒终止条件）
        np.array([x_hi + 0.04, yc, min_z], dtype=np.float32),
        np.array([x_lo - 0.04, yc, min_z], dtype=np.float32),
        np.array([xc, y_hi + 0.01, min_z], dtype=np.float32),
        np.array([xc, y_lo - 0.01, min_z], dtype=np.float32),
    ]
    return np.stack(pts, axis=0)


@dataclass(frozen=True)
class RobotTopology:
    """基于 MjModel 与 RobotConfig 动态解析得到的模型索引结构（无硬编码）。"""

    root_body_id: int
    joint_names: tuple[str, ...]
    qpos_adr: tuple[int, ...]
    qvel_adr: tuple[int, ...]
    q_lo: tuple[float, ...]
    q_hi: tuple[float, ...]
    act_leg_idx: tuple[int, ...]          # 对应 joint_names 中的索引
    act_wheel_idx: tuple[int, ...]        # 对应 joint_names 中的索引
    spring_idx: tuple[int, ...]           # 对应 joint_names 中的索引
    passive_idx: tuple[int, ...]          # 对应 joint_names 中的索引
    act_joint_idx: tuple[int, ...]        # act_leg_idx + act_wheel_idx（策略动作顺序）
    is_wheel: tuple[bool, ...]
    leg_act_ids: tuple[int, ...]          # act_leg_idx 对应的 MjModel 执行器 ID
    wheel_act_ids: tuple[int, ...]        # act_wheel_idx 对应的 MjModel 执行器 ID
    spring_act_ids: tuple[int, ...]       # spring_idx 对应的 MjModel 执行器 ID
    policy_act_ids: tuple[int, ...]       # 策略执行器 ID（腿部 + 轮部）
    wheel_body_ids: tuple[int, ...]
    wheel_geom_ids: tuple[int, ...]
    chassis_geom_ids: tuple[int, ...]
    non_wheel_geom_ids: tuple[int, ...]
    wheel_pairs: tuple[tuple[int, int], ...]
    chassis_bottom_pts: np.ndarray        # root_body 坐标系下的底盘底面采样点（float32）

    @property
    def nj(self) -> int:
        return len(self.joint_names)

    @property
    def na(self) -> int:
        return len(self.act_joint_idx)

    @property
    def n_leg(self) -> int:
        return len(self.act_leg_idx)

    @property
    def n_wheel(self) -> int:
        return len(self.act_wheel_idx)

    @property
    def n_spring(self) -> int:
        return len(self.spring_idx)

    @property
    def chassis_bottom_offset(self) -> float:
        """root_body 原点向下至底盘最低点的正距离（单位：m）。"""
        return float(max(0.0, -float(self.chassis_bottom_pts[:, 2].min())))

    @classmethod
    def from_mj_model(cls, m: mujoco.MjModel, cfg: RobotConfig) -> "RobotTopology":
        root_bid = int(mujoco.mj_name2id(m, int(mujoco.mjtObj.mjOBJ_BODY), cfg.root_body))
        if root_bid < 0:
            raise ValueError(f"root_body={cfg.root_body!r} not found in MjModel")

        all_names, qpos_adr, qvel_adr, q_lo, q_hi = [], [], [], [], []
        for j in range(m.njnt):
            if int(m.jnt_type[j]) == int(mujoco.mjtJoint.mjJNT_FREE):
                continue
            jname = mujoco.mj_id2name(m, int(mujoco.mjtObj.mjOBJ_JOINT), j) or f"j{j}"
            if any(re.fullmatch(p, jname) for p in cfg.joints.ignore):
                continue
            all_names.append(jname)
            qpos_adr.append(int(m.jnt_qposadr[j]))
            qvel_adr.append(int(m.jnt_dofadr[j]))
            if int(m.jnt_limited[j]):
                q_lo.append(float(m.jnt_range[j, 0]))
                q_hi.append(float(m.jnt_range[j, 1]))
            else:
                q_lo.append(-10.0)
                q_hi.append(10.0)

        act_leg = _match_joints(all_names, cfg.joints.leg_act)
        act_wheel = _match_joints(all_names, cfg.joints.wheel_act)
        spring = _match_joints(all_names, cfg.joints.spring)
        if not act_leg:
            raise ValueError(f"[{cfg.id}] No leg_act joints matched {cfg.joints.leg_act} in {all_names}")
        if not act_wheel:
            raise ValueError(f"[{cfg.id}] No wheel_act joints matched {cfg.joints.wheel_act} in {all_names}")

        special = set(act_leg) | set(act_wheel) | set(spring)
        passive = [i for i in range(len(all_names)) if i not in special]
        act_joint_idx = act_leg + act_wheel
        is_wheel = tuple(i in set(act_wheel) for i in range(len(all_names)))

        # 建立关节名到执行器 ID 的映射
        jnt_to_act: dict[str, int] = {}
        for aid in range(m.nu):
            if int(m.actuator_trntype[aid]) == int(mujoco.mjtTrn.mjTRN_JOINT):
                jid = int(m.actuator_trnid[aid, 0])
                jname = mujoco.mj_id2name(m, int(mujoco.mjtObj.mjOBJ_JOINT), jid) or ""
                jnt_to_act[jname] = aid

        def _act_ids(indices: list[int]) -> tuple[int, ...]:
            ids = []
            for idx in indices:
                jn = all_names[idx]
                if jn not in jnt_to_act:
                    raise ValueError(f"[{cfg.id}] Actuator missing for joint {jn!r}")
                ids.append(jnt_to_act[jn])
            return tuple(ids)

        leg_act_ids = _act_ids(act_leg)
        wheel_act_ids = _act_ids(act_wheel)
        spring_act_ids = _act_ids(spring)

        wheel_body_ids = tuple(
            int(mujoco.mj_name2id(m, int(mujoco.mjtObj.mjOBJ_BODY), bn)) for bn in cfg.wheel_bodies
        )
        if any(b < 0 for b in wheel_body_ids):
            raise ValueError(f"[{cfg.id}] Missing wheel_bodies in MjModel: {cfg.wheel_bodies}")

        if cfg.wheel_geoms:
            wheel_geom_ids = tuple(
                int(mujoco.mj_name2id(m, int(mujoco.mjtObj.mjOBJ_GEOM), gn)) for gn in cfg.wheel_geoms
            )
        else:
            wb_set = set(wheel_body_ids)
            wheel_geom_ids = tuple(
                g for g in range(m.ngeom) if int(m.geom_bodyid[g]) in wb_set and (m.geom_contype[g] != 0 or m.geom_conaffinity[g] != 0)
            )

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
            chassis_geom_ids = tuple(c_ids)
        else:
            chassis_geom_ids = tuple(
                g
                for g in range(m.ngeom)
                if int(m.geom_bodyid[g]) == root_bid and (m.geom_contype[g] != 0 or m.geom_conaffinity[g] != 0)
            )

        wheel_g_set = set(wheel_geom_ids)
        non_wheel_geom_ids = tuple(
            g
            for g in range(m.ngeom)
            if int(m.geom_bodyid[g]) != 0
            and g not in wheel_g_set
            and (m.geom_contype[g] != 0 or m.geom_conaffinity[g] != 0)
        )

        if cfg.joints.wheel_pairs:
            wheel_pairs = cfg.joints.wheel_pairs
        elif len(wheel_body_ids) == 2:
            wheel_pairs = ((0, 1),)
        else:
            wheel_pairs = tuple((i, i + 1) for i in range(0, len(wheel_body_ids) - 1, 2))

        bottom_pts = _geom_bottom_points(m, list(chassis_geom_ids), root_bid)
        return cls(
            root_body_id=root_bid,
            joint_names=tuple(all_names),
            qpos_adr=tuple(qpos_adr),
            qvel_adr=tuple(qvel_adr),
            q_lo=tuple(q_lo),
            q_hi=tuple(q_hi),
            act_leg_idx=tuple(act_leg),
            act_wheel_idx=tuple(act_wheel),
            spring_idx=tuple(spring),
            passive_idx=tuple(passive),
            act_joint_idx=tuple(act_joint_idx),
            is_wheel=is_wheel,
            leg_act_ids=leg_act_ids,
            wheel_act_ids=wheel_act_ids,
            spring_act_ids=spring_act_ids,
            policy_act_ids=leg_act_ids + wheel_act_ids,
            wheel_body_ids=wheel_body_ids,
            wheel_geom_ids=wheel_geom_ids,
            chassis_geom_ids=chassis_geom_ids,
            non_wheel_geom_ids=non_wheel_geom_ids,
            wheel_pairs=wheel_pairs,
            chassis_bottom_pts=bottom_pts,
        )


@dataclass(frozen=True)
class ResetPoseTable:
    """经标定的多高度静平衡姿态表与零动作参考位姿 q_default。"""

    heights: np.ndarray          # 根部高度 z，形状 (M,) float32
    q_table: np.ndarray          # 经闭环投影的关节角度表，形状 (M, nj) float32
    z_stand: float
    q_stand: np.ndarray          # z_stand 对应的静平衡关节角，形状 (nj,) float32
    q_default_leg: np.ndarray    # 零动作腿部 PD 参考角，形状 (n_leg,) float32
    max_loop_err_mm: float


def _max_equality_err_mm(m: mujoco.MjModel, d: mujoco.MjData) -> float:
    if m.neq == 0:
        return 0.0
    max_e = 0.0
    for i in range(m.neq):
        if int(m.eq_type[i]) != int(mujoco.mjtEq.mjEQ_CONNECT):
            continue
        o1, o2 = int(m.eq_obj1id[i]), int(m.eq_obj2id[i])
        if int(m.eq_objtype[i]) == int(mujoco.mjtObj.mjOBJ_SITE):
            p1, p2 = d.site_xpos[o1], d.site_xpos[o2]
        else:
            anc1 = np.array(m.eq_data[i, 0:3], dtype=np.float64)
            anc2 = np.array(m.eq_data[i, 3:6], dtype=np.float64)
            p1 = d.xpos[o1] + d.xmat[o1].reshape(3, 3) @ anc1
            p2 = d.xpos[o2] + d.xmat[o2].reshape(3, 3) @ anc2
        max_e = max(max_e, float(np.linalg.norm(p1 - p2)) * 1000.0)
    return max_e


def _infer_height_sweep_dir(m: mujoco.MjModel, cfg: RobotConfig, topo: RobotTopology) -> np.ndarray:
    if cfg.reset.height_sweep_dir:
        arr = np.array(cfg.reset.height_sweep_dir, dtype=np.float64)
        if len(arr) != topo.n_leg:
            raise ValueError(f"height_sweep_dir len={len(arr)} != n_leg={topo.n_leg}")
        return arr / max(float(np.max(np.abs(arr))), 1e-6)

    # 在 default_pose 处自动计算 DiffFK 雅可比方向：驱动轮子向下（-z）伸展
    with torch.enable_grad():
        fk = DiffFK.from_mj_model(m, topo, device="cpu")
        p = torch.zeros(1, 3)
        R = torch.eye(3).unsqueeze(0)
        q0 = [float(cfg.reset.default_pose.get(jn, 0.0)) for jn in topo.joint_names]
        q = torch.tensor([q0], dtype=torch.float32, requires_grad=True)
        xpos, _ = fk(p, R, q)
        # 最大化底盘相对轮子的高度等价于最小化轮子平均 z 坐标
        loss_z = xpos[0, :, 2].mean()
        loss_z.backward()
        g_z = q.grad[0, list(topo.act_leg_idx)].detach().numpy()
    if float(np.max(np.abs(g_z))) < 1e-6:
        return np.ones(topo.n_leg, dtype=np.float64)
    return -g_z / float(np.max(np.abs(g_z)))


def _settle_single_pose(
    m_pd: mujoco.MjModel,
    cfg: RobotConfig,
    topo: RobotTopology,
    q_leg_target: np.ndarray,
    steps: int,
    q_init_all: np.ndarray | None = None,
    z_init: float | None = None,
) -> tuple[float, np.ndarray, float]:
    d = mujoco.MjData(m_pd)
    mujoco.mj_resetData(m_pd, d)
    d.qpos[2] = float(z_init if z_init is not None else cfg.reset.z_init)
    d.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
    if q_init_all is not None:
        d.qpos[list(topo.qpos_adr)] = q_init_all
    else:
        for jname, val in cfg.reset.default_pose.items():
            if jname in topo.joint_names:
                idx = topo.joint_names.index(jname)
                d.qpos[topo.qpos_adr[idx]] = val
        for k, j_idx in enumerate(topo.act_leg_idx):
            d.qpos[topo.qpos_adr[j_idx]] = float(q_leg_target[k])
    mujoco.mj_forward(m_pd, d)

    zero_bias = torch.zeros(1, max(topo.n_spring, 1), dtype=torch.float32)
    decim = cfg.sim.decimation
    for _ in range(steps):
        # 离线静态姿态标定期间保持底盘竖直（仅约束俯仰/横滚，z 轴自由）
        d.qpos[0:2] = 0.0
        d.qpos[3:7] = [1.0, 0.0, 0.0, 0.0]
        d.qvel[0:2] = 0.0
        d.qvel[3:6] = 0.0
        for k, aid in enumerate(topo.leg_act_ids):
            d.ctrl[aid] = float(q_leg_target[k])
        for aid in topo.wheel_act_ids:
            d.ctrl[aid] = 0.0
        if topo.n_spring > 0:
            q_sp = torch.tensor([d.qpos[topo.qpos_adr[i]] for i in topo.spring_idx], dtype=torch.float32).unsqueeze(0)
            f_sp = compute_spring_force(cfg.spring, q_sp, zero_bias[:, : topo.n_spring])[0].numpy()
            for k, aid in enumerate(topo.spring_act_ids):
                d.ctrl[aid] = float(f_sp[k])
        for _ in range(decim):
            mujoco.mj_step(m_pd, d)

    mujoco.mj_forward(m_pd, d)
    q_all = np.array([d.qpos[adr] for adr in topo.qpos_adr], dtype=np.float32)
    for idx in topo.act_wheel_idx:
        q_all[idx] = 0.0
    err_mm = _max_equality_err_mm(m_pd, d)
    return float(d.qpos[2]), q_all, err_mm


def _prepare_calibration_model(m_src: mujoco.MjModel, cfg: RobotConfig, topo: RobotTopology) -> mujoco.MjModel:
    import copy

    m = copy.copy(m_src)
    m.opt.timestep = float(cfg.sim.physics_dt)
    m.opt.integrator = int(mujoco.mjtIntegrator.mjINT_IMPLICITFAST)
    m.opt.solver = int(mujoco.mjtSolver.mjSOL_NEWTON)
    m.opt.iterations = int(cfg.sim.solver_iters)
    m.opt.ls_iterations = int(cfg.sim.ls_iters)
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


def _reset_cache_path(cfg: RobotConfig, topo: RobotTopology, cache_dir: str) -> str:
    payload = {
        "id": cfg.id,
        "joints": topo.joint_names,
        "reset": vars(cfg.reset),
        "height_range": cfg.commands.height_range,
        "leg_act": vars(cfg.leg_act),
        "spring": vars(cfg.spring),
        "physics_dt": cfg.sim.physics_dt,
    }
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    return os.path.join(cache_dir, f"{cfg.id}_reset_{key}.json")


def calibrate_reset_table(
    m: mujoco.MjModel,
    cfg: RobotConfig,
    topo: RobotTopology,
    use_cache: bool = True,
    cache_dir: str = RESET_CACHE_DIR,
) -> ResetPoseTable:
    """通过 CPU MuJoCo 静置收敛构建多高度平衡复位表（按配置哈希缓存）。"""
    cpath = _reset_cache_path(cfg, topo, cache_dir)
    if use_cache and os.path.exists(cpath):
        with open(cpath, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return ResetPoseTable(
            heights=np.array(d["heights"], dtype=np.float32),
            q_table=np.array(d["q_table"], dtype=np.float32),
            z_stand=float(d["z_stand"]),
            q_stand=np.array(d["q_stand"], dtype=np.float32),
            q_default_leg=np.array(d["q_default_leg"], dtype=np.float32),
            max_loop_err_mm=float(d["max_loop_err_mm"]),
        )

    m_pd = _prepare_calibration_model(m, cfg, topo)
    sweep_dir = _infer_height_sweep_dir(m, cfg, topo)
    base_leg = np.array([cfg.reset.default_pose.get(topo.joint_names[i], 0.0) for i in topo.act_leg_idx], dtype=np.float64)

    n_pts = max(3, int(cfg.reset.height_table_points))
    h_lo, h_hi = cfg.commands.height_range

    def _run_sweep(
        u_vals: np.ndarray,
        steps_per: int,
        seed_pose: tuple[float, np.ndarray] | None = None,
    ) -> list[tuple[float, float, np.ndarray, float]]:
        out: list[tuple[float, float, np.ndarray, float]] = []
        mid = int(np.argmin(np.abs(u_vals))) if seed_pose is None else 0
        seed_z, seed_q = (seed_pose[0], seed_pose[1]) if seed_pose is not None else (None, None)
        zm, qm, em = _settle_single_pose(
            m_pd, cfg, topo, base_leg + float(u_vals[mid]) * sweep_dir,
            steps=max(45, cfg.reset.settle_steps // 2),
            q_init_all=seed_q,
            z_init=seed_z,
        )
        if em <= cfg.reset.max_loop_err_mm and zm > topo.chassis_bottom_offset + 0.008:
            out.append((float(u_vals[mid]), zm, qm, em))
        for indices in (range(mid + 1, len(u_vals)), range(mid - 1, -1, -1)):
            prev_q, prev_z = qm, zm
            for idx in indices:
                u_v = float(u_vals[idx])
                q_tgt = base_leg + u_v * sweep_dir
                z_s, q_s, err_mm = _settle_single_pose(
                    m_pd, cfg, topo, q_tgt, steps=steps_per, q_init_all=prev_q, z_init=prev_z
                )
                if err_mm <= cfg.reset.max_loop_err_mm and z_s > topo.chassis_bottom_offset + 0.008:
                    out.append((u_v, z_s, q_s, err_mm))
                    prev_q, prev_z = q_s, z_s
        return out

    # 阶段 1：在 [-sweep_max, +sweep_max] 范围内粗扫，定位覆盖 [h_lo, h_hi] 的紧凑参数区间
    coarse = _run_sweep(np.linspace(-cfg.reset.sweep_max_rad, cfg.reset.sweep_max_rad, 15), steps_per=40)
    coarse.sort(key=lambda s: s[0])
    in_strict = [i for i, s in enumerate(coarse) if h_lo <= s[1] <= h_hi]
    if in_strict:
        i_lo = max(0, min(in_strict) - 1)
        i_hi = min(len(coarse) - 1, max(in_strict) + 1)
        u_min, u_max = coarse[i_lo][0], coarse[i_hi][0]
        samples = _run_sweep(
            np.linspace(u_min, u_max, n_pts),
            steps_per=45,
            seed_pose=(coarse[i_lo][1], coarse[i_lo][2]),
        )
    else:
        in_coarse = [s for s in coarse if (h_lo - 0.03) <= s[1] <= (h_hi + 0.03)]
        if len(in_coarse) >= 2:
            u_min, u_max = in_coarse[0][0], in_coarse[-1][0]
            samples = _run_sweep(
                np.linspace(u_min, u_max, n_pts),
                steps_per=45,
                seed_pose=(in_coarse[0][1], in_coarse[0][2]),
            )
        else:
            samples = coarse

    samples.sort(key=lambda item: item[1])
    in_band = [s for s in samples if (h_lo - 0.015) <= s[1] <= (h_hi + 0.015)]
    chosen = in_band if len(in_band) >= 3 else samples
    if not chosen:
        raise RuntimeError(
            f"[{cfg.id}] Reset calibration found 0 valid poses "
            f"(height_range={cfg.commands.height_range}, max_loop_err_mm={cfg.reset.max_loop_err_mm}). "
            "Check default_pose, height_sweep_dir, or equality solref."
        )

    heights = np.array([s[1] for s in chosen], dtype=np.float32)
    q_table = np.stack([s[2] for s in chosen], axis=0).astype(np.float32)
    max_err = max(s[3] for s in chosen)

    h_mid = 0.5 * (h_lo + h_hi)
    if cfg.reset.zero_default_pose:
        z_stand, q_stand, e_s = _settle_single_pose(m_pd, cfg, topo, base_leg, steps=max(40, cfg.reset.settle_steps // 2))
        q_default_leg = base_leg.astype(np.float32)
        max_err = max(max_err, e_s)
    else:
        best_i = int(np.argmin(np.abs(heights - h_mid)))
        z_stand = float(heights[best_i])
        q_stand = q_table[best_i].copy()
        q_default_leg = np.array([q_stand[i] for i in topo.act_leg_idx], dtype=np.float32)

    if use_cache:
        os.makedirs(cache_dir, exist_ok=True)
        with open(cpath, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "heights": heights.tolist(),
                    "q_table": q_table.tolist(),
                    "z_stand": z_stand,
                    "q_stand": q_stand.tolist(),
                    "q_default_leg": q_default_leg.tolist(),
                    "max_loop_err_mm": max_err,
                },
                fh,
            )

    return ResetPoseTable(
        heights=heights,
        q_table=q_table,
        z_stand=z_stand,
        q_stand=q_stand,
        q_default_leg=q_default_leg,
        max_loop_err_mm=max_err,
    )
