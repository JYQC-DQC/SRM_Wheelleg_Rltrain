"""声明式 TOML 机器人与任务配置数据模型、加载器及物理可达性校验器。"""

from __future__ import annotations

import os
import tomllib
from dataclasses import asdict, dataclass, field
from typing import Any

PKG_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_DIR = os.path.join(PKG_ROOT, "configs")


def _pair_f(val: Any, default: tuple[float, float]) -> tuple[float, float]:
    if val is None:
        return default
    return (float(val[0]), float(val[1]))


def _pair_i(val: Any, default: tuple[int, int]) -> tuple[int, int]:
    if val is None:
        return default
    return (int(val[0]), int(val[1]))


@dataclass(frozen=True)
class SimConfig:
    control_dt: float = 0.02
    physics_dt: float = 0.002
    solver_iters: int = 20
    ls_iters: int = 20
    ccd_iterations: int | None = None
    cone: str = "pyramidal"
    ncon_per_world: int = 24
    njmax: int = 96
    lock_joints: tuple[str, ...] = ()
    equality_solref: tuple[float, float] | None = None
    contact_solref: tuple[float, float] | None = None
    primitive_colliders: bool = False

    @property
    def decimation(self) -> int:
        steps = int(round(self.control_dt / self.physics_dt))
        if steps < 1 or abs(steps * self.physics_dt - self.control_dt) > 1e-6:
            raise ValueError(
                f"control_dt={self.control_dt} must be an integer multiple of physics_dt={self.physics_dt}"
            )
        return steps


@dataclass(frozen=True)
class ActuatorGroupConfig:
    kp: float = 20.0
    kd: float = 0.8
    kv: float = 0.35
    tau_max: float = 7.0
    vel_max: float = 25.0
    action_scale: float = 0.55
    pmsm_clip: bool = True
    motor_knee: float = 0.70
    per_joint: dict[str, dict[str, float]] = field(default_factory=dict)

    def for_joint(self, jname: str) -> dict[str, float]:
        ov = self.per_joint.get(jname, {})
        return {
            "kp": float(ov.get("kp", self.kp)),
            "kd": float(ov.get("kd", self.kd)),
            "kv": float(ov.get("kv", self.kv)),
            "tau_max": float(ov.get("tau_max", self.tau_max)),
            "vel_max": float(ov.get("vel_max", self.vel_max)),
            "action_scale": float(ov.get("action_scale", self.action_scale)),
        }


@dataclass(frozen=True)
class SpringConfig:
    kind: str = "none"  # 弹簧类型："none" | "linear"
    offset: float = 0.06076
    force_down: float = 400.0
    force_up: float = 600.0
    length: float = 0.07
    bias_range: float = 50.0


@dataclass(frozen=True)
class JointsConfig:
    leg_act: tuple[str, ...] = ()
    wheel_act: tuple[str, ...] = ()
    spring: tuple[str, ...] = ()
    ignore: tuple[str, ...] = ()
    wheel_pairs: tuple[tuple[int, int], ...] = ()
    mirror_pairs: tuple[tuple[str, str, float], ...] = ()


@dataclass(frozen=True)
class ResetConfig:
    mode: str = "settle"  # 复位模式："settle" | "keyframe" | "default_pose"
    z_init: float = 0.25
    settle_steps: int = 100
    height_table_points: int = 17
    max_loop_err_mm: float = 1.5
    default_pose: dict[str, float] = field(default_factory=dict)
    height_sweep_dir: tuple[float, ...] = ()
    sweep_max_rad: float = 0.60
    zero_default_pose: bool = False


@dataclass(frozen=True)
class CommandConfig:
    vx_range: tuple[float, float] = (-1.0, 1.0)
    wz_range: tuple[float, float] = (-5.5, 5.5)
    height_range: tuple[float, float] = (0.142, 0.208)
    action_clip: float = 1.5
    wheel_sincos: bool = False


@dataclass(frozen=True)
class TerminationConfig:
    contact_mode: str = "non_wheel"  # 触地终止检测模式："non_wheel" | "chassis_only"
    chassis_clear_m: float = 0.005
    tilt_cos: float = 0.707
    term_height: float | None = None
    term_speed: float = 8.0


@dataclass(frozen=True)
class JumpConfig:
    h_crouch: float | None = None
    h_land: float | None = None
    peak_range: tuple[float, float] | None = None
    step_heights: tuple[float, ...] | None = None
    tilt_cos: float = 0.64
    term_height: float | None = None
    air_steps: int = 16


@dataclass(frozen=True)
class DRConfig:
    friction: tuple[float, float] = (0.55, 1.35)
    mass_scale: tuple[float, float] = (0.88, 1.12)
    pd_scale: tuple[float, float] = (0.85, 1.15)
    delay_substeps: tuple[int, int] = (0, 6)
    com_offset: tuple[float, float] = (-0.015, 0.015)
    push_interval_s: float = 2.5
    push_vel_xy: float = 0.45
    push_ang_xy: float = 0.55
    push_gate_min_up_z: float = 0.85


@dataclass(frozen=True)
class EqualitySpec:
    kind: str = "connect"  # 等式约束类型："connect" | "weld" | "joint"
    body1: str = ""
    body2: str = ""
    anchor: tuple[float, float, float] = (0.0, 0.0, 0.0)
    solref: tuple[float, float] = (0.002, 1.0)
    joint1: str = ""
    joint2: str = ""
    polycoef: tuple[float, ...] = ()


@dataclass(frozen=True)
class JointPhysicsConfig:
    default_armature: float | None = None
    default_damping: float | None = None
    clear_frictionloss: bool = False
    clear_ref: bool = False
    limit_overrides: dict[str, tuple[float, float]] = field(default_factory=dict)


@dataclass(frozen=True)
class TrainDefaultsConfig:
    num_envs: int = 4096
    buffer_steps: int = 300
    wm_batch: int = 4096
    pi_batch: int = 4096
    wm_hidden: tuple[int, ...] = (1024, 1024, 1024)
    default_teacher: str = "none"


@dataclass(frozen=True)
class RobotConfig:
    id: str
    asset: str
    root_body: str
    wheel_bodies: tuple[str, ...]
    wheel_radius: float
    wheel_radius_effective: float
    root_yaw_deg: float = 0.0
    root_mass: float | None = None
    root_com: tuple[float, float, float] | None = None
    root_diaginertia: tuple[float, float, float] | None = None
    chassis_geoms: tuple[str, ...] = ()
    wheel_geoms: tuple[str, ...] = ()
    sim: SimConfig = field(default_factory=SimConfig)
    joints: JointsConfig = field(default_factory=JointsConfig)
    leg_act: ActuatorGroupConfig = field(default_factory=ActuatorGroupConfig)
    wheel_act: ActuatorGroupConfig = field(default_factory=ActuatorGroupConfig)
    spring: SpringConfig = field(default_factory=SpringConfig)
    reset: ResetConfig = field(default_factory=ResetConfig)
    commands: CommandConfig = field(default_factory=CommandConfig)
    termination: TerminationConfig = field(default_factory=TerminationConfig)
    jump: JumpConfig = field(default_factory=JumpConfig)
    dr: DRConfig = field(default_factory=DRConfig)
    equalities: tuple[EqualitySpec, ...] = ()
    joint_physics: JointPhysicsConfig = field(default_factory=JointPhysicsConfig)
    reward_overrides: dict[str, float] = field(default_factory=dict)
    train_defaults: TrainDefaultsConfig = field(default_factory=TrainDefaultsConfig)
    source_toml: str = ""

    @property
    def resolved_asset_path(self) -> str:
        if os.path.isabs(self.asset):
            return self.asset
        env_root = os.environ.get("RAPIDWM_ASSET_ROOT") or os.environ.get("WARP_WHEEL_ASSET_ROOT")
        candidates = []
        if env_root:
            candidates.append(os.path.join(env_root, self.asset))
        if self.source_toml:
            candidates.append(os.path.join(os.path.dirname(os.path.abspath(self.source_toml)), self.asset))
        candidates.append(os.path.join(PKG_ROOT, self.asset))
        candidates.append(os.path.join(os.path.dirname(PKG_ROOT), self.asset))
        for cand in candidates:
            norm = os.path.normpath(cand)
            if os.path.exists(norm):
                return norm
        return os.path.normpath(os.path.join(PKG_ROOT, self.asset))

    def validate(self) -> None:
        _ = self.sim.decimation
        if self.wheel_radius <= 0.0 or self.wheel_radius_effective <= 0.0:
            raise ValueError(f"[{self.id}] wheel_radius must be positive")
        if self.termination.contact_mode not in ("non_wheel", "chassis_only"):
            raise ValueError(f"[{self.id}] invalid contact_mode={self.termination.contact_mode!r}")
        if self.spring.kind not in ("none", "linear"):
            raise ValueError(f"[{self.id}] invalid spring.kind={self.spring.kind!r}")
        # 物理线速度可达性校验
        max_vx = max(abs(self.commands.vx_range[0]), abs(self.commands.vx_range[1]))
        max_wheel_w = min(self.wheel_act.vel_max, self.wheel_act.action_scale * self.commands.action_clip)
        no_load_vx = self.wheel_radius_effective * max_wheel_w
        if max_vx > no_load_vx + 1e-6:
            raise ValueError(
                f"[{self.id}] vx_range={self.commands.vx_range} exceeds physical no-load speed "
                f"{no_load_vx:.3f} m/s (r_eff={self.wheel_radius_effective}, max_w={max_wheel_w:.1f} rad/s)"
            )

    def resolved_jump(self, z_stand: float, chassis_bottom_offset: float = 0.04) -> dict[str, Any]:
        h_lo, h_hi = self.commands.height_range
        stroke = max(h_hi - h_lo, 0.04)
        j = self.jump
        h_crouch = j.h_crouch if j.h_crouch is not None else max(h_lo - 0.15 * stroke, chassis_bottom_offset + 0.04)
        h_land = j.h_land if j.h_land is not None else (h_lo + 0.10 * stroke)
        peak_range = j.peak_range if j.peak_range is not None else (h_hi + 0.8 * stroke, h_hi + 2.0 * stroke)
        step_heights = (
            j.step_heights
            if j.step_heights is not None
            else tuple(round(r * z_stand, 3) for r in (0.45, 0.70, 0.95, 1.20))
        )
        term_h = (
            j.term_height
            if j.term_height is not None
            else (self.termination.term_height if self.termination.term_height is not None else max(h_lo - 0.055, chassis_bottom_offset + 0.02))
        )
        return {
            "h_crouch": float(h_crouch),
            "h_land": float(h_land),
            "peak_range": (float(peak_range[0]), float(peak_range[1])),
            "step_heights": tuple(float(x) for x in step_heights),
            "tilt_cos": float(j.tilt_cos),
            "term_height": float(term_h),
            "air_steps": int(j.air_steps),
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RewardWeights:
    w_track_lin: float = 1.2
    sigma_lin: float = 0.25
    w_track_lin_sq: float = -1.0
    sigma_lin_sq: float = 0.5
    w_track_ang: float = 1.2
    sigma_ang: float = 0.35
    w_track_ang_sq: float = -0.6
    sigma_ang_sq: float = 0.4
    w_height: float = 1.0
    sigma_height: float = 0.0004
    sigma_jump_height: float = 0.004
    w_height_sq: float = -1.0
    sigma_height_sq: float = 15.0
    w_air_clear: float = 0.0
    air_clear_cap: float = 0.22
    w_jump_vz: float = 0.0
    w_roll_exp: float = 0.8
    sigma_roll: float = 0.02
    w_pitch_exp: float = 0.8
    sigma_pitch: float = 0.015
    w_roll_v: float = -2.0
    w_pitch_v: float = -2.0
    w_no_fork_x: float = -20.0
    w_no_fork_z: float = -20.0
    w_no_splay_y: float = -35.0
    w_leg_center_x: float = 0.0
    w_lin_vel_z: float = -0.6
    w_ang_vel_xy: float = -0.05
    w_action_rate: float = -0.02
    w_leg_action_rate: float = 0.0
    w_action_accel: float = 0.0
    w_leg_vel_norm: float = -0.08
    w_wheel_vel_norm: float = -0.02
    w_torque_norm: float = -0.10
    w_wheel_power_norm: float = -0.08
    w_upright: float = 0.0
    w_recover_z: float = 0.0
    w_invert_escape: float = 0.0
    w_chassis_guard: float = 0.0
    w_stall: float = 0.0
    w_drop_pitch: float = 0.0
    w_climb_clear: float = 0.0
    w_climb_vz: float = 0.0
    w_fly_clear: float = 0.0
    w_fly_vz: float = 0.0
    w_pit_fall: float = 0.0
    w_unreq_air: float = 0.0
    w_contact_hit: float = 0.0
    w_termination: float = -20.0


@dataclass(frozen=True)
class TaskConfig:
    name: str = "flat"
    cmd_dim: int = 4
    use_terrain: bool = False
    terrain_mode: str = "none"  # 地形模式："none" | "step" | "all"
    step_spawn_prob: float = 0.0
    air_reset_prob: float = 0.0
    air_reset_height: tuple[float, float] = (0.12, 0.40)
    air_reset_tilt_rad: float = 0.0
    recovery_mode: bool = False
    fall_reset_prob: float = 0.0
    obstacle_drill: bool = False
    reward: RewardWeights = field(default_factory=RewardWeights)

    def with_overrides(self, overrides: dict[str, float]) -> "TaskConfig":
        if not overrides:
            return self
        rw = asdict(self.reward)
        for k, v in overrides.items():
            if k in rw:
                rw[k] = float(v)
        return TaskConfig(
            name=self.name,
            cmd_dim=self.cmd_dim,
            use_terrain=self.use_terrain,
            terrain_mode=self.terrain_mode,
            step_spawn_prob=self.step_spawn_prob,
            air_reset_prob=self.air_reset_prob,
            air_reset_height=self.air_reset_height,
            air_reset_tilt_rad=self.air_reset_tilt_rad,
            recovery_mode=self.recovery_mode,
            fall_reset_prob=self.fall_reset_prob,
            obstacle_drill=self.obstacle_drill,
            reward=RewardWeights(**rw),
        )


def _resolve_config_path(arg: str, subdir: str, label: str) -> str:
    if os.path.exists(arg):
        return os.path.abspath(arg)
    cand = os.path.join(CONFIG_DIR, subdir, f"{arg}.toml")
    if os.path.exists(cand):
        return cand
    raise FileNotFoundError(f"{label} config not found: {arg} (checked {cand})")


def resolve_robot_config_path(robot_arg: str) -> str:
    return _resolve_config_path(robot_arg, "robots", "Robot")


def resolve_task_config_path(task_arg: str) -> str:
    return _resolve_config_path(task_arg, "tasks", "Task")


def _parse_equalities(raw_list: list[dict[str, Any]]) -> tuple[EqualitySpec, ...]:
    out = []
    for item in raw_list:
        anc = item.get("anchor", (0.0, 0.0, 0.0))
        sr = item.get("solref", (0.002, 1.0))
        out.append(
            EqualitySpec(
                kind=str(item.get("type", "connect")),
                body1=str(item.get("body1", "")),
                body2=str(item.get("body2", "")),
                anchor=(float(anc[0]), float(anc[1]), float(anc[2])),
                solref=(float(sr[0]), float(sr[1])),
                joint1=str(item.get("joint1", "")),
                joint2=str(item.get("joint2", "")),
                polycoef=tuple(float(x) for x in item.get("polycoef", ())),
            )
        )
    return tuple(out)


def robot_config_from_dict(data: dict[str, Any], source_toml: str = "") -> RobotConfig:
    r = data.get("robot", data)
    sim_d = data.get("sim", {})
    j_d = data.get("joints", {})
    act_d = data.get("actuators", {})
    leg_d = act_d.get("leg", data.get("leg_act", {}))
    whl_d = act_d.get("wheel", data.get("wheel_act", {}))
    sp_d = data.get("spring", {})
    rs_d = data.get("reset", {})
    cmd_d = data.get("commands", {})
    tm_d = data.get("termination", {})
    jp_d = data.get("jump", {})
    dr_d = data.get("dr", {})
    jphys_d = data.get("joint_physics", {})
    td_d = data.get("train_defaults", {})

    w_rad = float(r["wheel_radius"])
    w_eff = float(r.get("wheel_radius_effective", w_rad))
    eq_sr = sim_d.get("equality_solref")
    con_sr = sim_d.get("contact_solref")
    sim_cfg = SimConfig(
        control_dt=float(sim_d.get("control_dt", 0.02)),
        physics_dt=float(sim_d.get("physics_dt", 0.002)),
        solver_iters=int(sim_d.get("solver_iters", 20)),
        ls_iters=int(sim_d.get("ls_iters", 20)),
        ccd_iterations=int(sim_d["ccd_iterations"]) if sim_d.get("ccd_iterations") is not None else None,
        cone=str(sim_d.get("cone", "pyramidal")),
        ncon_per_world=int(sim_d.get("ncon_per_world", 24)),
        njmax=int(sim_d.get("njmax", 96)),
        lock_joints=tuple(str(x) for x in sim_d.get("lock_joints", ())),
        equality_solref=(float(eq_sr[0]), float(eq_sr[1])) if eq_sr is not None else None,
        contact_solref=(float(con_sr[0]), float(con_sr[1])) if con_sr is not None else None,
        primitive_colliders=bool(sim_d.get("primitive_colliders", False)),
    )
    joints_cfg = JointsConfig(
        leg_act=tuple(str(x) for x in j_d.get("leg_act", ())),
        wheel_act=tuple(str(x) for x in j_d.get("wheel_act", ())),
        spring=tuple(str(x) for x in j_d.get("spring", ())),
        ignore=tuple(str(x) for x in j_d.get("ignore", ())),
        wheel_pairs=tuple((int(a), int(b)) for a, b in j_d.get("wheel_pairs", ())),
        mirror_pairs=tuple((str(a), str(b), float(s)) for a, b, s in j_d.get("mirror_pairs", ())),
    )
    leg_pj = {
        str(jn): {str(k): float(v) for k, v in vals.items()}
        for jn, vals in (leg_d.get("per_joint") or {}).items()
    }
    whl_pj = {
        str(jn): {str(k): float(v) for k, v in vals.items()}
        for jn, vals in (whl_d.get("per_joint") or {}).items()
    }
    leg_cfg = ActuatorGroupConfig(
        kp=float(leg_d.get("kp", 20.0)),
        kd=float(leg_d.get("kd", 0.8)),
        kv=0.0,
        tau_max=float(leg_d.get("tau_max", 7.0)),
        vel_max=float(leg_d.get("vel_max", 25.0)),
        action_scale=float(leg_d.get("action_scale", 0.55)),
        pmsm_clip=bool(leg_d.get("pmsm_clip", True)),
        motor_knee=float(leg_d.get("motor_knee", 0.70)),
        per_joint=leg_pj,
    )
    whl_cfg = ActuatorGroupConfig(
        kp=0.0,
        kd=0.0,
        kv=float(whl_d.get("kv", 0.35)),
        tau_max=float(whl_d.get("tau_max", 7.0)),
        vel_max=float(whl_d.get("vel_max", 25.0)),
        action_scale=float(whl_d.get("action_scale", 22.0)),
        pmsm_clip=bool(whl_d.get("pmsm_clip", True)),
        motor_knee=float(whl_d.get("motor_knee", 0.70)),
        per_joint=whl_pj,
    )
    spring_cfg = SpringConfig(
        kind=str(sp_d.get("kind", "none")),
        offset=float(sp_d.get("offset", 0.06076)),
        force_down=float(sp_d.get("force_down", 400.0)),
        force_up=float(sp_d.get("force_up", 600.0)),
        length=float(sp_d.get("length", 0.07)),
        bias_range=float(sp_d.get("bias_range", 50.0)),
    )
    reset_cfg = ResetConfig(
        mode=str(rs_d.get("mode", "settle")),
        z_init=float(rs_d.get("z_init", 0.25)),
        settle_steps=int(rs_d.get("settle_steps", 100)),
        height_table_points=int(rs_d.get("height_table_points", 17)),
        max_loop_err_mm=float(rs_d.get("max_loop_err_mm", 1.5)),
        default_pose={str(k): float(v) for k, v in rs_d.get("default_pose", {}).items()},
        height_sweep_dir=tuple(float(x) for x in rs_d.get("height_sweep_dir", ())),
        sweep_max_rad=float(rs_d.get("sweep_max_rad", 0.60)),
        zero_default_pose=bool(rs_d.get("zero_default_pose", False)),
    )
    cmd_cfg = CommandConfig(
        vx_range=_pair_f(cmd_d.get("vx_range"), (-1.0, 1.0)),
        wz_range=_pair_f(cmd_d.get("wz_range"), (-5.5, 5.5)),
        height_range=_pair_f(cmd_d.get("height_range"), (0.142, 0.208)),
        action_clip=float(cmd_d.get("action_clip", 1.5)),
        wheel_sincos=bool(cmd_d.get("wheel_sincos", False)),
    )
    term_cfg = TerminationConfig(
        contact_mode=str(tm_d.get("contact_mode", "non_wheel")),
        chassis_clear_m=float(tm_d.get("chassis_clear_m", 0.005)),
        tilt_cos=float(tm_d.get("tilt_cos", 0.707)),
        term_height=float(tm_d["term_height"]) if tm_d.get("term_height") is not None else None,
        term_speed=float(tm_d.get("term_speed", 8.0)),
    )
    jump_cfg = JumpConfig(
        h_crouch=float(jp_d["h_crouch"]) if jp_d.get("h_crouch") is not None else None,
        h_land=float(jp_d["h_land"]) if jp_d.get("h_land") is not None else None,
        peak_range=_pair_f(jp_d.get("peak_range"), (0.27, 0.35)) if jp_d.get("peak_range") is not None else None,
        step_heights=tuple(float(x) for x in jp_d["step_heights"]) if jp_d.get("step_heights") is not None else None,
        tilt_cos=float(jp_d.get("tilt_cos", 0.64)),
        term_height=float(jp_d["term_height"]) if jp_d.get("term_height") is not None else None,
        air_steps=int(jp_d.get("air_steps", 16)),
    )
    dr_cfg = DRConfig(
        friction=_pair_f(dr_d.get("friction"), (0.55, 1.35)),
        mass_scale=_pair_f(dr_d.get("mass_scale"), (0.88, 1.12)),
        pd_scale=_pair_f(dr_d.get("pd_scale"), (0.85, 1.15)),
        delay_substeps=_pair_i(dr_d.get("delay_substeps"), (0, 6)),
        com_offset=_pair_f(dr_d.get("com_offset"), (-0.015, 0.015)),
        push_interval_s=float(dr_d.get("push_interval_s", 2.5)),
        push_vel_xy=float(dr_d.get("push_vel_xy", 0.45)),
        push_ang_xy=float(dr_d.get("push_ang_xy", 0.55)),
        push_gate_min_up_z=float(dr_d.get("push_gate_min_up_z", 0.85)),
    )
    jphys_cfg = JointPhysicsConfig(
        default_armature=float(jphys_d["default_armature"]) if jphys_d.get("default_armature") is not None else None,
        default_damping=float(jphys_d["default_damping"]) if jphys_d.get("default_damping") is not None else None,
        clear_frictionloss=bool(jphys_d.get("clear_frictionloss", False)),
        clear_ref=bool(jphys_d.get("clear_ref", False)),
        limit_overrides={
            str(jn): (float(lim[0]), float(lim[1]))
            for jn, lim in (jphys_d.get("limit_overrides") or {}).items()
        },
    )
    td_cfg = TrainDefaultsConfig(
        num_envs=int(td_d.get("num_envs", 4096)),
        buffer_steps=int(td_d.get("buffer_steps", 300)),
        wm_batch=int(td_d.get("wm_batch", 4096)),
        pi_batch=int(td_d.get("pi_batch", 4096)),
        wm_hidden=tuple(int(x) for x in td_d.get("wm_hidden", (1024, 1024, 1024))),
        default_teacher=str(td_d.get("default_teacher", "none")),
    )
    cfg = RobotConfig(
        id=str(r["id"]),
        asset=str(r["asset"]),
        root_body=str(r["root_body"]),
        chassis_geoms=tuple(str(x) for x in r.get("chassis_geoms", ())),
        wheel_bodies=tuple(str(x) for x in r["wheel_bodies"]),
        wheel_geoms=tuple(str(x) for x in r.get("wheel_geoms", ())),
        wheel_radius=w_rad,
        wheel_radius_effective=w_eff,
        root_yaw_deg=float(r.get("root_yaw_deg", 0.0)),
        root_mass=float(r["root_mass"]) if r.get("root_mass") is not None else None,
        root_com=tuple(float(x) for x in r["root_com"]) if r.get("root_com") is not None else None,
        root_diaginertia=tuple(float(x) for x in r["root_diaginertia"]) if r.get("root_diaginertia") is not None else None,
        sim=sim_cfg,
        joints=joints_cfg,
        leg_act=leg_cfg,
        wheel_act=whl_cfg,
        spring=spring_cfg,
        reset=reset_cfg,
        commands=cmd_cfg,
        termination=term_cfg,
        jump=jump_cfg,
        dr=dr_cfg,
        equalities=_parse_equalities(list(data.get("equality", data.get("equalities", ())))),
        joint_physics=jphys_cfg,
        reward_overrides={str(k): float(v) for k, v in data.get("reward", data.get("reward_overrides", {})).items()},
        train_defaults=td_cfg,
        source_toml=source_toml or str(data.get("source_toml", "")),
    )
    cfg.validate()
    return cfg


def load_robot_config(path_or_id: str) -> RobotConfig:
    path = resolve_robot_config_path(path_or_id)
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    return robot_config_from_dict(raw, source_toml=path)


def load_task_config(path_or_name: str) -> TaskConfig:
    path = resolve_task_config_path(path_or_name)
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    t = raw.get("task", {})
    rw = raw.get("reward", {})
    use_terrain = bool(t.get("use_terrain", False))
    terrain_mode = str(t.get("terrain_mode", "step" if use_terrain else "none"))
    if terrain_mode != "none":
        use_terrain = True
    return TaskConfig(
        name=str(t.get("name", "flat")),
        cmd_dim=int(t.get("cmd_dim", 4)),
        use_terrain=use_terrain,
        terrain_mode=terrain_mode,
        step_spawn_prob=float(t.get("step_spawn_prob", 0.0)),
        air_reset_prob=float(t.get("air_reset_prob", 0.0)),
        air_reset_height=_pair_f(t.get("air_reset_height"), (0.12, 0.40)),
        air_reset_tilt_rad=float(t.get("air_reset_tilt_rad", 0.0)),
        recovery_mode=bool(t.get("recovery_mode", False)),
        fall_reset_prob=float(t.get("fall_reset_prob", 0.0)),
        obstacle_drill=bool(t.get("obstacle_drill", False)),
        reward=RewardWeights(**{k: float(v) for k, v in rw.items()}),
    )
