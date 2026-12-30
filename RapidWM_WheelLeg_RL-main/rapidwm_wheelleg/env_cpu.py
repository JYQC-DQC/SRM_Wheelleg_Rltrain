"""高精度对齐的批量 CPU MuJoCo 后端，用于本地测试、确定性评测与交互式遥操作。"""

from __future__ import annotations

import copy

import mujoco
import numpy as np
import torch

from .command import CommandLib
from .config import RobotConfig
from .mdp import UniversalMDP
from .robot import ResetPoseTable, RobotTopology
from .rotations import mv3, quat_to_mat
from .sim_base import BaseWheelEnv, prepare_mj_model, resolve_monitor_geom_ids


class CpuWheelEnv(BaseWheelEnv):
    """批量 CPU MuJoCo 环境，与 WarpWheelEnv 共享一致的物理、执行器与观测逻辑。"""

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
        terrain=None,
        step_spawn_prob: float = 0.5,
        eval_spawns=None,
        air_reset_prob: float = 0.0,
        air_reset_height: tuple[float, float] = (0.12, 0.40),
        air_reset_tilt_rad: float = 0.0,
        fall_reset_prob: float = 0.0,
        recovery_mode: bool = False,
    ):
        super().__init__(
            num_envs=num_envs,
            robot_cfg=robot_cfg,
            xml_path=xml_path,
            topo=topo,
            reset_table=reset_table,
            cmd=cmd,
            mdp=mdp,
            device=device,
            gamma=gamma,
            max_episode_steps=max_episode_steps,
            eval_mode=eval_mode,
            randomize=randomize,
            seed=seed,
            terrain=terrain,
            step_spawn_prob=step_spawn_prob,
            eval_spawns=eval_spawns,
            air_reset_prob=air_reset_prob,
            air_reset_height=air_reset_height,
            air_reset_tilt_rad=air_reset_tilt_rad,
            fall_reset_prob=fall_reset_prob,
            recovery_mode=recovery_mode,
        )
        self.base_m = prepare_mj_model(xml_path, robot_cfg, topo)
        self.monitor_geom_ids = resolve_monitor_geom_ids(self.base_m, robot_cfg, topo)
        self.q_adr_np = np.array(topo.qpos_adr, dtype=np.int64)
        self.v_adr_np = np.array(topo.qvel_adr, dtype=np.int64)
        self.act_q_adr_np = self.q_adr_np[list(topo.act_joint_idx)]
        self.act_v_adr_np = self.v_adr_np[list(topo.act_joint_idx)]
        self.sp_q_adr_np = self.q_adr_np[list(topo.spring_idx)] if self.has_spring else None
        self.policy_act_ids_np = np.array(topo.policy_act_ids, dtype=np.int64)
        self.spring_act_ids_np = np.array(topo.spring_act_ids, dtype=np.int64) if self.has_spring else None
        self.pos_mask_np = mdp.pos_mask.detach().cpu().numpy().astype(np.float32)

        self._monitor_gids = set(self.monitor_geom_ids)
        self._step_contact_hit = np.zeros(self.N, dtype=bool)
        self.models: list[mujoco.MjModel] = []
        self.datas: list[mujoco.MjData] = []
        self._init_per_env_models()
        self.reset()

    def _init_per_env_models(self) -> None:
        rng = np.random.default_rng(self.seed)
        dr = self.dr
        rbid = self.topo.root_body_id
        for i in range(self.N):
            m = copy.copy(self.base_m)
            if self.randomize:
                fr = float(rng.uniform(*dr.friction))
                ms = float(rng.uniform(*dr.mass_scale))
                ps = float(rng.uniform(*dr.pd_scale))
                d_sub = int(rng.integers(dr.delay_substeps[0], dr.delay_substeps[1] + 1)) if self.max_delay > 0 else 0
                com_off = rng.uniform(dr.com_offset[0], dr.com_offset[1], size=3).astype(np.float64)

                m.geom_friction[:, 0] *= fr
                m.body_mass[1:] *= ms
                m.body_inertia[1:] *= ms
                m.body_ipos[rbid] += com_off
                for aid in self.topo.policy_act_ids:
                    m.actuator_gainprm[aid, 0] *= ps
                    m.actuator_biasprm[aid, 1:3] *= ps
                d = mujoco.MjData(m)
                mujoco.mj_setConst(m, d)

                vals = [fr, ms, ps, float(d_sub), float(com_off[0]), float(com_off[1]), float(com_off[2])]
                if self.has_spring:
                    vals.append(float(rng.uniform(-self.robot_cfg.spring.bias_range, self.robot_cfg.spring.bias_range)))
                self.xi[i] = torch.tensor(vals, dtype=torch.float32, device=self.device)
                self.delay_substeps[i] = d_sub
            else:
                d = mujoco.MjData(m)
            self.models.append(m)
            self.datas.append(d)

    def state(self) -> tuple[torch.Tensor, ...]:
        p = np.empty((self.N, 3), dtype=np.float32)
        quat = np.empty((self.N, 4), dtype=np.float32)
        v_w = np.empty((self.N, 3), dtype=np.float32)
        w_b = np.empty((self.N, 3), dtype=np.float32)
        q = np.empty((self.N, self.topo.nj), dtype=np.float32)
        qd = np.empty((self.N, self.topo.nj), dtype=np.float32)
        for i, d in enumerate(self.datas):
            p[i] = d.qpos[0:3]
            quat[i] = d.qpos[3:7]
            v_w[i] = d.qvel[0:3]
            w_b[i] = d.qvel[3:6]
            q[i] = d.qpos[self.q_adr_np] * self.pos_mask_np
            qd[i] = d.qvel[self.v_adr_np]
        p_t = torch.from_numpy(p).to(self.device)
        R_t = quat_to_mat(torch.from_numpy(quat).to(self.device))
        v_t = torch.from_numpy(v_w).to(self.device)
        w_t = mv3(R_t, torch.from_numpy(w_b).to(self.device))
        return (p_t, R_t, v_t, w_t, torch.from_numpy(q).to(self.device), torch.from_numpy(qd).to(self.device))

    def _apply_masked_reset_to_sim(self, mask, root_pos, root_quat, root_vel_world, root_ang_body, q_joints, qd_joints):
        m_np = mask.detach().cpu().numpy()
        rp = root_pos.detach().cpu().numpy()
        rq = root_quat.detach().cpu().numpy()
        rv = root_vel_world.detach().cpu().numpy()
        rw = root_ang_body.detach().cpu().numpy()
        qj = q_joints.detach().cpu().numpy()
        qdj = qd_joints.detach().cpu().numpy()
        for i in range(self.N):
            if not m_np[i]:
                continue
            m, d = self.models[i], self.datas[i]
            mujoco.mj_resetData(m, d)
            d.qpos[0:3] = rp[i]
            d.qpos[3:7] = rq[i]
            d.qvel[0:3] = rv[i]
            d.qvel[3:6] = rw[i]
            d.qpos[self.q_adr_np] = qj[i]
            d.qvel[self.v_adr_np] = qdj[i]
            mujoco.mj_forward(m, d)

    def _read_act_and_spring_q_qd(self) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor | None]:
        qa = np.empty((self.N, self.topo.na), dtype=np.float32)
        qda = np.empty((self.N, self.topo.na), dtype=np.float32)
        qsp = np.empty((self.N, self.topo.n_spring), dtype=np.float32) if self.has_spring else None
        for i, d in enumerate(self.datas):
            qa[i] = d.qpos[self.act_q_adr_np]
            qda[i] = d.qvel[self.act_v_adr_np]
            if qsp is not None and self.sp_q_adr_np is not None:
                qsp[i] = d.qpos[self.sp_q_adr_np]
        return (
            torch.from_numpy(qa).to(self.device),
            torch.from_numpy(qda).to(self.device),
            torch.from_numpy(qsp).to(self.device) if qsp is not None else None,
        )

    def _begin_step_contact_monitor(self) -> None:
        self._step_contact_hit.fill(False)

    def _get_step_contact_hit(self) -> torch.Tensor:
        return torch.from_numpy(self._step_contact_hit.copy()).to(self.device)

    def _step_physics_substep(self, policy_ctrl: torch.Tensor, spring_ctrl: torch.Tensor | None) -> None:
        pc_np = policy_ctrl.detach().cpu().numpy()
        sc_np = spring_ctrl.detach().cpu().numpy() if spring_ctrl is not None else None
        mon = self._monitor_gids
        for i, (m, d) in enumerate(zip(self.models, self.datas)):
            d.ctrl[self.policy_act_ids_np] = pc_np[i]
            if sc_np is not None and self.spring_act_ids_np is not None:
                d.ctrl[self.spring_act_ids_np] = sc_np[i]
            mujoco.mj_step(m, d)
            if mon and not self._step_contact_hit[i]:
                for k in range(d.ncon):
                    con = d.contact[k]
                    if con.dist <= 0.002 and (int(con.geom1) in mon or int(con.geom2) in mon):
                        # 仅统计与世界/地形几何体（bodyid == 0）之间的接触
                        b1, b2 = int(m.geom_bodyid[con.geom1]), int(m.geom_bodyid[con.geom2])
                        if b1 == 0 or b2 == 0:
                            self._step_contact_hit[i] = True
                            break

    def _apply_masked_velocity_push(self, mask: torch.Tensor, dv_world: torch.Tensor, dw_body: torch.Tensor) -> None:
        m_np = mask.detach().cpu().numpy()
        dv = dv_world.detach().cpu().numpy()
        dw = dw_body.detach().cpu().numpy()
        for i in range(self.N):
            if not m_np[i]:
                continue
            self.datas[i].qvel[0:3] += dv[i]
            self.datas[i].qvel[3:6] += dw[i]

    def copy_sim_states(self, src_ids: torch.Tensor, dst_ids: torch.Tensor) -> None:
        """将 src_ids 的物理 MuJoCo 状态（qpos、qvel、热启动缓存）复制到 dst_ids（供 PairedLocalSearch 使用）。"""
        s_np = src_ids.detach().cpu().numpy()
        d_np = dst_ids.detach().cpu().numpy()
        for s_i, d_i in zip(s_np, d_np):
            src_d, dst_d = self.datas[int(s_i)], self.datas[int(d_i)]
            dst_d.qpos[:] = src_d.qpos
            dst_d.qvel[:] = src_d.qvel
            dst_d.qacc_warmstart[:] = src_d.qacc_warmstart
            mujoco.mj_forward(self.models[int(d_i)], dst_d)
