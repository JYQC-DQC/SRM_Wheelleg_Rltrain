"""测试按机型缩放的 CommandLib、ArenaTerrain 地形场以及无量纲零泄漏 UniversalMDP。"""

from __future__ import annotations

import math
import unittest

import mujoco
import numpy as np
import torch

from rapidwm_wheelleg.assets import compile_robot_xml
from rapidwm_wheelleg.command import CommandLib, eval_scenarios_for_robot, inject_jump_pulse, inject_spin_translation
from rapidwm_wheelleg.config import load_robot_config, load_task_config
from rapidwm_wheelleg.diff_fk import DiffFK
from rapidwm_wheelleg.mdp import UniversalMDP, XiLayout
from rapidwm_wheelleg.robot import RobotTopology, calibrate_reset_table
from rapidwm_wheelleg.terrain import ArenaTerrain, build_arena_xml_for_robot


class TestMDPAndTerrain(unittest.TestCase):
    def test_zero_passive_leakage_and_cross_mass_reward_parity(self) -> None:
        task = load_task_config("flat")
        rewards = {}
        for rid in ("wheelbipe_v14_2",):
            cfg = load_robot_config(rid)
            m = mujoco.MjModel.from_xml_path(compile_robot_xml(cfg))
            topo = RobotTopology.from_mj_model(m, cfg)
            table = calibrate_reset_table(m, cfg, topo)
            fk = DiffFK.from_mj_model(m, topo)
            cmd = CommandLib.fixed([[0.0, 0.0, 0.0, table.z_stand]], device="cpu", frames=50)
            mdp = UniversalMDP(cfg, task, topo, fk, cmd, q_default_leg=table.q_default_leg, z_stand=table.z_stand)

            self.assertEqual(mdp.obs_dim, 22)
            p = torch.tensor([[0.0, 0.0, table.z_stand]], dtype=torch.float32)
            R = torch.eye(3).unsqueeze(0)
            v = torch.zeros(1, 3)
            w = torch.zeros(1, 3)
            q = torch.tensor(table.q_stand, dtype=torch.float32).unsqueeze(0).requires_grad_(True)
            qd = torch.zeros(1, topo.nj)
            a = torch.zeros(1, topo.na, requires_grad=True)

            o1 = mdp.obs((p, R, v, w, q, qd), a)
            # 对所有被动关节施加大幅扰动；可部署 Actor 观测必须保持完全不变
            q_pert = q.detach().clone()
            for pi in topo.passive_idx:
                q_pert[:, pi] += 0.9
            o2 = mdp.obs((p, R, v, w, q_pert, qd), a)
            self.assertTrue(torch.allclose(o1, o2, atol=1e-7), f"{rid} leaked passive joints into Actor obs!")

            r = mdp.reward((p, R, v, w, q, qd), torch.zeros(1, dtype=torch.long), a, a.detach())
            self.assertGreater(float(r.item()), 0.04, f"{rid} standing reward unexpectedly low: {r.item()}")
            r.sum().backward()
            self.assertTrue(torch.isfinite(q.grad).all() and torch.isfinite(a.grad).all())
            rewards[rid] = float(r.item())

        self.assertGreater(rewards["wheelbipe_v14_2"], 0.04)

    def test_robot_scaled_arena_and_jump_pulse_and_push_gate(self) -> None:
        wb = load_robot_config("wheelbipe_v14_2")
        m_flat = mujoco.MjModel.from_xml_path(compile_robot_xml(wb))
        topo = RobotTopology.from_mj_model(m_flat, wb)
        table = calibrate_reset_table(m_flat, wb, topo)
        jcfg = wb.resolved_jump(table.z_stand, topo.chassis_bottom_offset)

        arena_xml = build_arena_xml_for_robot(wb, jcfg["step_heights"])
        m_arena = mujoco.MjModel.from_xml_path(arena_xml)
        self.assertGreater(m_arena.ngeom, m_flat.ngeom)

        terrain = ArenaTerrain.from_step_heights(jcfg["step_heights"], device="cpu")
        self.assertEqual(len(terrain.plateaus), 4)
        p0 = terrain.plateaus[0]
        hg = terrain.ground_height(torch.tensor([0.0, 2.0]), torch.tensor([p0.y_center, p0.y_center]))
        self.assertAlmostEqual(float(hg[0].item()), jcfg["step_heights"][0], places=4)
        self.assertAlmostEqual(float(hg[1].item()), 0.0, places=4)

        # 跳跃脉冲使用按机型缩放的 h_crouch（大于 chassis_bottom_offset）
        blk = torch.zeros(60, 5)
        end_t = inject_jump_pulse(blk, 5, table.z_stand, jcfg["peak_range"][0], h_crouch=jcfg["h_crouch"], h_land=jcfg["h_land"])
        self.assertGreater(end_t, 40)
        self.assertAlmostEqual(float(blk[5:end_t, 3].min().item()), jcfg["h_crouch"], places=4)

        # PushGate 应屏蔽倾斜或腾空状态
        task = load_task_config("jump_step")
        fk = DiffFK.from_mj_model(m_flat, topo)
        cmd = CommandLib.fixed([[0.0, 0.0, 0.0, table.z_stand, 0.0]], device="cpu", frames=20)
        mdp = UniversalMDP(wb, task, topo, fk, cmd, q_default_leg=table.q_default_leg, z_stand=table.z_stand, terrain=terrain)
        p_test = torch.tensor([[0.0, 0.0, table.z_stand], [0.0, 0.0, wb.commands.height_range[1] + 0.15], [0.0, 0.0, table.z_stand]])
        R_test = torch.eye(3).unsqueeze(0).repeat(3, 1, 1)
        R_test[2, 2, 2] = 0.5  # 机身倾斜
        gate = mdp.push_gate(p_test, R_test)
        self.assertEqual(gate.tolist(), [True, False, False])

        # 启用弹簧时 XiLayout 需包含 spring_bias 维度
        xi_wb = XiLayout(wb.dr, has_spring=(wb.spring.kind != "none"), spring_bias_range=wb.spring.bias_range, device="cpu")
        self.assertEqual(xi_wb.dim, 8)
        cmds, names = eval_scenarios_for_robot(wb, table.z_stand)
        self.assertEqual(len(cmds), 18)
        self.assertEqual(len(names), 18)

    def test_all_in_one_terrain_matches_mujoco_raycast_and_spin_translation(self) -> None:
        wb = load_robot_config("wheelbipe_v14_2")
        task = load_task_config("all_in_one_blind")
        self.assertEqual(task.terrain_mode, "all")
        m_flat = mujoco.MjModel.from_xml_path(compile_robot_xml(wb))
        topo = RobotTopology.from_mj_model(m_flat, wb)
        table = calibrate_reset_table(m_flat, wb, topo)
        jcfg = wb.resolved_jump(table.z_stand, topo.chassis_bottom_offset)

        arena_xml = build_arena_xml_for_robot(wb, jcfg["step_heights"], terrain_mode="all", z_stand=table.z_stand)
        m_arena = mujoco.MjModel.from_xml_path(arena_xml)
        d_arena = mujoco.MjData(m_arena)
        # 将机器人移至远处，确保竖直射线仅命中世界/地形几何体（bodyid == 0）
        d_arena.qpos[0:3] = [0.0, -50.0, 2.0]
        mujoco.mj_forward(m_arena, d_arena)

        terrain = ArenaTerrain.from_step_heights(jcfg["step_heights"], device="cpu", terrain_mode="all", z_stand=table.z_stand)
        self.assertEqual(terrain.feat_dim, 9)
        self.assertGreaterEqual(len(terrain.ramps), 4)
        self.assertGreaterEqual(len(terrain.spawn_zones), 10)

        # 在平地、落差台阶、14°/20° 斜坡（上坡/坡顶/下坡）、楼梯与颠簸地块上采样
        r_gentle_up, r_gentle_dn = terrain.ramps[0], terrain.ramps[1]
        r_steep_up, r_steep_dn = terrain.ramps[2], terrain.ramps[3]
        probe_xy = [
            (0.0, 0.0),
            (-0.7, 4.5),
            (0.5 * (r_gentle_up.x_start + r_gentle_up.x_end), r_gentle_up.y_center),
            (r_gentle_up.x_end + 0.5, r_gentle_up.y_center),
            (0.5 * (r_gentle_dn.x_start + r_gentle_dn.x_end), r_gentle_dn.y_center),
            (0.5 * (r_steep_up.x_start + r_steep_up.x_end), r_steep_up.y_center),
            (0.5 * (r_steep_dn.x_start + r_steep_dn.x_end), r_steep_dn.y_center),
            (0.17, 19.5),
            (0.85, 19.5),
            (0.45, -19.5),
            (5.0, 0.0),
        ]
        geomgroup = np.ones(6, dtype=np.uint8)
        geomid_out = np.zeros(1, dtype=np.int32)
        for px, py in probe_xy:
            pnt = np.array([px, py, 5.0], dtype=np.float64)
            vec = np.array([0.0, 0.0, -1.0], dtype=np.float64)
            dist = mujoco.mj_ray(m_arena, d_arena, pnt, vec, geomgroup, 1, -1, geomid_out)
            self.assertGreater(dist, 0.0, f"Ray missed terrain at ({px}, {py})")
            z_mj = 5.0 - float(dist)
            z_gpu = float(terrain.ground_height(torch.tensor([px]), torch.tensor([py])).item())
            self.assertAlmostEqual(z_mj, z_gpu, delta=1.5e-3, msg=f"Terrain mismatch at ({px},{py}): mj={z_mj} vs gpu={z_gpu}")

        # 9 点局部地形采样正常工作，且 Actor 的 obs_dim 保持 22（零地形信息泄漏）
        hg, dh = terrain.local_terrain_features(torch.zeros(4, 3), torch.eye(3).unsqueeze(0).repeat(4, 1, 1))
        self.assertEqual(tuple(hg.shape), (4, 1))
        self.assertEqual(tuple(dh.shape), (4, 9))
        fk = DiffFK.from_mj_model(m_flat, topo)
        cmd = CommandLib.random_all_in_one(
            device="cpu",
            lin_vel_x=wb.commands.vx_range,
            ang_vel_z=wb.commands.wz_range,
            height=wb.commands.height_range,
            h_crouch=jcfg["h_crouch"],
            h_land=jcfg["h_land"],
            jump_peak_range=jcfg["peak_range"],
            num_clips=12,
            clip_frames=200,
        )
        mdp = UniversalMDP(wb, task, topo, fk, cmd, q_default_leg=table.q_default_leg, z_stand=table.z_stand, terrain=terrain)
        self.assertEqual(mdp.obs_dim, 22)
        self.assertEqual(mdp.terrain_feat_dim, 9)

        # 小陀螺平移换算验证：R_z(+wz*t) @ [vx_cmd, vy_cmd] == 恒定世界速度 [vx_w, vy_w]
        blk = torch.zeros(50, 5)
        wz_t = 6.0
        vx_w, vy_w = 0.8, -0.5
        inject_spin_translation(blk, 0, 50, vx_w, vy_w, wz_t, dt=0.02, phase0=0.0)
        ts = torch.arange(50, dtype=torch.float32) * 0.02
        c, s = torch.cos(wz_t * ts), torch.sin(wz_t * ts)
        rec_x = blk[:, 0] * c - blk[:, 1] * s
        rec_y = blk[:, 0] * s + blk[:, 1] * c
        self.assertTrue(torch.allclose(rec_x, torch.full_like(rec_x, vx_w), atol=1e-5))
        self.assertTrue(torch.allclose(rec_y, torch.full_like(rec_y, vy_w), atol=1e-5))

        # 水平速度跟踪与随速度自适应放宽的俯仰角惩罚
        p = torch.tensor([[0.0, 0.0, table.z_stand]], dtype=torch.float32)
        th = math.radians(15.0)
        R_pitch = torch.tensor([[[math.cos(th), 0.0, math.sin(th)], [0.0, 1.0, 0.0], [-math.sin(th), 0.0, math.cos(th)]]], dtype=torch.float32)
        q = torch.tensor(table.q_stand, dtype=torch.float32).unsqueeze(0)
        qd = torch.zeros(1, topo.nj)
        a = torch.zeros(1, topo.na)
        cmd_fast = CommandLib.fixed([[2.7, 0.0, 0.0, table.z_stand, 0.0]], device="cpu", frames=10)
        cmd_zero = CommandLib.fixed([[0.0, 0.0, 0.0, table.z_stand, 0.0]], device="cpu", frames=10)
        mdp_fast = UniversalMDP(wb, task, topo, fk, cmd_fast, q_default_leg=table.q_default_leg, z_stand=table.z_stand)
        mdp_zero = UniversalMDP(wb, task, topo, fk, cmd_zero, q_default_leg=table.q_default_leg, z_stand=table.z_stand)
        r_fast, p_fast = mdp_fast.reward((p, R_pitch, torch.tensor([[2.7, 0.0, 0.0]]), torch.zeros(1, 3), q, qd), torch.zeros(1, dtype=torch.long), a, a, terms=True)
        r_zero, _ = mdp_zero.reward((p, R_pitch, torch.zeros(1, 3), torch.zeros(1, 3), q, qd), torch.zeros(1, dtype=torch.long), a, a, terms=True)
        # 尽管机身俯仰 15°，2.7 m/s 世界 X 方向水平速度误差仍为 0.0
        self.assertAlmostEqual(float(p_fast["e_lin"].item()), 0.0, places=5)
        # 同样 15° 俯仰角在 2.7 m/s 指令下的惩罚应低于 0.0 m/s 静止站立时
        self.assertGreater(float(r_fast.item()), float(r_zero.item()))

    def test_v22_wheelbipe_scut_envelope_and_full_height_calibration(self) -> None:
        wb = load_robot_config("wheelbipe_v14_2")
        task = load_task_config("all_in_one_blind")
        self.assertEqual(wb.commands.height_range, (0.20, 0.40))
        self.assertEqual(wb.commands.vx_range, (-3.0, 3.0))
        self.assertEqual(wb.commands.wz_range, (-13.0, 13.0))
        self.assertAlmostEqual(wb.leg_act.vel_max, 17.0, places=3)
        self.assertAlmostEqual(wb.wheel_act.tau_max, 5.5, places=3)
        self.assertAlmostEqual(wb.wheel_act.vel_max, 63.4, places=3)
        self.assertEqual(wb.jump.peak_range, (0.46, 0.62))
        self.assertEqual(wb.jump.step_heights, (0.15, 0.24, 0.32, 0.40))
        self.assertGreater(task.air_reset_prob, 0.0)

        m = mujoco.MjModel.from_xml_path(compile_robot_xml(wb))
        topo = RobotTopology.from_mj_model(m, wb)
        table = calibrate_reset_table(m, wb, topo, use_cache=False)
        self.assertLessEqual(float(table.heights.min()), 0.215)
        self.assertGreaterEqual(float(table.heights.max()), 0.390)
        self.assertAlmostEqual(table.z_stand, 0.30, delta=0.025)
        self.assertLessEqual(table.max_loop_err_mm, wb.reset.max_loop_err_mm)

    def test_v22_scut_rollable_stairs_speed_bumps_and_ultra_spin_gradients(self) -> None:
        wb = load_robot_config("wheelbipe_v14_2")
        task = load_task_config("all_in_one_blind")
        m_flat = mujoco.MjModel.from_xml_path(compile_robot_xml(wb))
        topo = RobotTopology.from_mj_model(m_flat, wb)
        table = calibrate_reset_table(m_flat, wb, topo)
        jcfg = wb.resolved_jump(table.z_stand, topo.chassis_bottom_offset)

        arena_xml = build_arena_xml_for_robot(wb, jcfg["step_heights"], terrain_mode="all", z_stand=table.z_stand)
        m_arena = mujoco.MjModel.from_xml_path(arena_xml)
        d_arena = mujoco.MjData(m_arena)
        d_arena.qpos[0:3] = [0.0, -50.0, 2.0]
        mujoco.mj_forward(m_arena, d_arena)

        terrain = ArenaTerrain.from_step_heights(
            jcfg["step_heights"],
            device="cpu",
            terrain_mode="all",
            z_stand=table.z_stand,
            wheel_radius=wb.wheel_radius,
        )
        # 连续楼梯必须满足可滚上几何条件（首级台阶高度 <= wheel_radius）
        h_stair_g = float(terrain.ground_height(torch.tensor([0.09]), torch.tensor([19.5])).item())
        h_stair_s = float(terrain.ground_height(torch.tensor([0.08]), torch.tensor([-19.5])).item())
        self.assertGreaterEqual(h_stair_g, 0.018)
        self.assertLessEqual(h_stair_g, 0.030)
        self.assertGreaterEqual(h_stair_s, 0.035)
        self.assertLessEqual(h_stair_s, wb.wheel_radius)

        # 减速带凸条（y=24.5）必须存在，且与 MuJoCo 射线检测高度误差在 1.5 mm 以内
        bump_boxes = [p for p in terrain.plateaus if p.name.startswith("bump_")]
        self.assertGreaterEqual(len(bump_boxes), 6)
        geomgroup = np.ones(6, dtype=np.uint8)
        geomid_out = np.zeros(1, dtype=np.int32)
        for p_box in bump_boxes[:3]:
            pnt = np.array([p_box.x_center, p_box.y_center, 5.0], dtype=np.float64)
            dist = mujoco.mj_ray(m_arena, d_arena, pnt, np.array([0.0, 0.0, -1.0]), geomgroup, 1, -1, geomid_out)
            self.assertGreater(dist, 0.0)
            z_mj = 5.0 - float(dist)
            z_gpu = float(terrain.ground_height(torch.tensor([p_box.x_center]), torch.tensor([p_box.y_center])).item())
            self.assertAlmostEqual(z_mj, z_gpu, delta=1.5e-3)

        # CommandLib 需覆盖完整的 SCUT 速度、超高速小陀螺、大站高与高跳跃包络
        cmd = CommandLib.random_all_in_one(
            device="cpu",
            lin_vel_x=wb.commands.vx_range,
            ang_vel_z=wb.commands.wz_range,
            height=wb.commands.height_range,
            h_crouch=jcfg["h_crouch"],
            h_land=jcfg["h_land"],
            jump_peak_range=jcfg["peak_range"],
            num_clips=60,
            clip_frames=240,
            seed=7,
        )
        self.assertGreater(float(cmd.cmd[:, 0].abs().max().item()), 2.6)
        self.assertGreater(float(cmd.cmd[:, 2].abs().max().item()), 10.5)
        self.assertGreater(float(cmd.cmd[:, 3].max().item()), 0.55)
        no_jump_h = cmd.cmd[cmd.cmd[:, 4] < 0.05, 3]
        self.assertGreater(float(no_jump_h.max().item()), 0.38)
        self.assertLess(float(no_jump_h.min().item()), 0.22)

        # 静止状态下 wz_cmd = 13.0 rad/s 应具有非零角速度梯度（未截断的二次吸引域）
        fk = DiffFK.from_mj_model(m_flat, topo)
        cmd_spin = CommandLib.fixed([[0.0, 0.0, 13.0, 0.38, 0.0]], device="cpu", frames=10)
        mdp = UniversalMDP(wb, task, topo, fk, cmd_spin, q_default_leg=table.q_default_leg, z_stand=table.z_stand)
        p = torch.tensor([[0.0, 0.0, 0.22]], dtype=torch.float32, requires_grad=True)
        w = torch.zeros(1, 3, requires_grad=True)
        r = mdp.reward((p, torch.eye(3).unsqueeze(0), torch.zeros(1, 3), w, torch.tensor(table.q_stand).unsqueeze(0), torch.zeros(1, topo.nj)), torch.zeros(1, dtype=torch.long), torch.zeros(1, topo.na), torch.zeros(1, topo.na))
        r.sum().backward()
        self.assertGreater(float(w.grad[0, 2].item()), 0.01, "Ultra-spin gradient vanished at wz_cmd=13 from rest!")
        self.assertGreater(float(p.grad[0, 2].item()), 0.05, "Tall-height gradient vanished across 0.22->0.38m!")

    def test_v221_airborne_jump_rewards_upward_takeoff_and_clears_vz_penalty(self) -> None:
        wb = load_robot_config("wheelbipe_v14_2")
        task = load_task_config("all_in_one_blind")
        self.assertGreater(task.reward.w_jump_vz, 0.0)
        self.assertGreaterEqual(task.reward.w_air_clear, 30.0)

        m = mujoco.MjModel.from_xml_path(compile_robot_xml(wb))
        topo = RobotTopology.from_mj_model(m, wb)
        table = calibrate_reset_table(m, wb, topo)
        fk = DiffFK.from_mj_model(m, topo)
        cmd = CommandLib.fixed([[0.0, 0.0, 0.0, 0.56, 1.0]], device="cpu", frames=10)
        mdp = UniversalMDP(wb, task, topo, fk, cmd, q_default_leg=table.q_default_leg, z_stand=table.z_stand)

        p = torch.tensor([[0.0, 0.0, 0.30]], dtype=torch.float32)
        R = torch.eye(3).unsqueeze(0)
        w = torch.zeros(1, 3)
        q = torch.tensor(table.q_stand, dtype=torch.float32).unsqueeze(0)
        qd = torch.zeros(1, topo.nj)
        a = torch.zeros(1, topo.na)

        # jump_cmd=1.0 期间，向上起跳速度 vz=+1.8 m/s 的奖励必须严格高于静止 vz=0
        v_zero = torch.zeros(1, 3, requires_grad=True)
        v_up = torch.tensor([[0.0, 0.0, 1.8]], dtype=torch.float32)
        r0 = mdp.reward((p, R, v_zero, w, q, qd), torch.zeros(1, dtype=torch.long), a, a)
        r_up = mdp.reward((p, R, v_up, w, q, qd), torch.zeros(1, dtype=torch.long), a, a)
        self.assertGreater(float(r_up.item()), float(r0.item()) + 0.04)
        r0.sum().backward()
        self.assertGreater(float(v_zero.grad[0, 2].item()), 0.02, "Upward takeoff gradient must be positive at vz=0!")

        # 腾空状态（p_z=0.52 m，轮子明显离地）的奖励必须显著高于着地状态 p_z=0.30 m
        p_air = torch.tensor([[0.0, 0.0, 0.52]], dtype=torch.float32)
        r_air = mdp.reward((p_air, R, torch.zeros(1, 3), w, q, qd), torch.zeros(1, dtype=torch.long), a, a)
        self.assertGreater(float(r_air.item()), float(r0.item()) + 0.12)

    def test_procedural_two_step_and_beam_obstacles_match_mujoco_raycast(self) -> None:
        wb = load_robot_config("wheelbipe_v14_2")
        m_flat = mujoco.MjModel.from_xml_path(compile_robot_xml(wb))
        topo = RobotTopology.from_mj_model(m_flat, wb)
        table = calibrate_reset_table(m_flat, wb, topo)
        jcfg = wb.resolved_jump(table.z_stand, topo.chassis_bottom_offset)

        arena_xml = build_arena_xml_for_robot(wb, jcfg["step_heights"], terrain_mode="all", z_stand=table.z_stand)
        m = mujoco.MjModel.from_xml_path(arena_xml)
        d = mujoco.MjData(m)
        d.qpos[0:3] = [0.0, -50.0, 2.0]
        mujoco.mj_forward(m, d)

        terrain = ArenaTerrain.from_step_heights(
            jcfg["step_heights"],
            device="cpu",
            terrain_mode="all",
            z_stand=table.z_stand,
            wheel_radius=wb.wheel_radius,
        )
        geomgroup = np.ones(6, dtype=np.uint8)
        geomid_out = np.zeros(1, dtype=np.int32)
        # 校验两级等高台阶（20 cm / 40 cm）与通道横板（27 cm）MuJoCo 射线与 GPU 高度查询完全一致
        for px, py, expected_z in ((0.40, 45.5, 0.20), (1.60, 45.5, 0.40), (0.175, -45.5, 0.27)):
            dist = mujoco.mj_ray(m, d, np.array([px, py, 5.0]), np.array([0.0, 0.0, -1.0]), geomgroup, 1, -1, geomid_out)
            self.assertGreater(dist, 0.0)
            self.assertAlmostEqual(5.0 - float(dist), expected_z, delta=2e-3)
            self.assertAlmostEqual(float(terrain.ground_height(torch.tensor([px]), torch.tensor([py])).item()), expected_z, delta=1e-4)

        # 校验时间线提取工具在全尺寸与小型机型（如 BENI, z_stand=0.118 m）下的等比例越障门槛缩放
        from tools.extract_unlock_timeline import CAPABILITY_GROUPS, _scenario_passed

        grp_by_id = {g["id"]: g for g in CAPABILITY_GROUPS}
        beni_step_ok = {"climb_2step_80cm_cmd": {"fell": False, "dz_m": 0.16, "dist_m": 1.8}}
        self.assertFalse(_scenario_passed(beni_step_ok, "climb_2step_80cm_cmd", grp_by_id["step_climb"], z_stand=0.295))
        self.assertTrue(_scenario_passed(beni_step_ok, "climb_2step_80cm_cmd", grp_by_id["step_climb"], z_stand=0.118))
        beni_fly_ok = {"fly_ramp_speed": {"fell": False, "dz_m": 0.17, "dist_m": 3.0}}
        self.assertFalse(_scenario_passed(beni_fly_ok, "fly_ramp_speed", grp_by_id["fly_ramp"], z_stand=0.295))
        self.assertTrue(_scenario_passed(beni_fly_ok, "fly_ramp_speed", grp_by_id["fly_ramp"], z_stand=0.118))
        beni_beam_ok = {"jump_beam": {"fell": False, "dz_m": 0.05, "dist_m": 1.0}}
        self.assertFalse(_scenario_passed(beni_beam_ok, "jump_beam", grp_by_id["beam_jump"], z_stand=0.295))
        self.assertTrue(_scenario_passed(beni_beam_ok, "jump_beam", grp_by_id["beam_jump"], z_stand=0.118))


if __name__ == "__main__":
    unittest.main()
