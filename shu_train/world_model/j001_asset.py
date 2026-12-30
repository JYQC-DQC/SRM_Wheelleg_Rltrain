"""SHU 1127 chassis and 1129 fixed gimbal with the same closed-chain kinematics."""

from __future__ import annotations

from dataclasses import replace
from importlib import import_module
from pathlib import Path

import mujoco
import numpy as np
import torch
import yaml

from shu_train.wheelleg.direct_spawn import DIRECT_JOINT_NAMES, direct_coordinates

from . import gimbal
from . import reference as ref

robot = import_module(f"{ref.PACKAGE}.robot")
ROOT = Path(__file__).resolve().parents[1]
SHU = yaml.safe_load((ROOT / "config/robot.yaml").read_text(encoding="utf-8-sig"))
GIMBAL = yaml.safe_load((ROOT / "config/robot_1129_fixed_gimbal.yaml").read_text(encoding="utf-8-sig"))
MODELS = {"shu_j001": (SHU, "1127_chassis"), "shu_j001_1129": (GIMBAL, "1129_fixed_gimbal")}
SHARED = SHU["training"]
IDENTIFICATION = yaml.safe_load(Path(__file__).with_name("wheelleg_rl_parameters.yaml").read_text(encoding="utf-8-sig"))
TRAINING = IDENTIFICATION["training"]
HIP_SIGN = SHARED["identified_1127"]["hip_asset_to_firmware_sign"]
Q_DEFAULT_LEG = np.array(SHU["q_default_rad"], dtype=np.float32)[SHU["leg_indices"]]


def checkpoint_robot(data: dict) -> ref.config.RobotConfig:
    """Bind archived and current J001 policies to the same local geometry for head-to-head tests."""
    cfg = ref.config.robot_config_from_dict(data)
    if cfg.id == "shu_j001_1129":
        return replace(cfg, asset=gimbal.fitted_asset().relative_to(ROOT.parent).as_posix())
    return cfg


def load_robot(name: str) -> ref.config.RobotConfig:
    vehicle, folder = MODELS[name]
    if vehicle["joint_order"] != SHU["joint_order"] or vehicle["q_default_rad"] != SHU["q_default_rad"]:
        raise ValueError("The two J001 variants require matching joint order and zero configuration")
    if vehicle["training"] != dict(SHARED, shu_air_collision=vehicle["training"]["shu_air_collision"]):
        raise ValueError("J001 drive or leg geometry differs, recheck identified coefficients")
    if IDENTIFICATION["order"]["joint"] != SHU["joint_order"]:
        raise ValueError("Identification and SHU joint order differ")
    policy, timing = TRAINING["policy"], TRAINING["timing"]
    if timing["control_hz"] != SHU["control_hz"] or timing["policy_hz"] != SHU["policy_hz"]:
        raise ValueError("Inconsistent J001 control rates")
    asset = vehicle["asset"]
    legs = [asset["active_joint_names"][i] for i in SHU["leg_indices"]]
    wheels = [asset["active_joint_names"][i] for i in SHU["wheel_indices"]]
    radius = SHARED["wheel_radius_m"]
    pivot_z = SHARED["hip_pivot_positions_b_m"][0][2]
    heights = [length + radius - pivot_z for length in SHARED["shu_spawn"]["ordinary_length_m"]]
    wheel_limit = SHARED["wheel_speed_limit_rad_s"]
    # RapidWM uses spring.kind to allocate slider actuators and its xi channel. Actual
    # per-side forces come from IdentifiedDrive, never the stock scalar spring.
    return checkpoint_robot(
        {
            "robot": {
                "id": name,
                # RobotConfig.resolved_asset_path also searches the parent of the RapidWM checkout.
                "asset": f"shu_train/assets/mujoco_j001/{folder}/robot_J001.xml",
                "root_body": asset["base_body_name"],
                "wheel_bodies": asset["wheel_body_names"],
                "wheel_radius": radius,
            },
            "sim": {
                "physics_dt": timing["physics_dt_s"],
                "control_dt": 1 / timing["policy_hz"],
                "solver_iters": SHARED["solver_position_iterations"],
                "ncon_per_world": 64,
                "njmax": 384,
            },
            "joints": {
                "leg_act": legs,
                "wheel_act": wheels,
                "spring": asset["spring_joint_names"],
                "wheel_pairs": [[0, 1]],
            },
            "actuators": {
                "leg": {
                    "kp": policy["kp"][0],
                    "kd": policy["kd"][0],
                    "tau_max": policy["torque_limit_nm"][0],
                    "action_scale": policy["action_scales"][0],
                    "pmsm_clip": False,
                },
                "wheel": {
                    "kv": policy["kd"][2],
                    "tau_max": min(policy["torque_limit_nm"][2], TRAINING["wheel"]["current_limited_torque_nm"]),
                    "action_scale": policy["action_scales"][2],
                    "vel_max": wheel_limit,
                    "pmsm_clip": False,
                },
            },
            "spring": {
                "kind": "linear",
                "length": SHU["spring_stroke_m"],
                "offset": SHU["spring_stroke_m"],
                "force_down": 0.0,
                "force_up": 0.0,
                "bias_range": 0.0,
            },
            "reset": {"mode": "default_pose", "default_pose": asset["initial_joint_positions_rad"]},
            "commands": {
                "vx_range": [-3, 3],
                "wz_range": [-12, 12],
                "height_range": heights,
                "action_clip": wheel_limit / policy["action_scales"][2],
            },
            "termination": {"contact_mode": "chassis_only"},
            "jump": {
                "h_crouch": heights[0],
                "peak_range": ref.SETTINGS["jump"]["peak_range"],
            },
            "dr": {
                "mass_scale": [1, 1],
                "friction": [1, 1],
                "pd_scale": [1, 1],
                "delay_substeps": [0, 0],
                "com_offset": [0, 0],
            },
            "train_defaults": {"num_envs": 512, "wm_batch": 1536, "pi_batch": 512, "wm_hidden": [512, 512, 512]},
        }
    )


def make_reset_table(
    model: mujoco.MjModel, cfg: ref.config.RobotConfig, topo: robot.RobotTopology
) -> robot.ResetPoseTable:
    """Check the direct-drive IK table against all six MJCF loop closures without settling the PD."""
    vehicle, folder = MODELS[cfg.id]
    mass = vehicle["pending_measurements"]["chassis_mass_com_inertia"]["cad_mass_kg"]
    if not np.isclose(model.body_mass.sum(), mass, atol=1e-5) or folder not in cfg.asset:
        raise ValueError(f"Wrong asset or mass for {cfg.id}: {cfg.asset}, {model.body_mass.sum()} kg")
    if model.neq != 6 or set(topo.joint_names) != set(DIRECT_JOINT_NAMES):
        raise ValueError("J001 requires 38 joint axes and six closed-loop constraints")
    order = SHU["leg_indices"] + SHU["wheel_indices"]
    expected = [SHU["asset"]["active_joint_names"][i] for i in order]
    if [topo.joint_names[i] for i in topo.act_joint_idx] != expected:
        raise ValueError(f"Unexpected RapidWM action order, expected {expected}")
    heights = torch.linspace(*cfg.commands.height_range, cfg.reset.height_table_points, dtype=torch.float64)
    pivots = heights.new_tensor(SHARED["hip_pivot_positions_b_m"])
    length = heights[:, None] + pivots[:, 2] - cfg.wheel_radius
    q, _ = direct_coordinates(length, torch.zeros_like(length))
    table = q[:, [DIRECT_JOINT_NAMES.index(n) for n in topo.joint_names]].float().numpy()
    data = mujoco.MjData(model)
    max_err = 0.0
    for z, pose in zip(heights.tolist(), table, strict=True):
        data.qpos[2] = z
        data.qpos[list(topo.qpos_adr)] = pose
        mujoco.mj_kinematics(model, data)
        max_err = max(max_err, robot._max_equality_err_mm(model, data))
        if not np.allclose(data.xpos[list(topo.wheel_body_ids), 2], cfg.wheel_radius, atol=1e-4):
            raise ValueError(f"J001 reset wheel height mismatch at root z={z:.4f} m")
    if not np.isfinite(max_err) or max_err > cfg.reset.max_loop_err_mm:
        raise ValueError(f"J001 IK pin residual {max_err:.4f} mm exceeds tolerance")
    nominal = len(table) // 2
    print(
        f"[reset] {cfg.id} mass={mass:.6f} kg | direct IK {len(table)} poses "
        f"{heights[0]:.4f}/{heights[nominal]:.4f}/{heights[-1]:.4f} m | pin={max_err:.6g} mm"
    )
    return robot.ResetPoseTable(
        heights.float().numpy(), table, float(heights[nominal]), table[nominal], Q_DEFAULT_LEG.copy(), max_err
    )
