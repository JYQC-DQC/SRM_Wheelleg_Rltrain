"""Single-robot MuJoCo replay of the SHU v4 500 Hz control loop."""

from collections import deque
from pathlib import Path

import mujoco as mj
import numpy as np
import torch
import yaml

from shu_train.wheelleg.config import load_policy, load_robot
from shu_train.wheelleg.direct_asset import MODEL_1129
from shu_train.wheelleg.dynamics import IdentifiedDynamics
from shu_train.wheelleg.tensor_ops import action_targets, motor_torque


def _delay_range(fixed: int | None, training_range: list[int]) -> tuple[int, int]:
    bounds = training_range if fixed is None else [fixed, fixed]
    if len(bounds) != 2 or any(type(x) is not int for x in bounds) or not 0 <= bounds[0] <= bounds[1]:
        raise ValueError(f"invalid delay (500 Hz ticks): {bounds}")
    return tuple(bounds)


class MJPlant:
    def __init__(
        self,
        xml_path: str | Path,
        robot_path: str | Path,
        policy_path: str | Path,
        seed: int = 42,
        *,
        scut_map: bool = False,
        training_stairs=None,
    ):
        robot, policy = load_robot(robot_path), load_policy(policy_path)
        raw = yaml.safe_load(Path(robot_path).read_text(encoding="utf-8"))
        meta = yaml.safe_load(Path(policy_path).read_text(encoding="utf-8"))
        asset, shared, settings = raw["asset"], raw["training"], meta["training"]
        identified = shared["identified_1127"]
        self._rng = np.random.default_rng(seed)
        self._ticks = robot.decimation
        self.step_dt = 1 / robot.policy_hz
        self._legs, self._wheels = list(robot.leg_indices), list(robot.wheel_indices)
        self._dynamics = IdentifiedDynamics(shared, robot, 1, "cpu")
        static, moving, viscous = self._dynamics.configure_chassis(randomize=False)
        self._static, self._moving = static[0].numpy(), moving[0].numpy()

        spec = mj.MjSpec.from_file(str(Path(xml_path).resolve()))
        models = {"shu_1127_direct_j001": "wheel_leg_1127_simplified", MODEL_1129: "wheel_leg_1129_fixed_gimbal_direct"}
        model_id = asset["model_id"]
        if models.get(model_id) != spec.modelname or (spec.geom("gimbal_envelope") is not None) != (
            model_id == MODEL_1129
        ):
            raise ValueError(f"{xml_path}: XML model {spec.modelname!r} does not match {model_id}")
        spec.option.timestep = 1 / robot.control_hz
        ground = spec.geom("ground")
        if ground is None:
            ground = spec.worldbody.add_geom(
                name="ground", type=mj.mjtGeom.mjGEOM_PLANE, size=[0, 0, 0.05], contype=2, conaffinity=1
            )
        # The demo's floor is transparent and in a hidden visualization group.
        ground.rgba = [0.8, 0.82, 0.85, 1.0]
        ground.group = 0
        ground.friction[0] = shared["ground_material"]["dynamic_friction"]
        if training_stairs is not None:
            training_stairs.apply(spec)
        elif scut_map:
            from shu_train.tools.mj_scut_map import apply_scut_map

            apply_scut_map(spec)
        model = self.model = spec.compile()
        self.data = mj.MjData(model)
        active = [model.joint(n).id for n in asset["active_joint_names"]]
        springs = [model.joint(n).id for n in asset["spring_joint_names"]]
        self._q, self._v = model.jnt_qposadr[active], model.jnt_dofadr[active]
        self._spring_q, self._spring_v = model.jnt_qposadr[springs], model.jnt_dofadr[springs]
        root = model.joint("floating_base").id
        self._root_q, self._root_v = model.jnt_qposadr[root], model.jnt_dofadr[root]
        if (
            model.nv != 6 + len(asset["initial_joint_positions_rad"])
            or model.neq != 6
            or not np.allclose(
                model.dof_armature[self._v[self._legs]], identified["hip_solver_armature_kg_m2"], rtol=0, atol=1e-10
            )
        ):
            raise ValueError(f"{xml_path}: expected the J001 direct-drive topology and four J001 hip armatures")

        # Invert only the XML motor transmission. Dynamics already returns shaft N·m including passive effort.
        if model.nu != len(active) or set(model.actuator_trnid[:, 0]) != set(active):
            raise ValueError(f"{xml_path}: expected one motor per active joint")
        self._motors = np.array([model.actuator_trnid[:, 0].tolist().index(j) for j in active])
        self._gear = model.actuator_gear[self._motors, 0]
        if (
            np.any(model.actuator_trntype != mj.mjtTrn.mjTRN_JOINT)
            or np.any(self._gear == 0)
            or np.any(model.actuator_dyntype != mj.mjtDyn.mjDYN_NONE)
            or np.any(model.actuator_biastype != mj.mjtBias.mjBIAS_NONE)
            or np.any(model.actuator_gaintype != mj.mjtGain.mjGAIN_FIXED)
            or np.any(model.actuator_gainprm[:, 0] != 1)
        ):
            raise ValueError(f"{xml_path}: expected direct hinge torque motors with nonzero gear")
        model.actuator_ctrllimited[:] = False
        model.actuator_forcelimited[:] = False
        model.jnt_actfrclimited[active] = False
        model.dof_armature[self._v[self._wheels]] = np.subtract(
            identified["wheel_total_inertia_kg_m2"], identified["wheel_body_axial_inertia_kg_m2"]
        )
        passive = [model.joint(n).id for n in asset["passive_joint_names"]]
        model.dof_damping[model.jnt_dofadr[passive]] = shared["passive_damping"]
        model.dof_damping[self._spring_v] = 0
        model.dof_damping[self._v] = viscous[0].numpy()
        model.dof_frictionloss[self._v] = self._static
        mj.mj_setConst(model, self.data)

        initial = asset["initial_joint_positions_rad"]
        self._initial_q = model.qpos0.copy()
        self._initial_q[self._root_q : self._root_q + 3] = asset["initial_root_position_m"]
        self._initial_q[[model.joint(n).qposadr[0] for n in initial]] = list(initial.values())
        tensor = self._dynamics.motor_nm.new_tensor
        self._default, self._scale = tensor(robot.q_default_rad), tensor(policy.action_scales)
        self._clip = policy.action_clip
        self._lower = tensor([x if x is not None else -np.inf for x in shared["joint_lower_rad"]])
        self._upper = tensor([x if x is not None else np.inf for x in shared["joint_upper_rad"]])
        margin, cap = shared["joint_target_margin_rad"], shared["leg_target_abs_limit_rad"]
        self._lower[self._legs] = (self._lower[self._legs] + margin).clamp_min(-cap)
        self._upper[self._legs] = (self._upper[self._legs] - margin).clamp_max(cap)
        self._wheel_limit = shared["wheel_speed_limit_rad_s"]
        self._kp, self._kd, self._limit = (tensor(x) for x in (policy.kp, policy.kd, policy.torque_limit_nm))
        self._saturation, self._no_load = (
            tensor(shared[k]) for k in ("wheel_saturation_torque_nm", "wheel_no_load_speed_rad_s")
        )
        p1 = meta["policy_family"] == "p1"
        ranges = settings["control_randomization"] if p1 else shared["randomization"]
        evaluation = settings["evaluation"]
        self._action_range = _delay_range(evaluation["action_delay_steps"], ranges["action_delay_steps"])
        self._sensor_range = (
            (0, 0) if p1 else _delay_range(evaluation["observation_delay_steps"], ranges["observation_delay_steps"])
        )
        self.reset()

    def reset(self, *, qpos: np.ndarray | None = None, qvel: np.ndarray | None = None) -> None:
        """Reset at the supplied complete MJ pose before seeding motor and sensor histories."""
        mj.mj_resetData(self.model, self.data)
        self.data.qpos[:] = self._initial_q if qpos is None else qpos
        if qvel is not None:
            self.data.qvel[:] = qvel
        self.model.dof_frictionloss[self._v] = self._static
        mj.mj_forward(self.model, self.data)
        self._dynamics.reset([0], self._tensor_at(self.data.qpos, self._q), randomize=False)
        self.action_delay_steps, sensor_lag = (
            int(self._rng.integers(lo, hi + 1)) for lo, hi in (self._action_range, self._sensor_range)
        )
        self._actions = deque(torch.zeros(1, 6) for _ in range(self.action_delay_steps))
        self._sensors = deque([self._read_sensors()] * (sensor_lag + 1), maxlen=sensor_lag + 1)

    @staticmethod
    def _tensor_at(values: np.ndarray, addresses: np.ndarray) -> torch.Tensor:
        return torch.from_numpy(values[addresses].astype(np.float32)).unsqueeze(0)

    def _read_sensors(self) -> dict[str, np.ndarray]:
        # MuJoCo freejoint angular qvel is body-local. Use the integrated quaternion
        # directly since xmat still represents the pre-integration pose after mj_step.
        rot = np.empty(9)
        mj.mju_quat2Mat(rot, self.data.qpos[self._root_q + 3 : self._root_q + 7])
        return {
            "angular_velocity": self.data.qvel[self._root_v + 3 : self._root_v + 6].astype(np.float32),
            "gravity": -rot.reshape(3, 3)[2].astype(np.float32),
            "joint_position": self.data.qpos[self._q].astype(np.float32),
            "joint_velocity": self.data.qvel[self._v].astype(np.float32),
        }

    def frame_state(self) -> dict[str, np.ndarray]:
        """Unscaled body IMU (rad/s, unit gravity) and six absolute drive channels (rad, rad/s)."""
        if self._sensors.maxlen == 1:
            return self._read_sensors()
        return {name: value.copy() for name, value in self._sensors[0].items()}

    @torch.inference_mode()
    def step(self, action: np.ndarray) -> None:
        """Hold one six-channel policy output for five 2 ms physics ticks."""
        action = torch.as_tensor(action, dtype=torch.float32, device="cpu")
        if action.shape != (6,):
            raise ValueError("action: expected six drive channels in shape (6,)")
        disabled = ~action.isfinite().all().reshape(1)
        raw = torch.where(disabled, 0.0, action).reshape(1, 6)
        for _ in range(self._ticks):
            self._actions.append(raw)
            q_ref, qd_ref = action_targets(
                self._actions.popleft(),
                self._default,
                self._scale,
                self._clip,
                self._legs,
                self._wheels,
                self._lower,
                self._upper,
                self._wheel_limit,
            )
            q, qd = self._tensor_at(self.data.qpos, self._q), self._tensor_at(self.data.qvel, self._v)
            command = motor_torque(
                q, qd, q_ref, qd_ref, self._kp, self._kd, self._limit, self._saturation, self._no_load, self._wheels
            )
            effort = self._dynamics.effort(command, q, qd, disabled)
            self.data.ctrl[self._motors] = effort[0].numpy() / self._gear
            force = self._dynamics.spring_force(
                self._tensor_at(self.data.qpos, self._spring_q), self._tensor_at(self.data.qvel, self._spring_v)
            )
            self.data.qfrc_applied[self._spring_v] = force[0].numpy()
            # MuJoCo has one symmetric solver bound per DOF. Use the same rest
            # threshold as the signed bias in IdentifiedDynamics.effort.
            self.model.dof_frictionloss[self._v] = np.where(abs(qd[0].numpy()) <= 1e-5, self._static, self._moving)
            mj.mj_step(self.model, self.data)
            if self._sensors.maxlen > 1:
                self._sensors.append(self._read_sensors())
        mj.mj_forward(self.model, self.data)
