"""SRM closed-chain tasks; DirectRLEnv lifecycle follows Isaac Lab 2.3.2.

The 500 Hz spring/delay/control ordering follows SCUT wheelbipe25_v3,
but all robot parameters and joint mappings come from this project's YAML.
"""

import isaaclab.sim as sim_utils
import torch
from isaaclab.assets import Articulation, RigidObject, RigidObjectCfg
from isaaclab.envs import DirectRLEnv
from isaaclab.sensors import ContactSensor, RayCaster
from isaaclab.utils.buffers import DelayBuffer
from isaaclab.utils.math import euler_xyz_from_quat, quat_apply_inverse, quat_from_euler_xyz, wrap_to_pi

from shu_train.wheelleg.commands import Commands, uniform
from shu_train.wheelleg.direct_asset import DIRECT_ASSETS
from shu_train.wheelleg.dynamics import IdentifiedDynamics
from shu_train.wheelleg.history import HistoryBuffer
from shu_train.wheelleg.jump import JumpEvent, TrainingJumpButton, collision_bounds_w, tunnel_geometry
from shu_train.wheelleg.mixed_geometry import FLAT_REPLAY_Z
from shu_train.wheelleg.randomization import SensorDelay, disturbance_progress, perturb_sensors
from shu_train.wheelleg.rewards import compute_rewards
from shu_train.wheelleg.safety import airborne_enabled, leaky_termination, numerical_failure
from shu_train.wheelleg.shu_mixed_diagnostics import FORWARD_DOWN, FORWARD_UP, FREE, REVERSE_DOWN, ShuMixedDiagnostics
from shu_train.wheelleg.shu_rewards import RELEASE, joint_costs
from shu_train.wheelleg.shu_terrain import MixedTerrainRuntime, mixed_columns
from shu_train.wheelleg.tasks import TASKS
from shu_train.wheelleg.tensor_ops import (
    action_targets,
    clipped_component,
    heading_forward_velocity,
    motor_torque,
    observation_noise,
    observation_tensor,
    rotate_xy,
)

from .shu import ShuP1

# Separate the infinite flat-replay collider from the atlas; not a height command or observation.
_FLAT_REPLAY_PRIM = "/World/shu_flat_replay"


def _simulation_joint_limits(training, device: str) -> tuple[torch.Tensor, torch.Tensor]:
    # Only continuous wheel channels can be unbounded. Keep null leg stops as errors.
    limits = []
    for key, unbounded in (("joint_lower_rad", -torch.inf), ("joint_upper_rad", torch.inf)):
        values = []
        for i, value in enumerate(training.shared[key]):
            if value is None:
                if i not in training.robot.wheel_indices:
                    raise ValueError(f"robot.training.{key}[{i}]: missing physical leg limit")
                value = unbounded
            values.append(value)
        limits.append(torch.tensor(values, device=device))
    return limits[0], limits[1]


class WheelLegEnv(DirectRLEnv):
    def __init__(self, cfg, render_mode: str | None = None, **kwargs):
        from isaaclab.utils.version import get_isaac_sim_version

        if get_isaac_sim_version().major < 5:
            raise ValueError("1127 joint friction requires Isaac Sim 5+ effort-based friction properties")
        self.training = cfg.training
        super().__init__(cfg, render_mode, **kwargs)
        t, n, d = self.training, self.num_envs, self.device
        self.family = TASKS[t.task].policy
        self.joints, _ = self.robot.find_joints(list(t.asset["active_joint_names"]), preserve_order=True)
        self.springs, _ = self.robot.find_joints(list(t.asset["spring_joint_names"]), preserve_order=True)
        self.wheels, _ = self.robot.find_bodies(list(t.asset["wheel_body_names"]), preserve_order=True)
        self.base, _ = self.robot.find_bodies(t.asset["base_body_name"])
        self.contact_wheels, _ = self.contact.find_bodies(list(t.asset["wheel_body_names"]), preserve_order=True)
        self.contact_bad, _ = self.contact.find_bodies(list(t.asset["undesired_contact_body_names"]))
        self.contact_base, _ = self.contact.find_bodies(t.asset["base_body_name"])
        if len(self.joints) != 6 or len(self.springs) != 2 or len(self.wheels) != 2 or len(self.base) != 1:
            raise ValueError("USD must resolve exactly 6 active joints, 2 springs, 2 wheels and 1 base")
        self.legs, self.wheel_channels = list(t.robot.leg_indices), list(t.robot.wheel_indices)
        self.default_q = torch.tensor(t.robot.q_default_rad, device=d)
        self.action_scale = torch.tensor(t.policy.action_scales, device=d)
        self.lower, self.upper = _simulation_joint_limits(t, d)
        self.target_lower, self.target_upper = self.lower.clone(), self.upper.clone()
        self.target_lower[self.legs] += t.shared["joint_target_margin_rad"]
        self.target_upper[self.legs] -= t.shared["joint_target_margin_rad"]
        cap = t.shared["leg_target_abs_limit_rad"]
        self.target_lower[self.legs] = self.target_lower[self.legs].clamp(min=-cap)
        self.target_upper[self.legs] = self.target_upper[self.legs].clamp(max=cap)
        # J001 drive shafts are continuous. Only the CAD knee/slider have physical stops:
        # the sampled four-drive operating envelope limits targets/rewards, not PhysX joints.
        if t.asset.get("model_id") not in DIRECT_ASSETS:
            self.robot.write_joint_position_limit_to_sim(
                torch.stack((self.lower[self.legs], self.upper[self.legs]), -1).expand(n, -1, -1),
                joint_ids=[self.joints[i] for i in self.legs],
            )
        self.dynamics = IdentifiedDynamics(t.shared, t.robot, n, d)
        friction = self.dynamics.configure_chassis(randomize=not cfg.evaluation)
        self.robot.write_joint_friction_coefficient_to_sim(*friction, joint_ids=self.joints)
        self.kp = torch.tensor(t.policy.kp, device=d).expand(n, -1).clone()
        self.kd = torch.tensor(t.policy.kd, device=d).expand(n, -1).clone()
        self.torque_limit = torch.tensor(t.policy.torque_limit_nm, dtype=torch.float32, device=d)
        if self.family == "p2":
            self.wheel_torque_limits = self.torque_limit[self.wheel_channels].clamp_min(1.0)
        self.saturation = torch.tensor(t.shared["wheel_saturation_torque_nm"], device=d)
        self.no_load_speed = torch.tensor(t.shared["wheel_no_load_speed_rad_s"], device=d)
        self.power_scale = torch.ones(n, 1, device=d)
        self.voltage = torch.ones(n, 1, device=d)
        self.spring_bias = self.dynamics.f20_bias
        self.zero_bias = torch.zeros(n, 4, device=d)
        self.imu_bias = torch.zeros(n, 2, device=d)
        self.torque = self.dynamics.motor_nm
        self.raw_action = torch.zeros_like(self.torque)
        self.previous_action = torch.zeros_like(self.torque)
        self.bad_action = torch.zeros(n, dtype=torch.bool, device=d)
        self.numerical_bad = torch.zeros(n, dtype=torch.bool, device=d)
        self.iteration_raw_action_max = torch.zeros((), device=d)
        self.iteration_numerical_terminations = torch.zeros((), dtype=torch.long, device=d)
        self.spawn_checked = False
        self.spawn_check_mask = torch.ones(n, dtype=torch.bool, device=d)
        self.action_ticks = torch.zeros(n, dtype=torch.long, device=d)
        self.contact_terminal, _ = self.contact.find_bodies(list(t.asset["termination_contact_body_names"]))
        self.fall_counter = torch.zeros(n, device=d)
        self.policy_history = HistoryBuffer(n, d)
        self.history_tick = -1
        self.shu = ShuP1(self, cfg.flat_transfer) if self.family == "p1" else None
        if self.shu is None:
            self.second_action = torch.zeros_like(self.raw_action)
            self.prev_qd = torch.zeros_like(self.raw_action)
        simulate_jump_button = cfg.simulate_jump_button
        self.commands = (
            self.shu.commands if self.shu is not None else Commands(t, n, d, sample_jump_motion=simulate_jump_button)
        )
        self.training_jump_button = TrainingJumpButton(t.stage, n, d) if simulate_jump_button else None
        self._operator_jump_height = None
        self.command_curriculum = None
        self.jump = JumpEvent(t.stage, n, d) if self.family == "p3" else None
        self.mixed_curriculum = MixedTerrainRuntime(t.stage["terrain"], n, d) if t.task == "p1-stairs" else None
        self.mixed_diagnostics = None
        if self.mixed_curriculum is not None:
            if any(t.stage[k] != 0 for k in ("progress_weight", "impact_weight")):
                raise ValueError("P1 mixed progress and impact diagnostics are not PPO rewards")
            self.replay_origins = self.terrain._compute_env_origins_grid(n, cfg.scene.env_spacing)
            self.replay_origins[:, 2] = FLAT_REPLAY_Z
            columns = mixed_columns(t.stage["terrain"], production=True)
            self.mixed_up_columns = torch.tensor([name == "pyramid_down" for name, _, _ in columns], device=d)
            self.mixed_lip_columns = torch.tensor([lip for _, lip, _ in columns], device=d)
            self.mixed_diagnostics = ShuMixedDiagnostics(
                n,
                d,
                wheels=self.contact_wheels,
                guides=self.shu.event.guides,
                body_count=len(self.contact.body_names),
                physics_dt=self.physics_dt,
                step_dt=self.step_dt,
                contact_force_n=self.shu.event.p["contact_force_n"],
                window_s=t.stage["stuck_window_s"],
                up_window_s=t.stage.get("up_stuck_window_s"),
                distance_m=t.stage["stuck_distance_m"],
                terrain=t.stage["terrain"] if self.mixed_curriculum.directional else None,
                wheel_radius_m=t.shared["wheel_radius_m"],
                wheel_electrical_limit_nm=self.dynamics.wheel_electrical_limit_nm,
            )
        self.airborne = torch.zeros(n, dtype=torch.bool, device=d)
        self.air_enter = torch.zeros(n, device=d)
        self.air_exit = torch.zeros(n, device=d)
        self.air_elapsed = torch.zeros(n, device=d)
        self.obstacle_hit = self.airborne.clone()
        self.contact_peaks = torch.zeros(n, len(self.contact.body_names), device=d)
        self.commands_fixed = False
        self.fixed_command = None
        self.reward_sums = {}
        self.state = {}
        self.initial_position = torch.zeros(n, 3, device=d)
        self.previous_position = torch.zeros_like(self.initial_position)
        self._stage_command_tick = -1
        self._jump_sample_tick = -1
        self.jump_blocked = self.obstacle_hit.clone()
        self.stair_tracking_sum = torch.zeros(n, device=d) if self.mixed_curriculum is not None else None
        self.training_iteration_offset = 0
        r = t.shared["randomization"]
        if cfg.evaluation:
            obs_history = 0 if self.shu is not None else t.settings["evaluation"]["observation_delay_steps"]
            self.obs_delay = DelayBuffer(obs_history, n, d)
            act_history = t.settings["evaluation"]["action_delay_steps"]
        else:
            self.obs_delay = SensorDelay(n, d)
            controls = t.settings["control_randomization"] if self.shu is not None else r
            act_history = controls["action_delay_steps"][1]
        self.act_delay = DelayBuffer(act_history, n, d)
        self.noise = observation_noise(t.robot, t.policy, t.shared["observation_noise"], d)
        self.delayed_sensor = torch.zeros(n, 18, device=d)
        self.sensor_counter = -1
        self.push_timer = torch.zeros(n, device=d)
        self.map_wrench_timer = torch.zeros_like(self.push_timer) if self.mixed_curriculum is not None else None
        self.push_remaining = torch.zeros(n, device=d)
        self.push_force = torch.zeros(n, 1, 3, device=d)
        self.push_torque = torch.zeros_like(self.push_force)
        self.collision_timer = torch.zeros(n, device=d)
        self.collision_remaining = torch.zeros(n, device=d)
        self.collision_force = torch.zeros(n, 1, 3, device=d)
        self.disturbance_phase = t.stage["disturbance_phase"] if self.family == "p1" else None
        # Static privileged quantities are read after startup randomization.
        masses = self.robot.root_physx_view.get_masses().to(d)
        self.mass_ratio = masses[:, self.base] / self.robot.data.default_mass.to(d)[:, self.base]
        shape_counts = [
            self.robot._physics_sim_view.create_rigid_body_view(path).max_shapes
            for path in self.robot.root_physx_view.link_paths[0]
        ]
        material = self.robot.root_physx_view.get_material_properties().to(d)
        self.wheel_material = torch.cat(
            [material[:, sum(shape_counts[:i]) : sum(shape_counts[: i + 1])].mean(1) for i in self.wheels], -1
        )
        if t.task == "p3-tunnel":
            self.beam_top_z = torch.zeros(n, device=d)
            bounds = t.stage["tunnel"]["collision_bounds_m"]
            if set(bounds) != set(self.robot.body_names) or set(t.asset["collision_body_names"]) != set(bounds):
                raise ValueError("P3 tunnel bounds and collision_body_names must cover every USD robot body")
            self.tunnel_collision_bounds = torch.tensor([bounds[name] for name in self.robot.body_names], device=d)
            box = self.tunnel_collision_bounds
            if box.shape != (self.robot.num_bodies, 2, 3) or not (
                torch.isfinite(box).all() and (box[:, 1] > box[:, 0]).all()
            ):
                raise ValueError("P3 tunnel collision_bounds_m must contain finite, ordered link-local XYZ bounds")

    def _setup_scene(self) -> None:
        self.robot = Articulation(self.cfg.robot)
        self.scene.articulations["robot"] = self.robot
        self.contact = ContactSensor(self.cfg.contact_sensor)
        self.scene.sensors["contact"] = self.contact
        self.scanner = None
        if self.cfg.height_scanner is not None:
            self.scanner = RayCaster(self.cfg.height_scanner)
            self.scene.sensors["height"] = self.scanner
        # 改自 SCUT wheelbipe25_v3/env.py:2731-2741: explicit terrain, then one clone.
        self.cfg.terrain.num_envs = self.scene.cfg.num_envs
        self.cfg.terrain.env_spacing = self.scene.cfg.env_spacing
        self.terrain = self.cfg.terrain.class_type(self.cfg.terrain)
        if self.training.task == "p1-stairs":
            # Same GroundPlaneCfg and material as TerrainImporter.import_ground_plane for p1-flat.
            # A sibling prim keeps the atlas RayCaster from selecting this plane as its mesh.
            plane = sim_utils.GroundPlaneCfg(physics_material=self.cfg.terrain.physics_material, size=(2e6, 2e6))
            plane.func(_FLAT_REPLAY_PRIM, plane, translation=(0.0, 0.0, FLAT_REPLAY_Z))
        self.obstacle_contacts = {}
        if self.training.task == "p3-tunnel":
            self._spawn_tunnel()
            for name, sensor_cfg in self.cfg.obstacle_contact_sensors.items():
                sensor = ContactSensor(sensor_cfg)
                self.obstacle_contacts[name] = sensor
                self.scene.sensors[f"obstacle_{name}"] = sensor
        self.scene.clone_environments(copy_from_source=False)
        if self.device == "cpu":
            global_paths = ["/World/ground"]
            if self.training.task == "p1-stairs":
                global_paths.append(_FLAT_REPLAY_PRIM)
            self.scene.filter_collisions(global_prim_paths=global_paths)
        light = sim_utils.DomeLightCfg(intensity=2000.0, color=(0.75, 0.75, 0.75))
        light.func("/World/Light", light)

    def _spawn_tunnel(self) -> None:
        p = self.training.stage["tunnel"]
        beam_start = p["beam_offset_from_entrance_m"]
        box = sim_utils.CuboidCfg(
            size=(p["beam_length_m"], p["beam_width_m"], p["beam_height_m"] - p["beam_bottom_m"]),
            collision_props=sim_utils.CollisionPropertiesCfg(),
            rigid_props=sim_utils.RigidBodyPropertiesCfg(kinematic_enabled=True, disable_gravity=True),
        )
        self.beam = RigidObject(
            RigidObjectCfg(
                prim_path="/World/envs/env_.*/TunnelBeam",
                spawn=box,
                init_state=RigidObjectCfg.InitialStateCfg(
                    pos=(beam_start + p["beam_length_m"] / 2, 0.0, (p["beam_height_m"] + p["beam_bottom_m"]) / 2)
                ),
            )
        )
        self.scene.rigid_objects["beam"] = self.beam

    def _sensors(self) -> torch.Tensor:
        return torch.cat(
            (
                self.robot.data.root_ang_vel_b,
                self.robot.data.projected_gravity_b,
                self.robot.data.joint_pos[:, self.joints],
                self.robot.data.joint_vel[:, self.joints],
            ),
            -1,
        )

    def _sample_sensors(self, tick: int) -> None:
        if self.sensor_counter != tick:
            sensor = perturb_sensors(self._sensors(), self.zero_bias, self.imu_bias, self.legs)
            self.delayed_sensor = self.obs_delay.compute(sensor)
            self.sensor_counter = tick

    def _pre_physics_step(self, actions: torch.Tensor) -> None:
        maximum = torch.nan_to_num(actions.abs(), nan=float("inf"), posinf=float("inf")).amax()
        self.iteration_raw_action_max = torch.maximum(self.iteration_raw_action_max, maximum)
        if self.shu is not None:
            if self.shu.flat is not None and self.common_step_counter % self.training.settings["rollout_steps"] == 0:
                self.shu.commands.begin_rollout()
            self.shu.second_action.copy_(self.previous_action)
            self.shu.event.begin_step()
        else:
            self.second_action.copy_(self.previous_action)
            self.prev_qd.copy_(self.robot.data.joint_vel[:, self.joints])
            if self.training.task == "p2-spin":
                # List indexing snapshots the last motor torque before the next five PD updates.
                self.previous_wheel_torque = self.torque[:, self.wheel_channels]
        self.previous_action.copy_(self.raw_action)
        self.bad_action = ~torch.isfinite(actions).all(-1)
        self.raw_action.copy_(torch.where(self.bad_action[:, None], 0.0, actions))
        self.contact_peaks.zero_()
        self.obstacle_hit.zero_()
        if self.jump is not None:
            self.jump_interval = self.jump.active.clone()
            self.jump.begin_step()
            self.jump_blocked.zero_()
            # _apply_action can see the previous interval's last sensor sample before stepping.
            self._jump_sample_tick = self._sim_step_counter
        elif not self.cfg.evaluation:
            if self.shu is not None:
                self._push()
            elif self._spin_push_enabled:
                self._push_spin()

    def set_jump_button(
        self, button_down: torch.Tensor, *, target_height_m: float | None = None
    ) -> dict[str, torch.Tensor]:
        """Submit a same-device (N,) bool input level before observing the next action.

        The caller supplies press and release; there is no time/distance trigger.
        Compute actions from the returned observation, not the pre-button observation.
        """
        if self.jump is None:
            raise ValueError("jump button is available only on P3")
        if (
            button_down.shape != self.jump.active.shape
            or button_down.dtype != torch.bool
            or button_down.device != self.jump.active.device
        ):
            raise ValueError("jump button must be a same-device (N,) bool tensor")
        if self.training_jump_button is not None:
            raise ValueError("manual jump input cannot be mixed with the training button schedule")
        if target_height_m is not None:
            lower, upper = self.training.stage["height_range_m"]
            if not lower <= target_height_m <= upper:
                raise ValueError("jump target height is outside the configured rise range")
        self._operator_jump_height = target_height_m
        self.jump.request(button_down)
        return self._get_observations()

    def _prepare_stage_command(self) -> None:
        new_tick = self._stage_command_tick != self._sim_step_counter
        if self.jump is not None:
            if new_tick:
                self.jump.advance_command(self.step_dt)
            if new_tick and self.training_jump_button is not None:
                self.jump.request(self.training_jump_button.step(self.episode_length_buf * self.step_dt))
            requested = self.jump.requested.clone()
            if requested.any():
                t = self.training
                before = self._tunnel_geometry()[0] if t.task == "p3-tunnel" else None
                self.jump.trigger(self.robot.data.root_pos_w[:, 2], self._operator_jump_height, before_beam=before)
                fz = self.contact.data.net_forces_w[:, self.contact_wheels, 2]
                self.jump.had_support |= requested & (fz > t.shared["airborne"]["contact_force_n"]).any(-1)
        if not new_tick:
            return
        self._stage_command_tick = self._sim_step_counter
        if self.jump is not None:
            self.commands.step(self.step_dt, self.jump.command_m > 0)
        elif not self.commands_fixed:
            self.commands.step(self.step_dt, torch.zeros_like(self.airborne))

    @property
    def _spin_push_enabled(self) -> bool:
        return self.training.task == "p2-spin" and self.training.stage.get("disturbance_phase") == 1

    def _push_spin(self) -> None:
        # As on P1 flat, kick and external load share an event clock. Sample their
        # directions independently in world XY so yaw cannot select a stronger push.
        self.push_timer -= self.step_dt
        ids = (self.push_timer <= 0).nonzero().flatten()
        n = len(ids)
        if not n:
            return
        r = self.training.shared["randomization"]
        angles = uniform((-torch.pi, torch.pi), (n, 3), self.device)
        radii = torch.rand(n, 3, 1, device=self.device)
        xy = radii * torch.stack((angles.cos(), angles.sin()), dim=-1)
        velocity = self.robot.data.root_vel_w[ids].clone()
        velocity[:, :2] += xy[:, 0] * r["push_velocity_m_s"]
        self.robot.write_root_velocity_to_sim(velocity, ids)
        z = uniform((-1.0, 1.0), (n, 2, 1), self.device)
        loads_w = torch.cat((xy[:, 1:], z), dim=-1)
        self.push_force[ids, 0] = loads_w[:, 0] * r["external_force_n"]
        self.push_torque[ids, 0] = loads_w[:, 1] * r["external_torque_nm"]
        self.push_remaining[ids] = self.training.stage["push_duration_s"]
        self.push_timer[ids] = uniform(r["push_interval_s"], (n,), self.device)

    def _push(self) -> None:
        r = self.training.shared["randomization"]
        schedule = self.training.settings["disturbance"]
        iteration = self.training_iteration_offset + self.common_step_counter / self.training.settings["rollout_steps"]
        ramp_iteration = iteration - schedule["phase2_start_iteration"] if self.disturbance_phase == 2 else 0
        alpha = disturbance_progress(ramp_iteration, self.disturbance_phase, schedule["ramp_iterations"])
        amplitude = r["push_velocity_m_s"] + alpha * (schedule["final_push_velocity_m_s"] - r["push_velocity_m_s"])
        self.push_timer -= self.step_dt
        ids = (self.push_timer <= 0).nonzero().flatten()
        if len(ids):
            velocity = self.robot.data.root_vel_w[ids].clone()
            scale = amplitude
            if self.mixed_curriculum is not None:
                scale = torch.where(self.shu.flat_replay[ids, None], r["push_velocity_m_s"], amplitude)
            velocity[:, :2] += uniform((-1.0, 1.0), (len(ids), 2), self.device) * scale
            self.robot.write_root_velocity_to_sim(velocity, ids)
        wrench_ids = ids
        if self.map_wrench_timer is not None:
            # Only atlas episodes have independent clocks. Flat retention inherits the
            # simultaneous push + wrench event from standalone flat, even across resets.
            self.map_wrench_timer -= self.step_dt
            due = ~self.shu.flat_replay & (self.map_wrench_timer <= 0)
            map_ids = due.nonzero().flatten()
            self.map_wrench_timer[map_ids] = uniform(r["push_interval_s"], (len(map_ids),), self.device)
            wrench_ids = torch.cat((ids[self.shu.flat_replay[ids]], map_ids))
        if len(wrench_ids):
            shape = (len(wrench_ids), 1, 3)
            self.push_force[wrench_ids] = uniform((-r["external_force_n"], r["external_force_n"]), shape, self.device)
            self.push_torque[wrench_ids] = uniform(
                (-r["external_torque_nm"], r["external_torque_nm"]), shape, self.device
            )
            self.push_remaining[wrench_ids] = r["external_wrench_duration_s"]
        if len(ids):
            self.push_timer[ids] = uniform(r["push_interval_s"], (len(ids),), self.device)
        if self.disturbance_phase == 2:
            self.collision_timer -= self.step_dt
            collision_ids = ((self.collision_timer <= 0) & ~self.shu.flat_replay).nonzero().flatten()
            count = len(collision_ids)
            if count:
                force_range = schedule["collision_force_range_n"]
                magnitude = force_range[0] + alpha * (force_range[1] - force_range[0])
                angle = uniform((-torch.pi, torch.pi), (count,), self.device)
                lateral = torch.rand(count, device=self.device) < schedule["lateral_probability"]
                sign = torch.where(torch.rand(count, device=self.device) < 0.5, -1.0, 1.0)
                angle = torch.where(lateral, sign * torch.pi / 2, angle)
                self.collision_force[collision_ids, 0, 0] = magnitude * angle.cos()
                self.collision_force[collision_ids, 0, 1] = magnitude * angle.sin()
                self.collision_remaining[collision_ids] = schedule["collision_duration_s"]
                self.collision_timer[collision_ids] = uniform(schedule["collision_interval_s"], (count,), self.device)

    def _apply_wrench(self) -> None:
        # 改自 SCUT manager/mdp/isaaclab/events.py:438-488: local-frame force/torque sampling.
        # Isaac 2.3.2 events.py:1038-1043 and wrench_composer.py:221 verify the new API.
        spin_push = not self.cfg.evaluation and self._spin_push_enabled
        steps = self.push_remaining / self.physics_dt
        if spin_push:
            # P2 uses whole ticks. Avoid a residual force on tick 51 from float32 subtraction.
            steps = steps.round()
            self.push_remaining = (steps - 1).clamp_min(0) * self.physics_dt
        else:
            self.push_remaining = (self.push_remaining - self.physics_dt).clamp_min(0)
        push_fraction = steps.clamp(0, 1)[:, None, None]
        collision_fraction = (self.collision_remaining / self.physics_dt).clamp(0, 1)[:, None, None]
        force = self.push_force * push_fraction + self.collision_force * collision_fraction
        torque = self.push_torque * push_fraction
        if spin_push:
            # Isaac Lab 2.3.2 wrench_composer.py:291-297 caches link poses until reset.
            # Reproject the world load every physics tick even when the sample is held.
            q = self.robot.data.body_link_quat_w[:, self.base[0]]
            force = quat_apply_inverse(q, force[:, 0])[:, None]
            torque = quat_apply_inverse(q, torque[:, 0])[:, None]
        self.robot.permanent_wrench_composer.set_forces_and_torques(
            forces=force,
            torques=torque,
            body_ids=self.base,
            is_global=False,
        )
        self.collision_remaining = (self.collision_remaining - self.physics_dt).clamp_min(0)

    def _apply_action(self) -> None:
        self._apply_wrench()
        self._sample_sensors(self._sim_step_counter - 1)
        self._record_contacts(self._sim_step_counter - 1)
        t = self.training
        delayed = self.act_delay.compute(self.raw_action)
        delayed = torch.where((self.action_ticks < self.act_delay.time_lags)[:, None], 0.0, delayed)
        self.action_ticks += 1
        q_ref, qd_ref = action_targets(
            delayed,
            self.default_q,
            self.action_scale,
            t.policy.action_clip,
            self.legs,
            self.wheel_channels,
            self.target_lower,
            self.target_upper,
            t.shared["wheel_speed_limit_rad_s"],
        )
        q = self.robot.data.joint_pos[:, self.joints]
        qd = self.robot.data.joint_vel[:, self.joints]
        command = motor_torque(
            q,
            qd,
            q_ref,
            qd_ref,
            self.kp,
            self.kd,
            self.torque_limit,
            self.saturation,
            self.no_load_speed,
            self.wheel_channels,
            diagnostics=self.mixed_diagnostics,
        )
        disabled = self.bad_action
        if self.shu is not None:
            disabled = disabled | (self.shu.event.phase == RELEASE)
        effort = self.dynamics.effort(command, q, qd, disabled)
        self.robot.set_joint_effort_target(effort, joint_ids=self.joints)
        force = self.dynamics.spring_force(
            self.robot.data.joint_pos[:, self.springs], self.robot.data.joint_vel[:, self.springs]
        )
        self.robot.set_joint_effort_target(force, joint_ids=self.springs)

    def _record_contacts(self, tick: int) -> None:
        if self.shu is not None:
            self.shu.sample(tick)
            if self.mixed_diagnostics is not None:
                self.mixed_diagnostics.sample_contacts(tick, self.contact.data.net_forces_w)
        forces = torch.linalg.vector_norm(self.contact.data.net_forces_w_history, dim=-1).amax(1)
        self.contact_peaks = torch.maximum(self.contact_peaks, forces)
        if self.jump is None or tick <= self._jump_sample_tick:
            return
        self._jump_sample_tick = tick
        self._sample_jump()

    def _sample_jump(self) -> None:
        t = self.training
        data = self.robot.data
        force = self.contact.data.net_forces_w
        wheel_contact = force[:, self.contact_wheels, 2] > t.shared["airborne"]["contact_force_n"]
        ground_z = self.terrain.env_origins[:, 2:3]
        clearance = data.body_pos_w[:, self.wheels, 2] - ground_z - t.shared["wheel_radius_m"]
        roll, pitch, _ = euler_xyz_from_quat(data.root_quat_w)
        limit = t.stage["landing_tilt_rad"]
        stable = (wrap_to_pi(roll).abs() < limit) & (wrap_to_pi(pitch).abs() < limit)
        threshold = t.shared["termination"]["contact_force_n"]
        stable &= ~(force[:, self.contact_terminal].norm(dim=-1) > threshold).any(-1)
        valid = torch.ones_like(stable)
        over = blocked = None
        if t.task == "p3-tunnel":
            # Each filtered sensor covers one robot body and one beam per environment.
            for sensor in self.obstacle_contacts.values():
                filtered = sensor.data.force_matrix_w[:, 0]
                self.obstacle_hit |= (filtered.norm(dim=-1) > threshold).any(-1)
            _, over, blocked, self.tunnel_past = self._tunnel_geometry()
            self.jump_blocked |= blocked
            ground = clearance.abs() <= t.stage["tunnel"]["ground_tolerance_m"]
            valid = self.tunnel_past & (ground | ~wheel_contact).all(-1)
        self.jump.sample(
            self.physics_dt,
            data.root_pos_w[:, 2],
            data.root_lin_vel_w[:, 2],
            wheel_contact,
            stable,
            valid,
            self.obstacle_hit,
            wheel_clearance=clearance.amin(-1),
            takeoff_clearance_m=t.shared["airborne"]["wheel_clearance_m"],
            above_beam=over,
            blocked_at_beam=blocked,
        )

    def _measure(self) -> dict:
        t = self.training
        data = self.robot.data
        q = data.root_quat_w
        roll, pitch, yaw = euler_xyz_from_quat(q)
        roll, pitch = wrap_to_pi(roll), wrap_to_pi(pitch)
        wheels_w = data.body_pos_w[:, self.wheels]
        relative = wheels_w - data.root_pos_w[:, None]
        wheel_b = quat_apply_inverse(q[:, None].expand(-1, 2, -1).reshape(-1, 4), relative.reshape(-1, 3)).reshape(
            -1, 2, 3
        )
        wheel_vel = quat_apply_inverse(
            q[:, None].expand(-1, 2, -1).reshape(-1, 4), data.body_lin_vel_w[:, self.wheels].reshape(-1, 3)
        ).reshape(-1, 2, 3)
        ground = self.terrain.env_origins[:, 2]
        if self.scanner is not None:
            ground = torch.where(self.shu.flat_replay, ground, self.scanner.data.ray_hits_w[:, :, 2].median(-1).values)
        base_height = data.root_pos_w[:, 2] - ground
        clearance = wheels_w[:, :, 2] - ground[:, None] - t.shared["wheel_radius_m"]
        force = self.contact_peaks[:, self.contact_wheels]
        contact = force > t.shared["airborne"]["contact_force_n"]
        height_target = self.commands.height[:, 0]
        if self.shu is not None:
            measured_vx = heading_forward_velocity(data.root_lin_vel_w, yaw)
        elif t.task == "p3-tunnel":
            measured_vx = data.root_lin_vel_w[:, 0]
        else:
            measured_vx = data.root_lin_vel_b[:, 0] * pitch.cos()
        linear_error = measured_vx - self.commands.value[:, 0]
        angular_error = data.root_ang_vel_b[:, 2] - self.commands.value[:, 2]
        height_error = base_height - height_target
        leg_vector = wheel_b - wheel_b.new_tensor(t.shared["hip_pivot_positions_b_m"])
        return dict(
            velocity=data.root_lin_vel_b,
            velocity_w=data.root_lin_vel_w,
            angular_velocity=data.root_ang_vel_b,
            gravity=data.projected_gravity_b,
            roll=roll,
            pitch=pitch,
            yaw=yaw,
            base_height=base_height,
            ground=ground,
            wheel_position_w=wheels_w,
            wheel_position_b=wheel_b,
            wheel_velocity_b=wheel_vel,
            clearance=clearance,
            wheel_contact=contact,
            wheel_force=force,
            linear_error=linear_error,
            angular_error=angular_error,
            height_error=height_error,
            undesired_force=self.contact_peaks[:, self.contact_bad],
            leg_length=leg_vector[:, :, [0, 2]].norm(dim=-1),
            leg_angle=torch.atan2(leg_vector[:, :, 0], -leg_vector[:, :, 2]),
            torque=self.torque,
            wheel_torque=self.torque[:, self.wheel_channels],
            wheel_velocity=data.joint_vel[:, self.joints][:, self.wheel_channels],
            hip_velocity=data.joint_vel[:, self.joints][:, self.legs],
            action=self.raw_action,
            previous_action=self.previous_action,
        )

    def _get_dones(self) -> tuple[torch.Tensor, torch.Tensor]:
        self.numerical_bad = numerical_failure(
            self.robot.data.joint_vel,
            self.robot.data.root_lin_vel_b,
            self.robot.data.root_ang_vel_b,
            self.training.shared["numerical_safety"],
        )
        self.numerical_bad |= ~torch.isfinite(self.robot.data.root_pos_w).all(-1) | ~torch.isfinite(
            self.robot.data.root_quat_w
        ).all(-1)
        self._record_contacts(self._sim_step_counter)
        s = self._measure()
        t, dt = self.training, self.step_dt
        if self.shu is not None:
            timeout = self._sim_step_counter - self.shu.event.born >= round(
                t.settings["episode_length_s"] / self.physics_dt
            )
            if self.mixed_curriculum is not None:
                outside = self.shu.free_map.outside(self.robot.data.root_pos_w) & ~self.shu.flat_replay
                s["map_boundary_timeout"] = outside
                s["normal_time_limit"] = timeout & ~outside
                timeout |= outside
            terminated = self.shu.update(s, timeout)
            timeout |= self.shu.event.unknown_guide
            self.numerical_bad |= self.shu.event.numerical_failure
            self.iteration_numerical_terminations += self.numerical_bad.sum()
            if self.mixed_curriculum is not None:
                s["map_boundary_timeout"] &= ~terminated
                s["normal_time_limit"] &= ~terminated
                # A normal time limit can coincide with the first supported arrival.
                blocked = terminated | timeout
                if self.shu.crossing_practice:
                    blocked = terminated | outside | self.shu.event.unknown_guide
                self.mixed_curriculum.step(
                    self.terrain,
                    self.previous_position,
                    self.robot.data.root_pos_w,
                    self.commands.value[:, 0] * s["yaw"].cos(),
                    blocked,
                    wheel_contact=self.contact.data.net_forces_w[:, self.contact_wheels, 2]
                    > t.shared["airborne"]["contact_force_n"],
                )
            s["terminated"] = terminated
            self.state = s
            return terminated, timeout & ~terminated
        self.iteration_numerical_terminations += self.numerical_bad.sum()
        if airborne_enabled(t.task):
            air = t.shared["airborne"]
            candidate = ~s["wheel_contact"].any(-1) & (s["clearance"].amin(-1) > air["wheel_clearance_m"])
            candidate &= s["base_height"] > air["base_height_m"]
            self.air_enter = torch.where(candidate, self.air_enter + dt, 0)
            self.air_exit = torch.where(s["wheel_contact"].any(-1), self.air_exit + dt, 0)
            self.airborne |= self.air_enter >= air["enter_duration_s"]
            self.air_elapsed = torch.where(self.airborne, self.air_elapsed + dt, 0)
            self.airborne &= (self.air_exit < air["exit_duration_s"]) & (self.air_elapsed < air["max_duration_s"])
            tilt_limit = torch.where(
                self.airborne, t.shared["termination"]["airborne_tilt_rad"], t.shared["termination"]["tilt_rad"]
            )
        else:
            self.airborne.zero_()
            tilt_limit = t.shared["termination"]["tilt_rad"]
        tilt_fail = (s["roll"].abs() > tilt_limit) | (s["pitch"].abs() > tilt_limit)
        body_hit = (self.contact_peaks[:, self.contact_terminal] > t.shared["termination"]["contact_force_n"]).any(-1)
        term = t.shared["termination"]
        self.fall_counter, fell = leaky_termination(
            self.fall_counter, tilt_fail | body_hit, dt, term["duration_s"], term["decay_s"]
        )
        terminated = fell | self.bad_action | self.numerical_bad
        # DirectRLEnv increments this buffer before _get_dones. Include the last P2 policy interval.
        timeout = self.episode_length_buf >= self.max_episode_length
        if self.jump is not None:
            if t.task == "p3-tunnel":
                terminated |= self.obstacle_hit | self.jump_blocked
            # The episode time limit interrupts an event; only its own deadline is a task failure.
            self.jump.finish_step(self.physics_dt, terminated | timeout)
            terminated |= self.jump.failed
        s["terminated"] = terminated
        self.state = s
        success = self.jump.landing_pulse if t.task == "p3-tunnel" else torch.zeros_like(terminated)
        return terminated | success, timeout & ~(terminated | success)

    def _get_rewards(self) -> torch.Tensor:
        t, s = self.training, self.state
        n = self.num_envs
        if self.shu is not None:
            terms = self.shu.rewards(s)
        else:
            one = torch.ones(n, device=self.device)
            s.update(
                tracking_mask=one,
                height_mask=one,
                vx_cmd=self.commands.value[:, 0],
                wz_cmd=self.commands.value[:, 2],
                ground_drive=torch.ones_like(self.airborne) if self.jump is None else ~self.jump_interval,
                height_rate=self.commands.height_rate,
                requested_speed=self.commands.value[:, :2].norm(dim=-1),
                airborne=self.airborne,
                contact_multiplier=torch.where(self.airborne, 25.0, 1.0),
                termination_multiplier=torch.where(self.airborne, 6.0, 1.0),
            )
            if self.family == "p2":
                s.update(
                    previous_wheel_torque=self.previous_wheel_torque,
                    wheel_torque_limits=self.wheel_torque_limits,
                    first_action=self.episode_length_buf <= 1,
                )
                actual = rotate_xy(s["velocity_w"][:, :2], -self.commands.reference_yaw)
                target = self.commands.translation
                s["translation_error"] = actual - target
                s["requested_speed"] = target.norm(dim=-1)
                s["speed_error"] = actual.norm(dim=-1) - s["requested_speed"]
                s["linear_error"] = s["translation_error"].norm(dim=-1)
            weights = t.settings["rewards"]
            if self.jump is not None:
                s["jump"] = self.jump
                flight = self.jump.flight
                s["height_mask"] = s["ground_drive"].float()
                s["tracking_mask"] = torch.where(flight, t.stage["flight_tracking_scale"], 1.0)
                s["termination_multiplier"] = one
                s["contact_multiplier"] = one
                unavailable = "jump_landing" if t.task == "p3-tunnel" else "tunnel_crossing"
                weights = {name: value for name, value in weights.items() if name != unavailable}
            terms = compute_rewards(
                s, t.settings["reward_parameters"], weights, self.step_dt, t.settings["reward_clip"]
            )
            s.update(
                joint_pos=self.robot.data.joint_pos[:, self.joints],
                joint_vel=self.robot.data.joint_vel[:, self.joints],
                previous_joint_vel=self.prev_qd,
                previous_previous_action=self.second_action,
            )
            costs = joint_costs(s, self.lower[self.legs], self.upper[self.legs], self.step_dt)
            for name, cost in costs.items():
                # Ground driving is agreed; takeoff-specific smoothing is not. Torque and limits always apply.
                enabled = one
                if self.jump is not None and name not in ("joint_torque", "leg_soft_limits"):
                    enabled = torch.where(s["ground_drive"], one, t.stage["jump_smooth_scale"])
                terms[name] = -cost.clamp_max(1) * enabled * self.step_dt
        if self.mixed_curriculum is not None:
            # Only the tight Fudan term grades the entire episode, including travel beyond the tower.
            error = self.commands.value[:, 0] - self.robot.data.root_lin_vel_b[:, 0]
            stairs = t.stage.get("stair_rewards")
            scale, sigma = (stairs["tracking_scale"], stairs["tracking_sigma"]) if stairs else (1.3, 0.25)
            rate = (scale * torch.exp(-error.square() / sigma)).clamp_max(1.0)
            self.stair_tracking_sum += torch.where(self.numerical_bad, 0.0, rate) * self.step_dt
            mix = self.mixed_curriculum
            self.mixed_diagnostics.step_route(
                self.robot.data.root_pos_w[:, :2] - self.previous_position[:, :2],
                self.commands.value[:, 0],
                completed=mix.crossed | mix.reverse_completed,
                invalid_motion=self.numerical_bad,
                state=s,
                legs=self.legs,
            )
            if t.stage.get("stuck_weight", 0.0):
                # No penalty after the first original distance pass, even if the robot later returns.
                diag = self.mixed_diagnostics
                stalled = diag.stuck_now & ~mix.distance_passed
                # Settle only the uninterrupted stall still active at the normal time limit.
                timeout = stalled & diag.upstairs & s["normal_time_limit"] & ~self.shu.event.unknown_guide
                extra = t.stage.get("up_stuck_timeout_multiplier", 1.0) - 1.0
                ticks = stalled.float() + extra * torch.where(timeout, diag.stuck_steps, 0)
                terms["stuck"] = -t.stage["stuck_weight"] * self.step_dt * ticks
        self.previous_position.copy_(self.robot.data.root_pos_w)
        for name, value in terms.items():
            # SCUT wheelbipe25_v3/env.py:4007-4018: mask with where, never NaN * 0.
            terms[name] = torch.where(self.numerical_bad, 0.0, terms[name])
            if name not in self.reward_sums:
                self.reward_sums[name] = torch.zeros(n, device=self.device)
            self.reward_sums[name] += terms[name]
        # Preserve pre-reset measurements for evaluation; reset environments cannot contaminate metrics.
        self.extras["evaluation"] = {
            "errors": torch.stack((s["linear_error"], s["angular_error"], s["height_error"]), -1).detach().clone(),
            "failed": s["terminated"].detach().clone(),
            "position": self.robot.data.root_pos_w.detach().clone(),
        }
        if self.mixed_curriculum is not None:
            mix = self.mixed_curriculum
            self.extras["stairs"] = {
                "traverse": mix.traverse.clone(),
                "reverse_descent": mix.reverse_descent.clone(),
                "reverse_descent_completed": mix.reverse_completed.clone(),
                "forward_outward_completed": mix.crossed.clone(),
                "stuck_now": self.mixed_diagnostics.stuck_now.clone(),
                "map_boundary_timeout": s["map_boundary_timeout"].clone(),
                "normal_time_limit": s["normal_time_limit"].clone(),
            }
        if self.jump is not None:
            self.extras["jump"] = {
                "succeeded": self.jump.landing_pulse.clone(),
                "failed": (self.jump.failed | (self.jump.finished & s["terminated"])).clone(),
                "first_touch": self.jump.first_touch.clone(),
            }
        if self.shu is not None and (not self.commands_fixed or self.mixed_curriculum is not None):
            event = self.shu.event
            handoff = event.handoff & ~self.shu.flat_replay if self.commands_fixed else event.handoff
            self.commands.handoff(handoff)
        return torch.stack(list(terms.values())).sum(0) if terms else s["base_height"].new_zeros(n)

    def _get_observations(self) -> dict[str, torch.Tensor]:
        self._sample_sensors(self._sim_step_counter)
        if self.shu is None:
            self._prepare_stage_command()
        else:
            self.shu.observe_commands()
        s = self._measure()
        t = self.training
        sensor = self._sensors()

        def make_fields(values):
            return dict(
                command=self.commands.value,
                height=self.commands.height,
                angular_velocity=values[:, :3],
                gravity=values[:, 3:6],
                joint_position=values[:, 6:12],
                joint_velocity=values[:, 12:18],
                previous_action=self.raw_action,
            )

        clean = observation_tensor(t.robot, t.policy, make_fields(sensor))
        noise = None if self.cfg.evaluation else (2 * torch.rand_like(clean) - 1) * self.noise
        actor = observation_tensor(t.robot, t.policy, make_fields(self.delayed_sensor), noise=noise)
        clips = dict(t.robot.observation_clip)

        def component(name, value, scale=1.0):
            return clipped_component(value, clips[name], scale)

        privileged = torch.cat(
            (
                component("kp", self.kp),
                component("kd", self.kd),
                component("torque", self.torque, t.shared["critic_torque_scale"]),
                # Keep the checkpoint's single privileged lag field. Actor inputs never include lag values.
                component("delay_steps", self.obs_delay.time_lags.reshape(self.num_envs, -1).float().mean(1, True)),
                component("delay_steps", self.act_delay.time_lags[:, None]),
                component("wheel_linear_velocity", s["wheel_velocity_b"].flatten(1)),
                component(
                    "wheel_contact",
                    (self.shu.event.wheel_contact if self.shu is not None else s["wheel_contact"]).float(),
                ),
                component("mass_ratio", self.mass_ratio),
                component("material", self.wheel_material),
                component("spring_force", self.spring_bias),
                component("voltage_scale", self.voltage),
                component("power_scale", self.power_scale),
            ),
            -1,
        )
        request = self.jump.command_m[:, None] if self.jump is not None else torch.zeros_like(self.commands.height)
        critic = torch.cat(
            (
                clean,
                request,
                component("base_linear_velocity", s["velocity"]),
                component("base_height", s["base_height"][:, None]),
                privileged,
                component("command_error", torch.stack((s["linear_error"], s["angular_error"], s["height_error"]), -1)),
            ),
            -1,
        )
        if self.scanner is not None:
            # A shared mixed critic expects 77 rays; pure flat sees its own plane, never the overhead atlas.
            ground_z = torch.where(
                self.shu.flat_replay[:, None], self.terrain.env_origins[:, 2:3], self.scanner.data.ray_hits_w[:, :, 2]
            )
            scan = self.robot.data.root_pos_w[:, 2:3] - ground_z
            critic = torch.cat((critic, component("height_scan", scan)), -1)
        self.policy_history.update(actor, self.history_tick != self._sim_step_counter)
        self.history_tick = self._sim_step_counter
        return {
            "policy": torch.cat((actor, request), -1),
            "critic": critic,
            "history": self.policy_history.flat(),
            "estimator_target": s["velocity"].clone(),  # nonfinite labels are excluded by the estimator update
        }

    def reset(self, seed: int | None = None, options: dict | None = None):
        # DirectRLEnv.reset (api_reference/direct_env.py:313-331) calls sim.forward before returning.
        result = super().reset(seed=seed, options=options)
        if not self.spawn_checked:
            maximum = self.training.shared["spawn_clearance_max_m"]
            if self.shu is not None and self.shu.direct_reset:
                # A high wheel is expected for unequal legs; the lower collider sets the spawn gap.
                # Direct air births have their own pre-write clearance check and are not ground starts.
                rows = ~self.spawn_check_mask & ~self.shu.event.air_birth
                if rows.any():
                    data = self.robot.data
                    root = torch.cat(
                        (data.root_pos_w[rows] - self.terrain.env_origins[rows], data.root_quat_w[rows]), dim=-1
                    )
                    minimum = self.shu.collider_minimum_z(root, data.joint_pos[rows])
                    bad = ~torch.isfinite(minimum) | (minimum < 0) | (minimum > maximum)
                    if bad.any():
                        measured = minimum[bad].detach().cpu().tolist()
                        raise ValueError(
                            f"Initial whole-body clearance outside [0, {maximum}] m or non-finite: {measured[:16]} m"
                        )
            clearance = (
                self.robot.data.body_pos_w[:, self.wheels, 2]
                - self.terrain.env_origins[:, 2:3]
                - self.training.shared["wheel_radius_m"]
            )
            values = clearance[self.spawn_check_mask]
            bad = ~torch.isfinite(values) | (values > maximum)
            if bad.any():
                measured = values[bad].detach().cpu().tolist()
                raise ValueError(
                    f"Initial wheel-bottom clearance exceeds {maximum} m or is non-finite: {measured[:16]} m"
                )
            self.spawn_checked = True
        return result

    def _reset_idx(self, env_ids: torch.Tensor) -> None:
        t = self.training
        if self.reward_sums:
            self.extras["log"] = {
                f"Episode_Reward/{k}": v[env_ids].mean() / self.max_episode_length_s
                for k, v in self.reward_sums.items()
            }
            for value in self.reward_sums.values():
                value[env_ids] = 0
        if self.mixed_curriculum is not None:
            ended_ids = env_ids[self.episode_length_buf[env_ids] > 0]
            if self.mixed_diagnostics is not None and ended_ids.numel():
                self.mixed_diagnostics.record_ended(
                    ended_ids,
                    terminated=self.reset_terminated,
                    timeout=self.reset_time_outs,
                    physical_failure=self.shu.event.physical_failure,
                    numerical_failure=self.numerical_bad,
                    boundary_timeout=self.state.get("map_boundary_timeout"),
                    normal_time_limit=self.state.get("normal_time_limit"),
                    atlas=~self.shu.flat_replay,
                )
            self.mixed_curriculum.reset(
                self.terrain,
                env_ids,
                (self.episode_length_buf > 0)
                & (self.reset_terminated | self.reset_time_outs)
                & ~(self.numerical_bad | self.shu.event.invalid_birth | self.shu.event.unknown_guide),
                self.reset_terminated,
                evaluation=self.cfg.evaluation,
                final_xy=self.robot.data.root_pos_w[:, :2],
                tracking_fraction=self.stair_tracking_sum / self.max_episode_length_s,
            )
            flat_ids = env_ids[self.terrain.terrain_types[env_ids] == 0]
            # The mixed generator's terrain_origins stay untouched; env_origins is the per-episode copy.
            self.terrain.env_origins[flat_ids] = self.replay_origins[flat_ids]
            self.stair_tracking_sum[env_ids] = 0
        super()._reset_idx(env_ids)
        n = len(env_ids)
        self.spawn_check_mask[env_ids] = True
        root = self.robot.data.default_root_state[env_ids].clone()
        root[:, :3] += self.terrain.env_origins[env_ids]
        q, qd = self.robot.data.default_joint_pos[env_ids].clone(), self.robot.data.default_joint_vel[env_ids].clone()
        self.fall_counter[env_ids] = 0
        self.policy_history.reset(env_ids)
        if self.shu is not None:
            self.shu.reset(env_ids, root, q, qd)
        else:
            self.commands.reset(env_ids)
            self._stage_command_tick = -1
        if self.jump is not None:
            self.jump.reset(env_ids)
            if self.training_jump_button is not None:
                # Synthetic pulse state belongs to the episode, unlike an operator's held button.
                self.jump.button_down[env_ids] = False
                self.training_jump_button.reset(env_ids)
        if t.task == "p3-tunnel":
            self._reset_tunnel(env_ids)
            p = t.stage["tunnel"]
            approach = uniform(p["approach_distance_range_m"], (n,), self.device)
            root[:, 0] = self.terrain.env_origins[env_ids, 0] + p["beam_offset_from_entrance_m"] - approach
            root[:, 1] = self.terrain.env_origins[env_ids, 1]
            yaw = uniform(p["initial_yaw_range_rad"], (n,), self.device)
            root[:, 3:7] = quat_from_euler_xyz(torch.zeros_like(yaw), torch.zeros_like(yaw), yaw)
        self.robot.write_root_pose_to_sim(root[:, :7], env_ids)
        self.robot.write_root_velocity_to_sim(root[:, 7:], env_ids)
        self.robot.write_joint_state_to_sim(q, qd, env_ids=env_ids)
        self.initial_position[env_ids] = root[:, :3]
        self.previous_position[env_ids] = root[:, :3]
        if self.mixed_diagnostics is not None:
            mix = self.mixed_curriculum
            cols = self.terrain.terrain_types[env_ids]
            route = torch.where(self.mixed_up_columns[cols], FORWARD_UP, FORWARD_DOWN)
            route = torch.where(mix.reverse_descent[env_ids], REVERSE_DOWN, route)
            route = torch.where(mix.traverse[env_ids], route, FREE)
            _, _, yaw = euler_xyz_from_quat(root[:, 3:7])
            self.mixed_diagnostics.reset(
                env_ids,
                route=route,
                with_lip=self.mixed_lip_columns[cols],
                oblique=self.shu.oblique_birth[env_ids],
                spawn_yaw_rad=yaw,
                row=self.terrain.terrain_levels[env_ids] if "stair_levels" in t.stage["terrain"] else None,
                origin_xy=self.terrain.env_origins[env_ids, :2],
                flat_replay=self.shu.flat_replay[env_ids],
                tick=self._sim_step_counter,
            )
        # Mixed P1 must issue fixed commands from the realized post-reset pose in observe_commands.
        if self.commands_fixed and self.mixed_curriculum is None:
            if self.jump is None:
                self.commands.value[env_ids] = self.fixed_command[0]
                self.commands.height[env_ids] = self.fixed_command[1]
            else:
                self.commands.target[env_ids] = self.fixed_command[0]
                self.commands.remaining[env_ids] = torch.inf
                self.commands.target_height[env_ids] = self.fixed_command[1]
                self.commands.height_remaining[env_ids] = torch.inf
                self.commands.height[env_ids] = self.fixed_command[1]
        for value in (
            self.airborne,
            self.air_enter,
            self.air_exit,
            self.air_elapsed,
            self.raw_action,
            self.previous_action,
            self.bad_action,
            self.contact_peaks,
            self.action_ticks,
        ):
            value[env_ids] = 0
        self.dynamics.reset(env_ids, q[:, self.joints], randomize=not self.cfg.evaluation)
        self._randomize_controls(env_ids)
        self.act_delay.reset(env_ids)
        first = perturb_sensors(self._sensors(), self.zero_bias, self.imu_bias, self.legs)[env_ids]
        self.delayed_sensor[env_ids] = first
        if self.cfg.evaluation:
            self.obs_delay.reset(env_ids)
        else:
            self.obs_delay.reset(env_ids, first)

    def _reset_tunnel(self, ids: torch.Tensor) -> None:
        p = self.training.stage["tunnel"]
        self.beam_top_z[ids] = p["beam_height_m"]
        pose = self.beam.data.default_root_state[ids, :7].clone()
        pose[:, :3] = self.terrain.env_origins[ids]
        pose[:, 0] += p["beam_offset_from_entrance_m"] + p["beam_length_m"] / 2
        pose[:, 2] += (self.beam_top_z[ids] + p["beam_bottom_m"]) / 2
        self.beam.write_root_pose_to_sim(pose, ids)

    def _tunnel_geometry(self) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        p = self.training.stage["tunnel"]
        data = self.robot.data
        bounds = collision_bounds_w(data.body_link_pos_w, data.body_link_quat_w, self.tunnel_collision_bounds)
        beam_start = self.terrain.env_origins.clone()
        beam_start[:, 0] += p["beam_offset_from_entrance_m"]
        return tunnel_geometry(bounds, beam_start, beam_start[:, 2] + self.beam_top_z, p)

    def _randomize_controls(self, ids: torch.Tensor) -> None:
        t, n, d = self.training, len(ids), self.device
        r = t.shared["randomization"]
        p1_controls = t.settings["control_randomization"] if self.shu is not None else None
        self.zero_bias[ids] = 0
        self.imu_bias[ids] = 0
        self.collision_remaining[ids] = 0
        self.collision_force[ids] = 0
        self.push_remaining[ids] = 0
        self.push_force[ids] = 0
        self.push_torque[ids] = 0
        if self.cfg.evaluation:
            if p1_controls is None:
                self.obs_delay.set_time_lag(t.settings["evaluation"]["observation_delay_steps"], ids)
            self.act_delay.set_time_lag(t.settings["evaluation"]["action_delay_steps"], ids)
            return
        lo, hi = r["observation_delay_steps"]
        self.obs_delay.time_lags[ids] = torch.randint(lo, hi + 1, (n, 18), device=d, dtype=torch.int32)
        lo, hi = (p1_controls if p1_controls is not None else r)["action_delay_steps"]
        self.act_delay.set_time_lag(torch.randint(lo, hi + 1, (n,), device=d, dtype=torch.int32), ids)
        self.zero_bias[ids] = uniform(r["joint_zero_bias_rad"], (n, 4), d)
        self.imu_bias[ids] = uniform(r["imu_roll_pitch_bias_rad"], (n, 2), d)
        if self.shu is not None:
            self.collision_timer[ids] = uniform(t.settings["disturbance"]["collision_interval_s"], (n,), d)
            self.push_timer[ids] = uniform(r["push_interval_s"], (n,), d)
            if self.map_wrench_timer is not None:
                self.map_wrench_timer[ids] = uniform(r["push_interval_s"], (n,), d)
        elif self._spin_push_enabled:
            self.push_timer[ids] = uniform(r["push_interval_s"], (n,), d)
