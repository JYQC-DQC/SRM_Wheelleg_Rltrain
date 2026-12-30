"""高吞吐 GPU mujoco_warp 后端，支持整步 CUDA Graph 捕获与无分支掩码复位。"""

from __future__ import annotations

import inspect

import mujoco
import torch

from .command import CommandLib
from .config import RobotConfig
from .mdp import UniversalMDP
from .robot import ResetPoseTable, RobotTopology
from .rotations import mv3, quat_to_mat
from .sim_base import BaseWheelEnv, prepare_mj_model, resolve_monitor_geom_ids


def _expand_wp_fields(wm, nworld: int, fields: tuple[str, ...]) -> set[str]:
    """沿第 0 维将选定的 MuJoCo-Warp 模型字段从 1 扩展至 nworld，以支持按环境独立的 DR。"""
    import warp as wp

    expanded: set[str] = set()
    if nworld <= 1:
        return expanded
    for name in fields:
        arr = getattr(wm, name, None)
        if arr is None or len(arr.shape) < 2 or arr.shape[0] != 1:
            continue
        t = wp.to_torch(arr)
        tiled = t.repeat(nworld, *([1] * (t.dim() - 1))).contiguous()
        setattr(wm, name, wp.from_torch(tiled, dtype=arr.dtype))
        expanded.add(name)
    return expanded


def _silence_mjw_overflow_warnings(wm) -> None:
    """关闭 mujoco_warp >= 4.2 的溢出刷屏警告（旧版无 warn_overflow 字段时自动跳过）。"""
    opt = getattr(wm, "opt", None)
    if opt is not None and hasattr(opt, "warn_overflow"):
        opt.warn_overflow = 0


def _make_mjw_data(mjw, mj_model, nworld: int, ncon_per_world: int, njmax: int):
    """兼容不同版本的 mujoco_warp.make_data 封装（同时适配 nconmax 与 naconmax 参数）。"""
    sig = inspect.signature(mjw.make_data)
    kwargs: dict[str, int] = {}
    if "nworld" in sig.parameters:
        kwargs["nworld"] = int(nworld)
    if "nconmax" in sig.parameters:
        kwargs["nconmax"] = int(ncon_per_world)
    elif "naconmax" in sig.parameters:
        kwargs["naconmax"] = int(max(ncon_per_world, ncon_per_world * nworld))
    if "njmax" in sig.parameters:
        kwargs["njmax"] = int(njmax)
    return mjw.make_data(mj_model, **kwargs)


class WarpWheelEnv(BaseWheelEnv):
    """GPU mujoco_warp 环境，支持外部整步 CUDA Graph 捕获与零同步掩码复位。"""

    def __init__(
        self,
        num_envs: int,
        robot_cfg: RobotConfig,
        xml_path: str,
        topo: RobotTopology,
        reset_table: ResetPoseTable,
        cmd: CommandLib,
        mdp: UniversalMDP,
        device: str | torch.device = "cuda:0",
        gamma: float = 0.99,
        max_episode_steps: int = 500,
        eval_mode: bool = False,
        randomize: bool | None = None,
        seed: int = 0,
        use_cuda_graph: bool = True,
        terrain=None,
        step_spawn_prob: float = 0.5,
        eval_spawns=None,
        air_reset_prob: float = 0.0,
        air_reset_height: tuple[float, float] = (0.12, 0.40),
        air_reset_tilt_rad: float = 0.0,
        fall_reset_prob: float = 0.0,
        recovery_mode: bool = False,
    ):
        import mujoco_warp as mjw
        import warp as wp

        self.mjw = mjw
        self.wp = wp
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
        self.mj_model = prepare_mj_model(xml_path, robot_cfg, topo)
        self.monitor_geom_ids = resolve_monitor_geom_ids(self.mj_model, robot_cfg, topo)
        self.q_adr = torch.tensor(topo.qpos_adr, dtype=torch.long, device=self.device)
        self.v_adr = torch.tensor(topo.qvel_adr, dtype=torch.long, device=self.device)
        self.act_q_adr = self.q_adr[list(topo.act_joint_idx)]
        self.act_v_adr = self.v_adr[list(topo.act_joint_idx)]
        self.sp_q_adr = self.q_adr[list(topo.spring_idx)] if self.has_spring else None
        self.policy_act_ids_t = torch.tensor(topo.policy_act_ids, dtype=torch.long, device=self.device)
        self.spring_act_ids_t = torch.tensor(topo.spring_act_ids, dtype=torch.long, device=self.device) if self.has_spring else None
        self.pos_mask = mdp.pos_mask

        wp.init()
        self.wp_device = wp.get_device(str(self.device))
        self.stream = torch.cuda.Stream(device=self.device)
        self.wp_stream = wp.stream_from_torch(self.stream)
        self._external_capture = False

        self._expanded_fields: set[str] = set()
        self.stream.wait_stream(torch.cuda.current_stream(self.device))
        with torch.cuda.stream(self.stream), wp.ScopedDevice(self.wp_device), wp.ScopedStream(self.wp_stream):
            self.wm = mjw.put_model(self.mj_model)
            _silence_mjw_overflow_warnings(self.wm)
            if self.randomize and self.N > 1:
                self._expanded_fields = _expand_wp_fields(
                    self.wm,
                    self.N,
                    ("geom_friction", "body_mass", "body_inertia", "body_ipos", "actuator_gainprm", "actuator_biasprm"),
                )
            self.wd = _make_mjw_data(
                mjw,
                self.mj_model,
                nworld=self.N,
                ncon_per_world=robot_cfg.sim.ncon_per_world,
                njmax=robot_cfg.sim.njmax,
            )
        torch.cuda.current_stream(self.device).wait_stream(self.stream)

        self.qpos = wp.to_torch(self.wd.qpos)
        self.qvel = wp.to_torch(self.wd.qvel)
        self.ctrl = wp.to_torch(self.wd.ctrl)
        self.qacc_ws = wp.to_torch(self.wd.qacc_warmstart) if hasattr(self.wd, "qacc_warmstart") else None

        # 无分支 O(1) GPU 查找表，用于 non_wheel / chassis_only 触地检测
        self._step_contact_hits = torch.zeros(self.N, dtype=torch.int32, device=self.device)
        self._monitor_lut = torch.zeros(self.mj_model.ngeom + 1, dtype=torch.bool, device=self.device)
        for gid in self.monitor_geom_ids:
            if 0 <= gid < self.mj_model.ngeom:
                self._monitor_lut[gid] = True
        self._world_geom_lut = torch.tensor(
            [int(self.mj_model.geom_bodyid[g]) == 0 for g in range(self.mj_model.ngeom)] + [False],
            dtype=torch.bool,
            device=self.device,
        )
        self._has_gpu_contact = (
            bool(self.monitor_geom_ids)
            and hasattr(self.wd, "contact")
            and hasattr(self.wd, "nacon")
            and hasattr(self.wd.contact, "geom")
            and hasattr(self.wd.contact, "worldid")
            and hasattr(self.wd.contact, "dist")
        )
        if self._has_gpu_contact:
            self._con_geom = wp.to_torch(self.wd.contact.geom)
            self._con_wid = wp.to_torch(self.wd.contact.worldid)
            self._con_dist = wp.to_torch(self.wd.contact.dist)
            self._nacon = wp.to_torch(self.wd.nacon)
            self._con_ar = torch.arange(self._con_wid.shape[0], dtype=torch.int32, device=self.device)

        self._apply_startup_dr()

        reset_fn = getattr(mjw, "reset_data", None)
        self._has_masked_reset = reset_fn is not None and "reset" in inspect.signature(reset_fn).parameters
        self._reset_mask = torch.zeros(self.N, dtype=torch.bool, device=self.device)
        self._reset_mask_wp = wp.from_torch(self._reset_mask, dtype=wp.bool) if self._has_masked_reset else None

        self.use_cuda_graph = bool(use_cuda_graph)
        self._step_graph = None
        self._capture_substep_graphs()
        self.reset()

    def set_external_capture(self, active: bool) -> None:
        """设为 True 时，Warp 调用直接在调用方当前 torch/warp 流上执行，以支持整步 CUDA Graph 捕获。"""
        self._external_capture = bool(active)

    def _capture_substep_graphs(self) -> None:
        wp, mjw = self.wp, self.mjw
        self.stream.wait_stream(torch.cuda.current_stream(self.device))
        with torch.cuda.stream(self.stream), wp.ScopedDevice(self.wp_device), wp.ScopedStream(self.wp_stream):
            mjw.forward(self.wm, self.wd)
            mjw.step(self.wm, self.wd)
            if self.use_cuda_graph:
                with wp.ScopedCapture() as cap_step:
                    mjw.step(self.wm, self.wd)
                self._step_graph = cap_step.graph
        self.stream.synchronize()
        torch.cuda.current_stream(self.device).wait_stream(self.stream)

    def _apply_startup_dr(self) -> None:
        if not self.randomize:
            return
        dr = self.dr
        N, dev = self.N, self.device
        fr = dr.friction[0] + (dr.friction[1] - dr.friction[0]) * torch.rand(N, 1, device=dev, generator=self.gen)
        ms = dr.mass_scale[0] + (dr.mass_scale[1] - dr.mass_scale[0]) * torch.rand(N, 1, device=dev, generator=self.gen)
        ps = dr.pd_scale[0] + (dr.pd_scale[1] - dr.pd_scale[0]) * torch.rand(N, 1, device=dev, generator=self.gen)
        com = dr.com_offset[0] + (dr.com_offset[1] - dr.com_offset[0]) * torch.rand(N, 3, device=dev, generator=self.gen)
        if self.max_delay > 0:
            self.delay_substeps.copy_(
                torch.randint(dr.delay_substeps[0], dr.delay_substeps[1] + 1, (N,), device=dev, generator=self.gen)
            )
        self.xi[:, 0:1] = fr
        self.xi[:, 1:2] = ms
        self.xi[:, 2:3] = ps
        self.xi[:, 3] = self.delay_substeps.float()
        self.xi[:, 4:7] = com
        if self.has_spring:
            self.xi[:, 7] = (torch.rand(N, device=dev, generator=self.gen) * 2.0 - 1.0) * self.robot_cfg.spring.bias_range

        if N <= 1 or not self._expanded_fields:
            return
        wp = self.wp
        rbid = self.topo.root_body_id
        self.stream.wait_stream(torch.cuda.current_stream(self.device))
        with torch.cuda.stream(self.stream):
            if "geom_friction" in self._expanded_fields:
                wp.to_torch(self.wm.geom_friction)[:, :, 0] *= fr
            if "body_mass" in self._expanded_fields:
                wp.to_torch(self.wm.body_mass)[:, 1:] *= ms
            if "body_inertia" in self._expanded_fields:
                wp.to_torch(self.wm.body_inertia)[:, 1:] *= ms.unsqueeze(-1)
            if "body_ipos" in self._expanded_fields:
                wp.to_torch(self.wm.body_ipos)[:, rbid, :] += com
            if "actuator_gainprm" in self._expanded_fields:
                gp = wp.to_torch(self.wm.actuator_gainprm)
                gp[:, self.policy_act_ids_t, 0] *= ps
            if "actuator_biasprm" in self._expanded_fields:
                bp = wp.to_torch(self.wm.actuator_biasprm)
                bp[:, self.policy_act_ids_t, 1:3] *= ps.unsqueeze(-1)
        self.stream.synchronize()

    def state(self) -> tuple[torch.Tensor, ...]:
        p = self.qpos[:, 0:3].clone()
        R = quat_to_mat(self.qpos[:, 3:7])
        v = self.qvel[:, 0:3].clone()
        w = mv3(R, self.qvel[:, 3:6])
        q = self.qpos[:, self.q_adr] * self.pos_mask
        qd = self.qvel[:, self.v_adr].clone()
        return (p, R, v, w, q, qd)

    def _apply_masked_reset_to_sim(self, mask, root_pos, root_quat, root_vel_world, root_ang_body, q_joints, qd_joints):
        if self._has_masked_reset:
            self._reset_mask.copy_(mask)
            if self._external_capture:
                with self.wp.ScopedDevice(self.wp_device):
                    self.mjw.reset_data(self.wm, self.wd, reset=self._reset_mask_wp)
            else:
                self.stream.wait_stream(torch.cuda.current_stream(self.device))
                with torch.cuda.stream(self.stream), self.wp.ScopedDevice(self.wp_device), self.wp.ScopedStream(self.wp_stream):
                    self.mjw.reset_data(self.wm, self.wd, reset=self._reset_mask_wp)
                torch.cuda.current_stream(self.device).wait_stream(self.stream)
        elif self.qacc_ws is not None:
            self.qacc_ws.masked_fill_(mask.unsqueeze(-1), 0.0)

        m1 = mask.unsqueeze(-1)
        self.qpos[:, 0:3].copy_(torch.where(m1, root_pos, self.qpos[:, 0:3]))
        self.qpos[:, 3:7].copy_(torch.where(m1, root_quat, self.qpos[:, 3:7]))
        self.qvel[:, 0:3].copy_(torch.where(m1, root_vel_world, self.qvel[:, 0:3]))
        self.qvel[:, 3:6].copy_(torch.where(m1, root_ang_body, self.qvel[:, 3:6]))
        self.qpos[:, self.q_adr] = torch.where(m1, q_joints, self.qpos[:, self.q_adr])
        self.qvel[:, self.v_adr] = torch.where(m1, qd_joints, self.qvel[:, self.v_adr])
        self.ctrl.masked_fill_(m1, 0.0)

    def _read_act_and_spring_q_qd(self) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor | None]:
        q_sp = self.qpos[:, self.sp_q_adr] if self.sp_q_adr is not None else None
        return self.qpos[:, self.act_q_adr], self.qvel[:, self.act_v_adr], q_sp

    def _begin_step_contact_monitor(self) -> None:
        self._step_contact_hits.zero_()

    def _get_step_contact_hit(self) -> torch.Tensor:
        return self._step_contact_hits > 0

    def _step_physics_substep(self, policy_ctrl: torch.Tensor, spring_ctrl: torch.Tensor | None) -> None:
        self.ctrl[:, self.policy_act_ids_t] = policy_ctrl
        if spring_ctrl is not None and self.spring_act_ids_t is not None:
            self.ctrl[:, self.spring_act_ids_t] = spring_ctrl

        if self._external_capture:
            with self.wp.ScopedDevice(self.wp_device):
                self.mjw.step(self.wm, self.wd)
        else:
            self.stream.wait_stream(torch.cuda.current_stream(self.device))
            with torch.cuda.stream(self.stream), self.wp.ScopedDevice(self.wp_device), self.wp.ScopedStream(self.wp_stream):
                if self._step_graph is not None:
                    self.wp.capture_launch(self._step_graph, stream=self.wp_stream)
                else:
                    self.mjw.step(self.wm, self.wd)
            torch.cuda.current_stream(self.device).wait_stream(self.stream)

        if self._has_gpu_contact:
            n_g = self.mj_model.ngeom
            g1 = self._con_geom[:, 0].clamp(0, n_g).long()
            g2 = self._con_geom[:, 1].clamp(0, n_g).long()
            is_mon = self._monitor_lut[g1] | self._monitor_lut[g2]
            is_world = self._world_geom_lut[g1] | self._world_geom_lut[g2]
            valid = self._con_ar < self._nacon[0]
            hit = is_mon & is_world & (self._con_dist <= 0.002) & valid
            wid = self._con_wid.clamp(0, self.N - 1).long()
            self._step_contact_hits.index_add_(0, wid, hit.to(torch.int32))

    def _apply_masked_velocity_push(self, mask: torch.Tensor, dv_world: torch.Tensor, dw_body: torch.Tensor) -> None:
        m1 = mask.unsqueeze(-1).to(self.qvel.dtype)
        self.qvel[:, 0:3].add_(dv_world * m1)
        self.qvel[:, 3:6].add_(dw_body * m1)

    @torch.no_grad()
    def copy_sim_states(self, src_ids: torch.Tensor, dst_ids: torch.Tensor) -> None:
        """将 src_ids 的 GPU 物理状态（qpos、qvel、热启动缓存）复制到 dst_ids（供 PairedLocalSearch 使用）。"""
        self.qpos[dst_ids] = self.qpos[src_ids]
        self.qvel[dst_ids] = self.qvel[src_ids]
        self.qacc_warm[dst_ids] = self.qacc_warm[src_ids]
