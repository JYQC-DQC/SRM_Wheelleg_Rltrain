"""测试 PMSM 限幅控制、PushGate、非轮部触地终止、CPU 仿真环境以及 Warp API 适配。"""

from __future__ import annotations

import unittest

import mujoco
import torch

from rapidwm_wheelleg.assets import compile_robot_xml
from rapidwm_wheelleg.command import CommandLib
from rapidwm_wheelleg.config import load_robot_config, load_task_config
from rapidwm_wheelleg.diff_fk import DiffFK
from rapidwm_wheelleg.env_cpu import CpuWheelEnv
from rapidwm_wheelleg.env_warp import _make_mjw_data, _silence_mjw_overflow_warnings
from rapidwm_wheelleg.mdp import UniversalMDP
from rapidwm_wheelleg.robot import RobotTopology, calibrate_reset_table
from rapidwm_wheelleg.sim_base import apply_pmsm_clip_ctrl


class TestSimParity(unittest.TestCase):
    def test_pmsm_clip_respects_back_emf_envelope_and_q_default(self) -> None:
        a_exec = torch.tensor([[0.0, 0.0, 0.0, 0.0, 1.5, -1.5]])
        q_act = torch.tensor([[0.3, -0.3, 0.3, -0.3, 0.0, 0.0]])
        qd_act = torch.tensor([[0.0, 0.0, 0.0, 0.0, 25.0, -25.0]])
        q_def = torch.tensor([[0.3, -0.3, 0.3, -0.3, 0.0, 0.0]])
        ctrl = apply_pmsm_clip_ctrl(
            a_exec=a_exec,
            q_act=q_act,
            qd_act=qd_act,
            q_default=q_def,
            kp_eff=torch.tensor([[20.0, 20.0, 20.0, 20.0, 0.0, 0.0]]),
            kd_eff=torch.tensor([[0.8, 0.8, 0.8, 0.8, 0.0, 0.0]]),
            kv_eff=torch.tensor([[0.0, 0.0, 0.0, 0.0, 0.35, 0.35]]),
            tau_max=torch.full((1, 6), 7.0),
            inv_wmax=torch.full((1, 6), 1.0 / 25.0),
            wheel_mask=torch.tensor([[False, False, False, False, True, True]]),
            action_scale=torch.tensor([[0.55, 0.55, 0.55, 0.55, 22.0, 22.0]]),
            vel_max=torch.full((1, 6), 25.0),
            motor_knee=0.70,
            pmsm_clip=True,
        )
        # 零腿部动作应精确跟踪 q_default
        self.assertTrue(torch.allclose(ctrl[0, :4], q_def[0, :4], atol=1e-5))
        # 当角速度 w = +w_max (+25) 时，正向轮毂加速力矩截断为 0，故 u_vel <= qd_act (+25)
        self.assertLessEqual(float(ctrl[0, 4].item()), 25.0 + 1e-4)
        self.assertGreaterEqual(float(ctrl[0, 5].item()), -25.0 - 1e-4)

    def test_cpu_env_runs_cleanly_on_wheelbipe_with_masked_reset(self) -> None:
        task = load_task_config("flat")
        for rid in ("wheelbipe_v14_2",):
            cfg = load_robot_config(rid)
            xml = compile_robot_xml(cfg)
            m = mujoco.MjModel.from_xml_path(xml)
            topo = RobotTopology.from_mj_model(m, cfg)
            table = calibrate_reset_table(m, cfg, topo)
            fk = DiffFK.from_mj_model(m, topo)
            cmd = CommandLib.fixed([[0.0, 0.0, 0.0, table.z_stand]], device="cpu", frames=100)
            mdp = UniversalMDP(cfg, task, topo, fk, cmd, q_default_leg=table.q_default_leg, z_stand=table.z_stand)

            env = CpuWheelEnv(
                num_envs=2,
                robot_cfg=cfg,
                xml_path=xml,
                topo=topo,
                reset_table=table,
                cmd=cmd,
                mdp=mdp,
                device="cpu",
                eval_mode=False,
                randomize=True,
                seed=3,
            )
            obs0 = env.observe(add_noise=False)
            self.assertEqual(tuple(obs0.shape), (2, mdp.obs_dim))
            self.assertTrue(torch.isfinite(obs0).all())

            # 在零动作、域随机化（DR）与 PushGate 启用条件下步进 5 个控制周期
            for _ in range(5):
                out = env.step(torch.zeros(2, topo.na))
                self.assertTrue(torch.isfinite(out["s1"]).all())
                self.assertTrue(torch.isfinite(out["r"]).all())

            # 在环境 0 中强制将车体压至地面，验证非轮部触地终止条件触发
            env.datas[0].qpos[2] = 0.020
            mujoco.mj_forward(env.models[0], env.datas[0])
            out_hit = env.step_core(torch.zeros(2, topo.na))
            self.assertTrue(bool(out_hit["contact_hit"][0].item()), f"{rid} failed to detect floor contact hit")
            self.assertTrue(bool(out_hit["term"][0].item()))

    def test_mjw_make_data_signature_adaptation(self) -> None:
        seen = {}

        class _FakeNew:
            @staticmethod
            def make_data(model, nworld=1, nconmax=1, njmax=1):
                seen["new"] = (nworld, nconmax, njmax)
                return "ok_new"

        class _FakeOld:
            @staticmethod
            def make_data(model, nworld=1, naconmax=1, njmax=1):
                seen["old"] = (nworld, naconmax, njmax)
                return "ok_old"

        self.assertEqual(_make_mjw_data(_FakeNew(), None, nworld=4096, ncon_per_world=40, njmax=160), "ok_new")
        self.assertEqual(seen["new"], (4096, 40, 160))
        self.assertEqual(_make_mjw_data(_FakeOld(), None, nworld=4096, ncon_per_world=40, njmax=160), "ok_old")
        self.assertEqual(seen["old"], (4096, 4096 * 40, 160))

    def test_mjw_silence_overflow_warnings_compat(self) -> None:
        class _NewOpt:
            warn_overflow = 8191

        class _NewModel:
            opt = _NewOpt()

        class _OldOpt:
            pass

        class _OldModel:
            opt = _OldOpt()

        wm_new = _NewModel()
        _silence_mjw_overflow_warnings(wm_new)
        self.assertEqual(wm_new.opt.warn_overflow, 0)

        wm_old = _OldModel()
        _silence_mjw_overflow_warnings(wm_old)
        self.assertFalse(hasattr(wm_old.opt, "warn_overflow"))

    def test_arena_monitor_geom_ids_never_collide_with_terrain_geoms(self) -> None:
        from rapidwm_wheelleg.terrain import ArenaTerrain, build_arena_xml_for_robot

        cfg = load_robot_config("wheelbipe_v14_2")
        task = load_task_config("all_in_one_blind")
        m_flat = mujoco.MjModel.from_xml_path(compile_robot_xml(cfg))
        topo = RobotTopology.from_mj_model(m_flat, cfg)
        table = calibrate_reset_table(m_flat, cfg, topo)
        jcfg = cfg.resolved_jump(table.z_stand, topo.chassis_bottom_offset)
        arena_xml = build_arena_xml_for_robot(cfg, jcfg["step_heights"], terrain_mode="all", z_stand=table.z_stand)
        terrain = ArenaTerrain.from_step_heights(jcfg["step_heights"], device="cpu", terrain_mode="all", z_stand=table.z_stand)
        cmd = CommandLib.fixed([[0.0, 0.0, 0.0, table.z_stand, 0.0]], device="cpu", frames=20)
        fk = DiffFK.from_mj_model(m_flat, topo)
        mdp = UniversalMDP(cfg, task, topo, fk, cmd, q_default_leg=table.q_default_leg, z_stand=table.z_stand, terrain=terrain)
        env = CpuWheelEnv(
            num_envs=1,
            robot_cfg=cfg,
            xml_path=arena_xml,
            topo=topo,
            reset_table=table,
            cmd=cmd,
            mdp=mdp,
            eval_mode=True,
            randomize=False,
            terrain=terrain,
            eval_spawns=[(-0.1, 4.5, 0.0)],  # 直接生成在 step_12cm 台阶平台上
        )
        # monitor_geom_ids 中绝不能包含任何 worldbody 地形几何体
        for gid in env.monitor_geom_ids:
            self.assertNotEqual(int(env.base_m.geom_bodyid[gid]), 0)
        out = env.step(torch.zeros(1, topo.na))
        self.assertFalse(bool(out["contact_hit"][0].item()), "Wheel contact on step plateau falsely triggered contact_hit!")

    def test_air_reset_spawns_above_ground_branchlessly_and_disabled_in_eval(self) -> None:
        cfg = load_robot_config("wheelbipe_v14_2")
        task = load_task_config("all_in_one_blind")
        xml = compile_robot_xml(cfg)
        m = mujoco.MjModel.from_xml_path(xml)
        topo = RobotTopology.from_mj_model(m, cfg)
        table = calibrate_reset_table(m, cfg, topo)
        cmd = CommandLib.fixed([[0.0, 0.0, 0.0, table.z_stand, 0.0]], device="cpu", frames=30)
        fk = DiffFK.from_mj_model(m, topo)
        mdp = UniversalMDP(cfg, task, topo, fk, cmd, q_default_leg=table.q_default_leg, z_stand=table.z_stand)

        env_train = CpuWheelEnv(
            num_envs=4,
            robot_cfg=cfg,
            xml_path=xml,
            topo=topo,
            reset_table=table,
            cmd=cmd,
            mdp=mdp,
            device="cpu",
            eval_mode=False,
            randomize=True,
            air_reset_prob=1.0,
            air_reset_height=(0.20, 0.35),
        )
        z_air = env_train.state()[0][:, 2]
        self.assertTrue(bool((z_air >= float(table.heights.min()) + 0.19).all().item()), f"Expected airborne spawn, got z={z_air}")

        env_eval = CpuWheelEnv(
            num_envs=2,
            robot_cfg=cfg,
            xml_path=xml,
            topo=topo,
            reset_table=table,
            cmd=cmd,
            mdp=mdp,
            device="cpu",
            eval_mode=True,
            randomize=False,
            air_reset_prob=1.0,
            air_reset_height=(0.20, 0.35),
        )
        z_eval = env_eval.state()[0][:, 2]
        self.assertTrue(torch.allclose(z_eval, torch.full_like(z_eval, table.z_stand), atol=1e-3))

    def test_gamepad_trigger_mode_and_zikway_xinput_axis_resolution(self) -> None:
        from rapidwm_wheelleg.gamepad import StickReading, TeleopConfig, TeleopMapper, resolve_stick_axes, resolve_trigger_axes

        # Zikway HID 手柄轴映射：[ABS_X=0, ABS_Y=1, ABS_Z=2, ABS_RZ=5, ABS_GAS=9, ABS_BRAKE=10, ...]
        zik_map = [0, 1, 2, 5, 9, 10, 16, 17]
        self.assertEqual(resolve_stick_axes(zik_map, 8), (0, 1, 2, 3))
        self.assertEqual(resolve_trigger_axes(zik_map, 8), (5, 4))  # 扳机轴映射（LT=5, RT=4）

        # 标准 Xbox XInput 手柄轴映射：[ABS_X=0, ABS_Y=1, ABS_Z=2(LT), ABS_RX=3, ABS_RY=4, ABS_RZ=5(RT)]
        x_map = [0, 1, 2, 3, 4, 5]
        self.assertEqual(resolve_stick_axes(x_map, 6), (0, 1, 3, 4))
        self.assertEqual(resolve_trigger_axes(x_map, 6), (2, 5))

        mapper = TeleopMapper(TeleopConfig(vx_range=(-3.0, 3.0), wz_range=(-13.0, 13.0), height_range=(0.20, 0.40), nominal_height=0.30, height_rate=0.22, stick_mode="trigger"))
        c_fwd = mapper.update(StickReading(ly=-1.0, rx=-1.0, rt=1.0, lt=0.0), dt=0.1)
        self.assertGreater(c_fwd.vx, 0.0)
        self.assertGreater(c_fwd.wz, 0.0)
        self.assertGreater(c_fwd.height, 0.30)
        h_up = c_fwd.height
        c_dn = mapper.update(StickReading(ly=0.0, rx=0.0, rt=0.0, lt=1.0), dt=0.1)
        self.assertLess(c_dn.height, h_up)

    def test_gamepad_low_sensitivity_expo_and_no_silent_spin_hijack(self) -> None:
        from rapidwm_wheelleg.gamepad import StickReading, TeleopConfig, TeleopMapper
        from rapidwm_wheelleg.play_gamepad import _resolve_spin_active

        # 普通行驶模式（spin_translate=False）绝不能静默切换为世界系小陀螺平移模式
        self.assertFalse(_resolve_spin_active(spin_translate=False, vx=1.8, vy=0.0, wz=4.0))
        self.assertTrue(_resolve_spin_active(spin_translate=True, vx=1.0, vy=0.0, wz=5.0))
        self.assertFalse(_resolve_spin_active(spin_translate=True, vx=1.0, vy=0.0, wz=0.5))

        # 对于 +/-13 rad/s 机型，半杆转向应保持平缓（< 1.5 rad/s），避免达到 6 rad/s 的剧烈甩尾
        cfg = TeleopConfig(
            vx_range=(-3.0, 3.0),
            wz_range=(-13.0, 13.0),
            height_range=(0.20, 0.40),
            nominal_height=0.30,
            stick_mode="trigger",
        )
        mapper = TeleopMapper(cfg)
        for _ in range(80):
            cmd_half = mapper.update(StickReading(ly=-0.5, rx=0.5), dt=0.02)
        self.assertLess(abs(cmd_half.wz), 1.5, f"Half right-stick yaw too sensitive: {cmd_half.wz:.2f} rad/s")
        self.assertLess(abs(cmd_half.vx), 1.2, f"Half left-stick throttle too sensitive: {cmd_half.vx:.2f} m/s")

        # 普通行驶模式下右摇杆打满时的转向角速度上限保持 <= wz_drive_max（<= 3.5 rad/s）
        for _ in range(100):
            cmd_full = mapper.update(StickReading(ly=-1.0, rx=1.0), dt=0.02)
        self.assertLessEqual(abs(cmd_full.wz), cfg.wz_drive_max + 1e-6)
        self.assertLessEqual(abs(cmd_full.vx), 3.0 * cfg.vx_scale + 1e-6)


if __name__ == "__main__":
    unittest.main()
