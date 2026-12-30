"""高速通用世界模型 BPTT 训练器（CUDA Graph 采集/更新 + torch.compile + MuonAdam + ActionLayout）。"""

from __future__ import annotations

import argparse
import csv
import json
import os
import time
from collections import deque
import copy
from dataclasses import asdict

import mujoco
import torch
import torch.nn as nn

from .assets import compile_robot_xml
from .buffer import ReplayBuffer
from .command import CommandLib
from .config import RobotConfig, TaskConfig, load_robot_config, load_task_config
from .diff_fk import DiffFK
from .env_cpu import CpuWheelEnv
from .mdp import UniversalMDP, flatten_state, unflatten_state
from .networks import POLICY_ARCHS, Critic, Policy, TwinCritic, WorldModel, actor_objective, expand_policy_obs_state_dict, gae_targets
from .optim import ActionLayout, BoostCosineSchedule, GradSpikeGuard, MuonAdam, apply_grouped_grad_hook, clip_adjoint
from .robot import ResetPoseTable, RobotTopology, calibrate_reset_table
from .symmetry import WheelLegMirror
from .terrain import ArenaTerrain, build_arena_xml_for_robot


def _add_common_train_args(
    p: argparse.ArgumentParser,
    *,
    robot: str = "wheelbipe_v14_2",
    task: str = "all_in_one_blind",
    num_envs: int | None = None,
    iterations: int = 1200,
    horizon: int = 16,
    lr: float = 4e-4,
    log_dir: str = "logs/run",
    log_every: int = 50,
    ckpt_every: int = 200,
    seed: int = 1,
    resume_required: bool = False,
) -> argparse.ArgumentParser:
    p.add_argument("--robot", type=str, default=robot, help="Robot ID (wheelbipe_v14_2, cod_rm2026_balance, ...) or path to .toml")
    p.add_argument("--task", type=str, default=task, help="Task name (all_in_one_blind, all_in_one_blind_compact, flat, jump_step) or path to .toml")
    p.add_argument("--backend", type=str, default="auto", choices=["auto", "warp", "cpu"])
    p.add_argument("--device", type=str, default="auto")
    p.add_argument("--num_envs", type=int, default=num_envs, help="Overrides robot TOML train_defaults.num_envs")
    p.add_argument("--iterations", type=int, default=iterations)
    p.add_argument("--horizon", type=int, default=horizon)
    p.add_argument("--arch", type=str, default="standard", choices=list(POLICY_ARCHS.keys()))
    p.add_argument("--hist", type=int, default=8)
    p.add_argument("--goal_frames", type=int, default=5)
    p.add_argument("--lr", type=float, default=lr)
    p.add_argument("--gamma", type=float, default=0.99)
    p.add_argument("--lam", type=float, default=0.95)
    p.add_argument("--amp", type=str, default="bf16", choices=["none", "bf16"])
    p.add_argument("--no_cuda_graph", action="store_true", help="Disable CUDA Graph capture")
    p.add_argument("--no_dr", action="store_true")
    p.add_argument("--log_dir", type=str, default=log_dir)
    p.add_argument("--resume", type=str, default=None, required=resume_required)
    p.add_argument("--log_every", type=int, default=log_every)
    p.add_argument("--ckpt_every", type=int, default=ckpt_every)
    p.add_argument("--save_snapshots", action="store_true", help="Also write ckpt_iter_<it>.pt at each --ckpt_every")
    p.add_argument("--seed", type=int, default=seed)
    return p


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = _add_common_train_args(argparse.ArgumentParser(description="RapidWM_WheelLeg_RL universal high-speed world-model trainer"))
    p.add_argument("--wm_only_iters", type=int, default=250)
    p.add_argument("--warmup_steps", type=int, default=80)
    p.add_argument("--buffer_steps", type=int, default=None)
    p.add_argument("--collect_steps", type=int, default=2)
    p.add_argument("--wm_window", type=int, default=8)
    p.add_argument("--wm_batches", type=int, default=4)
    p.add_argument("--wm_batch", type=int, default=None)
    p.add_argument("--pi_batch", type=int, default=None)
    p.add_argument("--wm_hidden", type=str, default=None)
    p.add_argument("--pi_lr_mult", type=float, default=1.2)
    p.add_argument("--boost_factor", type=float, default=1.5)
    p.add_argument("--boost_hold", type=int, default=300)
    p.add_argument("--lr_floor", type=float, default=0.05)
    p.add_argument("--action_noise", type=float, default=0.12)
    p.add_argument("--pi_ema", type=float, default=0.995)
    p.add_argument("--critic_epochs", type=int, default=4)
    p.add_argument("--critic_minibatches", type=int, default=4)
    p.add_argument("--fail_penalty", type=float, default=1.5)
    p.add_argument("--cap_pos", type=float, default=1.0, help="ActionLayout position group RMS grad cap")
    p.add_argument("--cap_vel", type=float, default=1.0, help="ActionLayout velocity group RMS grad cap")
    p.add_argument("--wstream_frac", type=float, default=0.0, help="Fraction of BPTT starts drawn from WM dream stream")
    p.add_argument("--wstream_worlds", type=int, default=1024)
    p.add_argument("--no_muon", action="store_true", help="Force AdamW instead of MuonAdam")
    p.add_argument("--no_compile", action="store_true", help="Disable torch.compile")
    p.add_argument("--reset_schedule", action="store_true", help="Warm-start weights from --resume with fresh LR schedule & iter=0")
    p.add_argument("--symmetric", action="store_true", help="Exact sagittal-plane reflection equivariance")
    p.add_argument("--twin_critic", action="store_true", help="TwinCritic (min for actor, Polyak target mean for GAE)")
    p.add_argument("--critic_smoothness", type=float, default=0.0, help="TwinCritic input-gradient smoothness weight (e.g. 1e-3)")
    p.add_argument("--critic_tau", type=float, default=0.005, help="Polyak EMA rate for target TwinCritic")
    p.add_argument("--adjoint_clip", type=float, default=0.0, help="Per-sample median adjoint clip between H steps (e.g. 3.0)")
    p.add_argument("--spike_scale", type=float, default=0.0, help="Actor gradient-spike guard multiplier over median (e.g. 2.0)")
    p.add_argument("--spike_window", type=int, default=32, help="Sliding window length for GradSpikeGuard")
    p.add_argument("--archive_levels", type=int, default=0, help="Log-spaced ReplayArchive levels (e.g. 6)")
    p.add_argument("--archive_chunks", type=int, default=4, help="Chunks per ReplayArchive level")
    p.add_argument("--archive_chunk_steps", type=int, default=16, help="Steps per ReplayArchive chunk")
    p.add_argument("--archive_mix", type=float, default=0.15, help="Fraction of WM/actor batches drawn from ReplayArchive")
    p.add_argument("--wm_body_loss", type=float, default=0.0, help="DiffFK wheel-center position error weight in WM loss")
    p.add_argument("--clearance_barrier", type=float, default=0.0, help="Actor-only chassis clearance barrier weight (excluded from Critic)")
    p.add_argument("--clearance_margin", type=float, default=0.05, help="Clearance barrier margin [m]")
    p.add_argument("--action_noise_share", type=float, default=1.0, help="Fraction of envs with exploration noise")
    return p.parse_args(argv)


def _resolve_backend_and_device(backend: str, device: str) -> tuple[str, torch.device]:
    dev = torch.device("cuda:0" if torch.cuda.is_available() else "cpu") if device == "auto" else torch.device(device)
    if backend != "auto":
        return backend, dev
    if dev.type == "cuda":
        try:
            import mujoco_warp  # noqa: F401
            return "warp", dev
        except ImportError:
            return "cpu", dev
    return "cpu", dev


def _set_requires_grad(module: nn.Module, flag: bool) -> None:
    for param in module.parameters():
        param.requires_grad_(flag)


def _mask_nonfinite_grads(module: nn.Module, ok: torch.Tensor) -> None:
    for param in module.parameters():
        if param.grad is not None:
            param.grad.copy_(torch.where(ok, param.grad, 0.0))


@torch.no_grad()
def _ema_step(ema_model: nn.Module, src_model: nn.Module, decay: float, ok: torch.Tensor | None = None) -> None:
    for p_e, p_s in zip(ema_model.parameters(), src_model.parameters()):
        upd = p_e * decay + p_s.detach() * (1.0 - decay)
        p_e.copy_(torch.where(ok, upd, p_e) if ok is not None else upd)
    for b_e, b_s in zip(ema_model.buffers(), src_model.buffers()):
        b_e.copy_(torch.where(ok, b_s, b_e) if ok is not None else b_s)


def _save_ckpt(path: str, payload: dict) -> None:
    tmp = path + ".tmp"
    torch.save(payload, tmp)
    os.replace(tmp, path)


class _GraphedRunner:
    """面向静态形状零同步 GPU 可调用对象的可选 CUDA Graph 封装器。"""

    def __init__(self, fn, enabled: bool, pool=None, side_stream=None):
        self.fn = fn
        self.enabled = bool(enabled)
        self.pool = pool
        self.side_stream = side_stream
        self.calls = 0
        self.graph: torch.cuda.CUDAGraph | None = None
        self.out = None

    def __call__(self):
        self.calls += 1
        if not self.enabled:
            return self.fn()
        if self.calls <= 3:
            side = self.side_stream if self.side_stream is not None else torch.cuda.Stream()
            side.wait_stream(torch.cuda.current_stream())
            with torch.cuda.stream(side):
                out = self.fn()
            torch.cuda.current_stream().wait_stream(side)
            if self.calls == 3:
                torch.cuda.synchronize()
                torch.cuda.empty_cache()
            return out
        if self.graph is None:
            torch.cuda.synchronize()
            torch.cuda.empty_cache()
            self.graph = torch.cuda.CUDAGraph()
            with torch.cuda.graph(self.graph, pool=self.pool):
                self.out = self.fn()
            torch.cuda.synchronize()
        self.graph.replay()
        return self.out


class _CollectGraphed:
    """将完整采集步（策略推理 + 多子步 Warp 仿真 + 缓冲区写入 + 掩码重置）捕获进单个 CUDA Graph。"""

    def __init__(self, env, step_fn, enabled: bool, pool=None):
        self.env = env
        self.step_fn = step_fn
        self.enabled = bool(enabled and getattr(env, "_has_masked_reset", False))
        self.pool = pool
        self.calls = 0
        self.graph: torch.cuda.CUDAGraph | None = None
        self.wp_graph = None
        self.out = None

    def __call__(self):
        self.calls += 1
        if not self.enabled or self.calls <= 3:
            return self.step_fn()
        if self.graph is None:
            import warp as wp

            torch.cuda.synchronize()
            torch.cuda.empty_cache()
            self.graph = torch.cuda.CUDAGraph()
            self.env.set_external_capture(True)
            try:
                with torch.cuda.graph(self.graph, pool=self.pool, capture_error_mode="thread_local"):
                    ws = wp.stream_from_torch(torch.cuda.current_stream())
                    with wp.ScopedStream(ws, sync_enter=False, sync_exit=False):
                        wp.capture_begin(stream=ws, external=True)
                        try:
                            self.out = self.step_fn()
                        finally:
                            self.wp_graph = wp.capture_end(stream=ws)
            finally:
                self.env.set_external_capture(False)
            torch.cuda.synchronize()
            self.graph.replay()
            return self.out
        self.graph.replay()
        return self.out


def _build_env(
    backend: str,
    num_envs: int,
    robot_cfg: RobotConfig,
    xml_path: str,
    topo: RobotTopology,
    reset_table: ResetPoseTable,
    cmd: CommandLib,
    mdp: UniversalMDP,
    dev: torch.device,
    args: argparse.Namespace,
    terrain: ArenaTerrain | None,
    task_cfg: TaskConfig,
):
    common = dict(
        num_envs=num_envs,
        robot_cfg=robot_cfg,
        xml_path=xml_path,
        topo=topo,
        reset_table=reset_table,
        cmd=cmd,
        mdp=mdp,
        device=dev,
        gamma=args.gamma,
        randomize=not args.no_dr,
        seed=args.seed,
        terrain=terrain,
        step_spawn_prob=task_cfg.step_spawn_prob,
        air_reset_prob=task_cfg.air_reset_prob,
        air_reset_height=task_cfg.air_reset_height,
        air_reset_tilt_rad=task_cfg.air_reset_tilt_rad,
        fall_reset_prob=task_cfg.fall_reset_prob,
        recovery_mode=task_cfg.recovery_mode,
    )
    if backend == "warp":
        from .env_warp import WarpWheelEnv

        return WarpWheelEnv(**common, use_cuda_graph=not args.no_cuda_graph)
    return CpuWheelEnv(**common)


def _build_cmd_and_terrain(
    robot_cfg: RobotConfig,
    task_cfg: TaskConfig,
    topo: RobotTopology,
    reset_table: ResetPoseTable,
    dev: torch.device,
    seed: int,
) -> tuple[CommandLib, ArenaTerrain | None, str]:
    if task_cfg.use_terrain:
        jcfg = robot_cfg.resolved_jump(reset_table.z_stand, topo.chassis_bottom_offset)
        xml_path = build_arena_xml_for_robot(
            robot_cfg, jcfg["step_heights"], terrain_mode=task_cfg.terrain_mode, z_stand=reset_table.z_stand
        )
        terrain = ArenaTerrain.from_step_heights(
            jcfg["step_heights"],
            device=dev,
            terrain_mode=task_cfg.terrain_mode,
            z_stand=reset_table.z_stand,
            wheel_radius=robot_cfg.wheel_radius,
        )
        if task_cfg.terrain_mode == "all":
            cmd = CommandLib.random_all_in_one(
                device=dev,
                lin_vel_x=robot_cfg.commands.vx_range,
                ang_vel_z=robot_cfg.commands.wz_range,
                height=robot_cfg.commands.height_range,
                h_crouch=jcfg["h_crouch"],
                h_land=jcfg["h_land"],
                jump_peak_range=jcfg["peak_range"],
                air_steps=jcfg.get("air_steps", 16),
                control_dt=robot_cfg.sim.control_dt,
                seed=seed,
                drill_mode=task_cfg.obstacle_drill,
            )
        else:
            cmd = CommandLib.random_jump_step(
                device=dev,
                lin_vel_x=robot_cfg.commands.vx_range,
                ang_vel_z=robot_cfg.commands.wz_range,
                height=robot_cfg.commands.height_range,
                h_crouch=jcfg["h_crouch"],
                h_land=jcfg["h_land"],
                jump_peak_range=jcfg["peak_range"],
                seed=seed,
            )
        return cmd, terrain, xml_path
    xml_path = compile_robot_xml(robot_cfg)
    cmd = CommandLib.random_flat(
        device=dev,
        lin_vel_x=robot_cfg.commands.vx_range,
        ang_vel_z=robot_cfg.commands.wz_range,
        height=robot_cfg.commands.height_range,
        seed=seed,
    )
    return cmd, None, xml_path


def _maybe_compile(fn, enabled: bool, disable_cudagraphs: bool = False):
    if enabled and hasattr(torch, "compile"):
        if disable_cudagraphs:
            return torch.compile(fn, options={"triton.cudagraphs": False})
        return torch.compile(fn)
    return fn


def train(args: argparse.Namespace) -> dict[str, float]:
    backend, dev = _resolve_backend_and_device(args.backend, args.device)
    if dev.type == "cuda":
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    torch.manual_seed(args.seed)
    amp_dtype = torch.bfloat16 if (args.amp == "bf16" and dev.type == "cuda") else None

    robot_cfg = load_robot_config(args.robot)
    task_cfg = load_task_config(args.task)
    num_envs = int(args.num_envs or robot_cfg.train_defaults.num_envs)
    buffer_steps = int(args.buffer_steps or robot_cfg.train_defaults.buffer_steps)
    wm_batch = int(args.wm_batch or robot_cfg.train_defaults.wm_batch)
    pi_batch = int(args.pi_batch or robot_cfg.train_defaults.pi_batch)
    wm_hidden = tuple(int(x) for x in args.wm_hidden.split(",")) if args.wm_hidden else robot_cfg.train_defaults.wm_hidden

    flat_xml = compile_robot_xml(robot_cfg)
    base_mj = mujoco.MjModel.from_xml_path(flat_xml)
    topo = RobotTopology.from_mj_model(base_mj, robot_cfg)
    reset_table = calibrate_reset_table(base_mj, robot_cfg, topo)
    cmd, terrain, xml_path = _build_cmd_and_terrain(robot_cfg, task_cfg, topo, reset_table, dev, args.seed)
    diff_fk = DiffFK.from_mj_model(base_mj, topo, device=dev)
    mdp = UniversalMDP(
        robot_cfg, task_cfg, topo, diff_fk, cmd,
        q_default_leg=reset_table.q_default_leg, z_stand=reset_table.z_stand,
        device=dev, terrain=terrain,
    )
    env = _build_env(backend, num_envs, robot_cfg, xml_path, topo, reset_table, cmd, mdp, dev, args, terrain, task_cfg)
    normalize_xi = env.xi_layout.normalize

    os.makedirs(args.log_dir, exist_ok=True)
    with open(os.path.join(args.log_dir, "args.json"), "w", encoding="utf-8") as fh:
        json.dump({**vars(args), "robot_id": robot_cfg.id, "task_name": task_cfg.name, "num_envs": num_envs}, fh, indent=2)

    goal_dim = args.goal_frames * cmd.cmd_dim
    wm = WorldModel(
        topo.nj, topo.na, env.xi_layout.dim, hidden=wm_hidden, dt=robot_cfg.sim.control_dt,
        pos_mask=mdp.pos_mask, terrain_feat_dim=mdp.terrain_feat_dim,
    ).to(dev)
    arch = POLICY_ARCHS[args.arch]
    pi = Policy(mdp.obs_dim, goal_dim, topo.na, hist=args.hist, **arch).to(dev)
    pi_ema = Policy(mdp.obs_dim, goal_dim, topo.na, hist=args.hist, **arch).to(dev)
    if args.symmetric:
        mirror = WheelLegMirror.from_model(
            base_mj, topo, mdp, goal_frames=args.goal_frames, cmd_dim=cmd.cmd_dim,
            device=dev, mirror_pairs=robot_cfg.joints.mirror_pairs,
        )
        pi.set_symmetric(mirror)
        pi_ema.set_symmetric(mirror)
    pi_ema.load_state_dict(pi.state_dict())
    critic_in_dim = mdp.inv_dim + mdp.critic_extra_dim + goal_dim
    if args.twin_critic:
        critic = TwinCritic(critic_in_dim, smoothness=args.critic_smoothness).to(dev)
        target_critic = copy.deepcopy(critic).requires_grad_(False)
    else:
        critic = Critic(critic_in_dim).to(dev)
        target_critic = critic

    use_cg = bool(dev.type == "cuda" and not args.no_cuda_graph)
    use_wm_cg = bool(dev.type == "cuda" and not args.no_cuda_graph and args.archive_levels == 0)
    use_compile = bool(dev.type == "cuda" and not args.no_compile)
    use_muon = not args.no_muon

    pi_c = pi
    pi_ema_c = pi_ema
    wm_step_c = _maybe_compile(
        lambda p, R, v, w, q, qd, a, ap, xn: mdp.sanitize(wm.step((p, R, v, w, q, qd), a, ap, xn, amp_dtype=amp_dtype, terrain=terrain)),
        use_compile,
        disable_cudagraphs=True,
    )

    opt_wm = MuonAdam(wm, [wm.net], lr=args.lr, betas=(0.9, 0.999), fused=True, capturable=use_wm_cg, use_muon=use_muon)
    opt_pi = MuonAdam(pi, [pi.enc, pi.dec], lr=args.lr * args.pi_lr_mult, betas=(0.9, 0.95), fused=True, capturable=use_cg, use_muon=use_muon)
    v_lr_t = torch.tensor(float(args.lr), device=dev) if use_cg else float(args.lr)
    opt_v = torch.optim.Adam(critic.parameters(), lr=v_lr_t, fused=(dev.type == "cuda"), capturable=use_cg)

    sched_wm = BoostCosineSchedule(args.lr, args.iterations, boost_factor=args.boost_factor, boost_hold=args.boost_hold, lr_floor=args.lr_floor)
    sched_pi = BoostCosineSchedule(args.lr * args.pi_lr_mult, args.iterations, boost_factor=args.boost_factor, boost_hold=args.boost_hold, lr_floor=args.lr_floor)
    action_layout = ActionLayout(
        pos_idx=tuple(range(topo.n_leg)),
        vel_idx=tuple(range(topo.n_leg, topo.na)),
        cap_pos=args.cap_pos,
        cap_vel=args.cap_vel,
    )
    spike_guard = GradSpikeGuard(window=args.spike_window, scale=args.spike_scale, device=dev) if args.spike_scale > 0.0 else None
    noise_env_mask = (
        torch.arange(num_envs, device=dev) < int(round(num_envs * max(0.0, min(1.0, args.action_noise_share))))
    ).unsqueeze(-1)

    buf = ReplayBuffer(
        buffer_steps, num_envs, mdp.state_dim, topo.na, env.xi_layout.dim, device=dev,
        archive_levels=args.archive_levels,
        archive_chunks=args.archive_chunks,
        archive_chunk_steps=args.archive_chunk_steps,
        archive_mix=args.archive_mix,
    )
    err_floor = torch.cat((
        torch.full((3,), 3e-3, device=dev),
        torch.full((3,), 5e-3, device=dev),
        torch.full((3,), 2e-2, device=dev),
        torch.full((3,), 5e-2, device=dev),
        torch.full((topo.nj,), 3e-3, device=dev),
        torch.full((topo.nj,), 5e-2, device=dev),
    ))
    vmax = mdp.max_step_reward / (1.0 - args.gamma)

    start_iter = 0
    best_score = -1e9
    if args.resume:
        ck = torch.load(args.resume, map_location=dev, weights_only=False)
        wm.load_state_dict(ck["wm"])
        old_obs = int((ck.get("policy_meta") or {}).get("obs_dim", mdp.obs_dim))
        pi_sd = ck.get("pi_ema", ck["pi"]) if args.reset_schedule else ck["pi"]
        pi_ema_sd = ck.get("pi_ema", ck["pi"])
        if old_obs < mdp.obs_dim:
            pi_sd = expand_policy_obs_state_dict(pi_sd, old_obs, mdp.obs_dim, hist=args.hist, z_dim=pi.z_dim)
            pi_ema_sd = expand_policy_obs_state_dict(pi_ema_sd, old_obs, mdp.obs_dim, hist=args.hist, z_dim=pi.z_dim)
        pi.load_state_dict(pi_sd)
        pi_ema.load_state_dict(pi_ema_sd)
        critic.load_state_dict(ck["critic"])
        if not args.reset_schedule:
            if "opt_wm" in ck:
                if ck["opt_wm"].get("using_muon") == opt_wm.using_muon:
                    opt_wm.load_state_dict(ck["opt_wm"])
                if ck["opt_pi"].get("using_muon") == opt_pi.using_muon:
                    opt_pi.load_state_dict(ck["opt_pi"])
                v_lrs = [g["lr"] for g in opt_v.param_groups]
                opt_v.load_state_dict(ck["opt_v"])
                if use_cg:
                    for g, lr_t in zip(opt_v.param_groups, v_lrs):
                        lr_t.fill_(float(g["lr"]))
                        g["lr"] = lr_t
            start_iter = int(ck.get("iteration", 0))
            best_score = float(ck.get("best_score", -1e9))

    # 编译纯张量核函数（启用外层 CUDA Graph 捕获时禁用嵌套 Triton cudagraphs）
    def _wm_rollout_fn(s_w, a_w, ap0, xi_w):
        S_hat = unflatten_state(s_w[:, 0], topo.nj)
        ap = ap0
        preds = []
        for j in range(args.wm_window):
            S_hat = wm.step(S_hat, a_w[:, j], ap, normalize_xi(xi_w[:, j]), amp_dtype=amp_dtype, terrain=terrain)
            ap = a_w[:, j]
            preds.append(S_hat)
        return tuple(torch.stack([P[k] for P in preds], dim=1) for k in range(6))

    def _wm_err_fn(S_pred, s1_w, mask_w):
        denom = torch.maximum(wm.inc_norm.std(), err_floor)
        S_true = unflatten_state(s1_w, topo.nj)
        err = (wm.state_error(S_pred, S_true) / denom).pow(2).mean(dim=-1)
        if args.wm_body_loss > 0.0:
            bp, _ = diff_fk(S_pred[0].flatten(0, 1), S_pred[1].flatten(0, 1), S_pred[4].flatten(0, 1))
            with torch.no_grad():
                bt, _ = diff_fk(S_true[0].flatten(0, 1), S_true[1].flatten(0, 1), S_true[4].flatten(0, 1))
            body_err = ((bp - bt) / 0.02).pow(2).mean(dim=(-1, -2)).view_as(err)
            err = err + args.wm_body_loss * body_err
        loss = (err * mask_w).sum() / mask_w.sum().clamp(min=1.0)
        m_last = mask_w[:, -1]
        e_last = (err[:, -1].detach() * m_last).sum() / m_last.sum().clamp(min=1.0)
        return loss, e_last

    wm_rollout_c = _maybe_compile(_wm_rollout_fn, use_compile, disable_cudagraphs=use_wm_cg)
    wm_err_c = _maybe_compile(_wm_err_fn, use_compile, disable_cudagraphs=use_wm_cg)
    gae_c = _maybe_compile(lambda V, r, d: gae_targets(V, r, d, args.gamma, args.lam), use_compile, disable_cudagraphs=use_cg)
    critic_loss_c = _maybe_compile(lambda X, Y: critic.loss(X, Y, amp_dtype=amp_dtype), use_compile, disable_cudagraphs=use_cg)

    # 采集与可选 CUDA Graph 的静态缓冲区（0 维张量 trust_scale 可在捕获图内实时更新）
    obs_ring = env.observe().unsqueeze(1).repeat(1, args.hist, 1)
    trust_scale_t = torch.ones((), dtype=torch.float32, device=dev)

    # 可选世界模型推演流（wstream）：低成本提供长时域想象起始状态
    ws_enabled = float(args.wstream_frac) > 0.0
    ws_state: dict[str, torch.Tensor] = {}
    ws_on = torch.zeros((), dtype=torch.bool, device=dev)
    if ws_enabled:
        V_ws = int(args.wstream_worlds)
        ws_state["s"] = torch.zeros(V_ws, mdp.state_dim, device=dev)
        ws_state["a_prev"] = torch.zeros(V_ws, topo.na, device=dev)
        ws_state["f"] = torch.zeros(V_ws, dtype=torch.long, device=dev)
        ws_state["xi"] = env.xi_layout.nominal(V_ws, dev)
        ws_state["h_s"] = torch.zeros(V_ws, args.hist, mdp.state_dim, device=dev)
        ws_state["h_ap"] = torch.zeros(V_ws, args.hist, topo.na, device=dev)
        ws_state["o_hist"] = torch.zeros(V_ws, args.hist, mdp.obs_dim, device=dev)

    @torch.no_grad()
    def _wstream_advance():
        if not ws_enabled:
            return
        V_ws = int(args.wstream_worlds)
        if not bool(ws_on.item()):
            s_seed, h_seed = buf.sample_starts(V_ws, args.hist)
            ws_state["s"].copy_(s_seed["s"])
            ws_state["a_prev"].copy_(s_seed["a_prev"])
            ws_state["f"].copy_(s_seed["f"])
            ws_state["xi"].copy_(s_seed["xi"])
            ws_state["h_s"].copy_(h_seed["s"])
            ws_state["h_ap"].copy_(h_seed["a_prev"])
            ws_state["o_hist"].copy_(mdp.obs(unflatten_state(h_seed["s"], topo.nj), h_seed["a_prev"]))
            ws_on.fill_(True)
            return
        S_w = unflatten_state(ws_state["s"], topo.nj)
        f_w = ws_state["f"]
        g_w = cmd.goal(f_w, args.goal_frames)
        a_w = torch.clamp(pi_ema_c(ws_state["o_hist"], g_w, amp_dtype=amp_dtype), -robot_cfg.commands.action_clip, robot_cfg.commands.action_clip)
        S1_w = mdp.sanitize(wm.step(S_w, a_w, ws_state["a_prev"], normalize_xi(ws_state["xi"]), amp_dtype=amp_dtype, terrain=terrain))
        clip_end_w = cmd.clip_end[cmd.clip_id[f_w]]
        f1_w = torch.minimum(f_w + 1, clip_end_w)
        done_w = mdp.termination(S1_w) | (f1_w >= clip_end_w)
        s_re, h_re = buf.sample_starts(V_ws, args.hist)
        s1_flat = flatten_state(S1_w)
        d1 = done_w.unsqueeze(-1)
        ws_state["s"].copy_(torch.where(d1, s_re["s"], s1_flat))
        ws_state["a_prev"].copy_(torch.where(d1, s_re["a_prev"], a_w))
        ws_state["f"].copy_(torch.where(done_w, s_re["f"], f1_w))
        ws_state["xi"].copy_(torch.where(d1, s_re["xi"], ws_state["xi"]))
        d2 = done_w.view(V_ws, 1, 1)
        ws_state["h_s"].copy_(torch.where(d2, h_re["s"], torch.cat((ws_state["h_s"][:, 1:], s1_flat.unsqueeze(1)), dim=1)))
        ws_state["h_ap"].copy_(torch.where(d2, h_re["a_prev"], torch.cat((ws_state["h_ap"][:, 1:], a_w.unsqueeze(1)), dim=1)))
        o_new = mdp.obs(S1_w, a_w)
        o_re = mdp.obs(unflatten_state(h_re["s"], topo.nj), h_re["a_prev"])
        ws_state["o_hist"].copy_(torch.where(d2, o_re, torch.cat((ws_state["o_hist"][:, 1:], o_new.unsqueeze(1)), dim=1)))

    @torch.no_grad()
    def _collect_one_core():
        g = cmd.goal(env.f, args.goal_frames)
        pi.obs_norm.update(obs_ring[:, -1])
        pi.goal_norm.update(g)
        raw_noise = args.action_noise * torch.randn(num_envs, topo.na, device=dev)
        a_use = pi_c(obs_ring, g, amp_dtype=amp_dtype) + torch.where(noise_env_mask, raw_noise, 0.0)
        a_use = torch.clamp(a_use, -robot_cfg.commands.action_clip, robot_cfg.commands.action_clip)

        out = env.step_core(a_use)
        s_ok = torch.isfinite(out["s"]).all(dim=-1)
        s1_ok = torch.isfinite(out["s1"]).all(dim=-1) & s_ok
        out["s"] = torch.nan_to_num(out["s"], nan=0.0, posinf=0.0, neginf=0.0)
        out["s1"] = torch.where(s1_ok.unsqueeze(-1), torch.nan_to_num(out["s1"], nan=0.0, posinf=0.0, neginf=0.0), out["s"])
        out["r"] = torch.nan_to_num(out["r"], nan=0.0, posinf=0.0, neginf=0.0)
        out["term"] = out["term"] | (~s1_ok)
        out["done"] = out["done"] | (~s1_ok)
        buf.add_device(out)
        S0 = unflatten_state(out["s"], topo.nj)
        S1 = unflatten_state(out["s1"], topo.nj)
        wm.in_norm.update(wm.inputs(S0, out["a"], out["a_prev"], normalize_xi(out["xi"]), terrain=terrain))
        wm.out_norm.update(wm.targets(S0, S1))
        wm.inc_norm.update(WorldModel.increments(S0, S1))
        out = env.step_tail_masked(out)

        o_next = env.observe()
        done_b = out["done"].view(num_envs, 1, 1)
        obs_ring.copy_(torch.where(done_b, o_next.unsqueeze(1).expand_as(obs_ring), torch.cat((obs_ring[:, 1:], o_next.unsqueeze(1)), dim=1)))
        return out["r"].mean(), out["term"].float().mean()

    cg_pool = torch.cuda.graph_pool_handle() if (use_cg or use_wm_cg) else None
    collect_runner = _CollectGraphed(env, _collect_one_core, enabled=(use_cg and backend == "warp"), pool=None)

    def _wm_update_step():
        w = buf.sample_windows(wm_batch, args.wm_window)
        S_pred = wm_rollout_c(w["s"], w["a"], w["a_prev"][:, 0], w["xi"])
        loss_wm, e_last = wm_err_c(S_pred, w["s1"], w["mask"])
        opt_wm.zero_grad(set_to_none=True)
        loss_wm.backward()
        gn_wm = nn.utils.clip_grad_norm_(wm.parameters(), 1.0)
        ok_wm = torch.isfinite(gn_wm) & torch.isfinite(loss_wm)
        _mask_nonfinite_grads(wm, ok_wm)
        opt_wm.step(ok=ok_wm)
        return loss_wm.detach(), e_last

    def _policy_update_step():
        B_sz = pi_batch
        s0, h0 = buf.sample_starts(pi_batch, args.hist)
        if ws_enabled:
            k_ws = min(pi_batch, max(1, int(pi_batch * args.wstream_frac)))
            j_ws = torch.randint(0, int(args.wstream_worlds), (k_ws,), device=dev)
            gate1 = ws_on.view(1, 1)
            gate2 = ws_on.view(1, 1, 1)
            s0["s"][-k_ws:] = torch.where(gate1, ws_state["s"][j_ws], s0["s"][-k_ws:])
            s0["a_prev"][-k_ws:] = torch.where(gate1, ws_state["a_prev"][j_ws], s0["a_prev"][-k_ws:])
            s0["f"][-k_ws:] = torch.where(ws_on, ws_state["f"][j_ws], s0["f"][-k_ws:])
            s0["xi"][-k_ws:] = torch.where(gate1, ws_state["xi"][j_ws], s0["xi"][-k_ws:])
            h0["s"][-k_ws:] = torch.where(gate2, ws_state["h_s"][j_ws], h0["s"][-k_ws:])
            h0["a_prev"][-k_ws:] = torch.where(gate2, ws_state["h_ap"][j_ws], h0["a_prev"][-k_ws:])

        S_cur = unflatten_state(s0["s"], topo.nj)
        xi_n = normalize_xi(s0["xi"])
        f_cur, ap_cur = s0["f"], s0["a_prev"]
        ap2_init = h0["a_prev"][:, -2] if h0["a_prev"].shape[1] >= 2 else ap_cur
        s0_f = s0["f"]

        with torch.no_grad():
            o_hist = mdp.obs(unflatten_state(h0["s"], topo.nj), h0["a_prev"])
            if not args.no_dr:
                o_hist = mdp.add_noise(o_hist)

        _set_requires_grad(wm, False)
        _set_requires_grad(critic, False)
        g0 = cmd.goal(f_cur, args.goal_frames)
        clip_end = cmd.clip_end[cmd.clip_id[f_cur]]
        S0_det, g_cur = S_cur, g0
        Ss, As, As_raw, Aps, Fs, Gs = [], [], [], [], [], []

        for t_step in range(args.horizon):
            if t_step > 0 and args.adjoint_clip > 0.0:
                clipped = clip_adjoint(args.adjoint_clip, *S_cur, o_hist, ap_cur)
                S_cur, o_hist, ap_cur = tuple(clipped[:6]), clipped[6], clipped[7]
            a_raw = pi_c(o_hist, g_cur, amp_dtype=amp_dtype)
            a_cl = torch.clamp(a_raw, -robot_cfg.commands.action_clip, robot_cfg.commands.action_clip)
            a_hook = apply_grouped_grad_hook(a_cl, action_layout, trust_scale=trust_scale_t)
            S_next = wm_step_c(*S_cur, a_hook, ap_cur, xi_n)
            f_next = torch.minimum(f_cur + 1, clip_end)
            o_next = mdp.obs(S_next, a_hook)
            if not args.no_dr:
                o_next = mdp.add_noise(o_next)
            o_hist = torch.cat((o_hist[:, 1:], o_next.unsqueeze(1)), dim=1)
            g_next = cmd.goal(f_next, args.goal_frames)
            Aps.append(ap_cur); Ss.append(S_next); As.append(a_hook); As_raw.append(a_raw); Fs.append(f_next); Gs.append(g_next)
            S_cur, ap_cur, f_cur, g_cur = S_next, a_hook, f_next, g_next

        H_len = args.horizon
        S_flat = tuple(torch.stack([St[k] for St in Ss], dim=0).flatten(0, 1) for k in range(6))
        f_flat = torch.stack(Fs, dim=0).flatten(0, 1)
        a_flat = torch.stack(As, dim=0).flatten(0, 1)
        ar_flat = torch.stack(As_raw, dim=0).flatten(0, 1)
        ap_flat = torch.stack(Aps, dim=0).flatten(0, 1)
        ap2_flat = torch.stack([ap2_init, *Aps[:-1]], dim=0).flatten(0, 1)

        r_step = mdp.reward(S_flat, f_flat, a_flat, ap_flat, include_term=False, a_prev2=ap2_flat).view(H_len, B_sz)
        d_soft = mdp.soft_termination(S_flat).view(H_len, B_sz)
        a_pen = 0.1 * (ar_flat - a_flat).pow(2).sum(dim=-1).view(H_len, B_sz) * robot_cfg.sim.control_dt
        barrier = (
            mdp.actor_clearance_barrier(S_flat, margin=args.clearance_margin, weight=args.clearance_barrier).view(H_len, B_sz)
            if args.clearance_barrier > 0.0
            else 0.0
        )
        r_opt = r_step - args.fail_penalty * d_soft - a_pen - barrier

        v_boot = critic.actor_value(torch.cat((mdp.critic_features(S_cur, f_cur, xi_n), g_cur), dim=-1), amp_dtype=amp_dtype).clamp(max=vmax)
        J_val, c_t, c_end = actor_objective(r_opt, d_soft, v_boot, args.gamma, boot_coef=1.0)
        loss_pi = -J_val.mean()

        opt_pi.zero_grad(set_to_none=True)
        loss_pi.backward()
        gn = nn.utils.clip_grad_norm_(pi.parameters(), 1.0)
        nn.utils.clip_grad_value_(pi.parameters(), 0.25)
        ok = torch.isfinite(gn)
        if spike_guard is not None:
            spike_guard.apply(pi.parameters(), gn, ok)
        _mask_nonfinite_grads(pi, ok)
        opt_pi.step(ok=ok)
        _ema_step(pi_ema, pi, args.pi_ema, ok=ok)

        _set_requires_grad(wm, True)
        _set_requires_grad(critic, True)

        with torch.no_grad():
            S_all = tuple(
                torch.cat((S0_det[k].unsqueeze(0), torch.stack([St[k].detach() for St in Ss], dim=0)), dim=0).flatten(0, 1)
                for k in range(6)
            )
            f_all = torch.cat((s0_f.unsqueeze(0), torch.stack(Fs, dim=0)), dim=0).flatten()
            xi_all = xi_n.unsqueeze(0).expand(H_len + 1, -1, -1).flatten(0, 1)
            g_all = torch.cat((g0.unsqueeze(0), torch.stack(Gs, dim=0)), dim=0).flatten(0, 1)
            X_all = torch.cat((mdp.critic_features(S_all, f_all, xi_all), g_all), dim=-1).view(H_len + 1, B_sz, -1)
            critic.norm.update(X_all)
            if args.twin_critic:
                target_critic.norm.load_state_dict(critic.norm.state_dict())
            V_all = target_critic(X_all.flatten(0, 1), amp_dtype=amp_dtype).view(H_len + 1, B_sz).clamp(max=vmax)
            targets = gae_c(V_all, r_step.detach(), d_soft.detach()).clamp(max=vmax)

        Xf, Yf = X_all[:-1].reshape(-1, X_all.shape[-1]), targets.reshape(-1)
        n_mb = max(1, min(args.critic_minibatches, Xf.shape[0]))
        mb = Xf.shape[0] // n_mb
        v_loss_t = torch.zeros((), device=dev)
        for _ in range(args.critic_epochs):
            perm = torch.randperm(Xf.shape[0], device=dev)
            for i_mb in range(n_mb):
                idx = perm[i_mb * mb : (i_mb + 1) * mb]
                loss_v = critic_loss_c(Xf[idx], Yf[idx])
                opt_v.zero_grad(set_to_none=True)
                loss_v.backward()
                gn_v = nn.utils.clip_grad_norm_(critic.parameters(), 1.0)
                ok_v = torch.isfinite(gn_v) & torch.isfinite(loss_v)
                _mask_nonfinite_grads(critic, ok_v)
                opt_v.step()
                if args.twin_critic:
                    with torch.no_grad():
                        torch._foreach_lerp_(list(target_critic.parameters()), list(critic.parameters()), args.critic_tau)
                v_loss_t = loss_v.detach()

        imag_ret = ((c_t * r_step).detach().sum(0) / (H_len * mdp.max_step_reward)).mean()
        return loss_pi.detach(), v_loss_t, imag_ret, c_end.detach().mean()

    warmup_stream = torch.cuda.Stream(device=dev) if (use_cg or use_wm_cg) else None
    wm_runner = _GraphedRunner(_wm_update_step, enabled=use_wm_cg, pool=cg_pool, side_stream=warmup_stream)
    pi_runner = _GraphedRunner(_policy_update_step, enabled=use_cg, pool=cg_pool, side_stream=warmup_stream)

    print(
        f"[rapidwm_wheelleg] robot={robot_cfg.id} task={task_cfg.name} backend={backend} dev={dev} "
        f"envs={num_envs} arch={args.arch} muon={opt_wm.using_muon} cg={use_cg} compile={use_compile} "
        f"obs_dim={mdp.obs_dim} nj={topo.nj} na={topo.na}"
    )

    # 预热回放缓冲区
    for _ in range(max(args.warmup_steps, args.hist + args.wm_window + 4)):
        _collect_one_core()
        buf.advance_host()

    csv_path = os.path.join(args.log_dir, "train_log.csv")
    write_hdr = not os.path.exists(csv_path)
    csv_fh = open(csv_path, "a", newline="", encoding="utf-8")
    csv_wr = csv.writer(csv_fh)
    if write_hdr:
        csv_wr.writerow(["iter", "wall_s", "sim_rew", "term_rate", "wm_loss", "wm_e8", "pi_loss", "v_loss", "imag_ret", "surv"])

    def _ckpt_payload(it: int) -> dict:
        return {
            "iteration": it,
            "best_score": best_score,
            "robot_cfg": robot_cfg.to_dict(),
            "task_cfg": asdict(task_cfg),
            "policy_meta": {
                "arch": args.arch,
                "obs_dim": mdp.obs_dim,
                "goal_dim": goal_dim,
                "act_dim": topo.na,
                "hist": args.hist,
                "goal_frames": args.goal_frames,
                "cmd_dim": cmd.cmd_dim,
                "action_clip": robot_cfg.commands.action_clip,
                "z_stand": reset_table.z_stand,
                "q_default_leg": reset_table.q_default_leg.tolist(),
                "joint_names": list(topo.joint_names),
            },
            "args": vars(args),
            "wm": wm.state_dict(),
            "pi": pi.state_dict(),
            "pi_ema": pi_ema.state_dict(),
            "critic": critic.state_dict(),
            "opt_wm": opt_wm.state_dict(),
            "opt_pi": opt_pi.state_dict(),
            "opt_v": opt_v.state_dict(),
        }

    t0 = time.perf_counter()
    r_win, term_win = deque(maxlen=args.log_every), deque(maxlen=args.log_every)
    last_metrics: dict[str, float] = {}

    try:
        for it in range(start_iter + 1, args.iterations + 1):
            opt_wm.set_lr(sched_wm.lr_at(it))
            opt_pi.set_lr(sched_pi.lr_at(it))
            v_lr_now = sched_wm.lr_at(it)
            for g in opt_v.param_groups:
                if isinstance(g["lr"], torch.Tensor):
                    g["lr"].fill_(v_lr_now)
                else:
                    g["lr"] = v_lr_now
            trust_scale_t.fill_(sched_pi.trust_scale(it))

            for _ in range(args.collect_steps):
                r_m, t_m = collect_runner()
                buf.advance_host()
                r_win.append(r_m.clone())
                term_win.append(t_m.clone())

            wm_l = torch.zeros((), device=dev)
            wm_e = torch.zeros((), device=dev)
            for _ in range(args.wm_batches):
                wm_l, wm_e = wm_runner()

            if it > args.wm_only_iters:
                if ws_enabled:
                    _wstream_advance()
                pi_l, v_l, imag_r, surv = pi_runner()
            else:
                pi_l = v_l = imag_r = torch.zeros((), device=dev)
                surv = torch.ones((), device=dev)

            if it % args.log_every == 0 or it == args.iterations or it == start_iter + 1:
                wall_s = time.perf_counter() - t0
                sim_r = float(torch.stack(list(r_win)).mean().item()) if r_win else 0.0
                term_r = float(torch.stack(list(term_win)).mean().item()) if term_win else 0.0
                wl_f, we_f = float(wm_l.item()), float(wm_e.item())
                pl_f, vl_f = float(pi_l.item()), float(v_l.item())
                ir_f, sv_f = float(imag_r.item()), float(surv.item())
                csv_wr.writerow([it, f"{wall_s:.2f}", f"{sim_r:.5f}", f"{term_r:.5f}", f"{wl_f:.5f}", f"{we_f:.5f}", f"{pl_f:.5f}", f"{vl_f:.5f}", f"{ir_f:.4f}", f"{sv_f:.4f}"])
                csv_fh.flush()
                print(
                    f"iter={it:6d}/{args.iterations} t={wall_s:6.1f}s sim_rew={sim_r:+.4f} term={term_r:.3f} "
                    f"wm_e8={we_f:.4f} imag_ret={ir_f:+.3f} surv={sv_f:.3f}",
                    flush=True,
                )
                last_metrics = {
                    "iteration": float(it),
                    "sim_rew": sim_r,
                    "term_rate": term_r,
                    "wm_e8": we_f,
                    "imag_ret": ir_f,
                    "surv": sv_f,
                }
                if it > args.wm_only_iters and sim_r > best_score:
                    best_score = sim_r
                    _save_ckpt(os.path.join(args.log_dir, "best.pt"), _ckpt_payload(it))

            if it % args.ckpt_every == 0 or it == args.iterations:
                payload = _ckpt_payload(it)
                _save_ckpt(os.path.join(args.log_dir, "last.pt"), payload)
                if getattr(args, "save_snapshots", False):
                    _save_ckpt(os.path.join(args.log_dir, f"ckpt_iter_{it}.pt"), payload)
                if not os.path.exists(os.path.join(args.log_dir, "best.pt")):
                    _save_ckpt(os.path.join(args.log_dir, "best.pt"), payload)
    finally:
        csv_fh.close()
    return last_metrics


def main(argv: list[str] | None = None) -> None:
    train(parse_args(argv))


if __name__ == "__main__":
    main()
