"""测试 TOML 机器人/任务配置、物理合法性校验、URDF 到 MJCF 转换及 lock_joints 关节锁定编译。"""

from __future__ import annotations

import os
import tempfile
import unittest

import mujoco

from rapidwm_wheelleg.assets import compile_robot_xml, scaffold_toml_from_model
from rapidwm_wheelleg.config import (
    PKG_ROOT,
    load_robot_config,
    load_task_config,
    resolve_robot_config_path,
    resolve_task_config_path,
)

_SYNTHETIC_OPEN_URDF = """<?xml version="1.0"?>
<robot name="mini_wl">
  <link name="base_link">
    <inertial><origin xyz="0 0 0"/><mass value="2.0"/><inertia ixx="0.01" ixy="0" ixz="0" iyy="0.01" iyz="0" izz="0.01"/></inertial>
    <collision><geometry><box size="0.14 0.14 0.08"/></geometry></collision>
  </link>
  <link name="L_thigh">
    <inertial><origin xyz="0 0 -0.05"/><mass value="0.2"/><inertia ixx="0.001" ixy="0" ixz="0" iyy="0.001" iyz="0" izz="0.001"/></inertial>
    <collision><geometry><box size="0.02 0.02 0.10"/></geometry></collision>
  </link>
  <joint name="L_hip" type="revolute">
    <parent link="base_link"/><child link="L_thigh"/>
    <origin xyz="0 0.10 0"/><axis xyz="0 1 0"/><limit lower="-1.0" upper="1.0" effort="10" velocity="20"/>
  </joint>
  <link name="L_wheel">
    <inertial><origin xyz="0 0 0"/><mass value="0.15"/><inertia ixx="0.0005" ixy="0" ixz="0" iyy="0.0008" iyz="0" izz="0.0005"/></inertial>
    <collision><origin rpy="1.5707963 0 0"/><geometry><cylinder radius="0.05" length="0.03"/></geometry></collision>
  </link>
  <joint name="L_wheel_joint" type="continuous">
    <parent link="L_thigh"/><child link="L_wheel"/>
    <origin xyz="0 0.02 -0.10"/><axis xyz="0 1 0"/>
  </joint>
  <link name="R_thigh">
    <inertial><origin xyz="0 0 -0.05"/><mass value="0.2"/><inertia ixx="0.001" ixy="0" ixz="0" iyy="0.001" iyz="0" izz="0.001"/></inertial>
    <collision><geometry><box size="0.02 0.02 0.10"/></geometry></collision>
  </link>
  <joint name="R_hip" type="revolute">
    <parent link="base_link"/><child link="R_thigh"/>
    <origin xyz="0 -0.10 0"/><axis xyz="0 1 0"/><limit lower="-1.0" upper="1.0" effort="10" velocity="20"/>
  </joint>
  <link name="R_wheel">
    <inertial><origin xyz="0 0 0"/><mass value="0.15"/><inertia ixx="0.0005" ixy="0" ixz="0" iyy="0.0008" iyz="0" izz="0.0005"/></inertial>
    <collision><origin rpy="1.5707963 0 0"/><geometry><cylinder radius="0.05" length="0.03"/></geometry></collision>
  </link>
  <joint name="R_wheel_joint" type="continuous">
    <parent link="R_thigh"/><child link="R_wheel"/>
    <origin xyz="0 -0.02 -0.10"/><axis xyz="0 1 0"/>
  </joint>
</robot>
"""


class TestConfigAndAssets(unittest.TestCase):
    def test_load_builtin_robot_and_task_configs(self) -> None:
        wb = load_robot_config(resolve_robot_config_path("wheelbipe_v14_2"))
        beni = load_robot_config(resolve_robot_config_path("mondo_beni"))
        flat = load_task_config(resolve_task_config_path("flat"))
        js = load_task_config(resolve_task_config_path("jump_step"))

        self.assertEqual(wb.id, "wheelbipe_v14_2")
        self.assertEqual(wb.spring.kind, "linear")
        self.assertEqual(wb.sim.ncon_per_world, 48)
        self.assertEqual(wb.sim.njmax, 256)
        self.assertEqual(beni.id, "mondo_beni")
        self.assertEqual(beni.sim.ccd_iterations, 50)
        self.assertEqual(beni.jump.air_steps, 10)
        self.assertAlmostEqual(beni.leg_act.for_joint("L1")["kp"], 1.93, places=2)
        self.assertAlmostEqual(beni.leg_act.for_joint("L2")["kp"], 6.37, places=2)
        self.assertEqual(flat.cmd_dim, 4)
        self.assertEqual(js.cmd_dim, 5)
        self.assertTrue(js.use_terrain)

    def test_unreachable_vx_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            toml_path = os.path.join(td, "bad.toml")
            with open(resolve_robot_config_path("wheelbipe_v14_2"), "r", encoding="utf-8") as fh:
                txt = fh.read().replace("vx_range = [-3.0, 3.0]", "vx_range = [-25.0, 25.0]")
            with open(toml_path, "w", encoding="utf-8") as fh:
                fh.write(txt)
            with self.assertRaises(ValueError):
                load_robot_config(toml_path)

    def test_compile_wheelbipe_locks_joints_preserves_mass_and_loads_from_tmp_cwd(self) -> None:
        wb = load_robot_config(resolve_robot_config_path("wheelbipe_v14_2"))
        orig_model = mujoco.MjModel.from_xml_path(wb.resolved_asset_path)
        orig_mass = float(orig_model.body_mass.sum())

        compiled_xml = compile_robot_xml(wb)
        prev_cwd = os.getcwd()
        try:
            os.chdir("/tmp")
            comp_model = mujoco.MjModel.from_xml_path(compiled_xml)
        finally:
            os.chdir(prev_cwd)

        # 锁定 14 个导向滚轮与 2 个云台关节可大幅降低自由度，同时保持总质量不变
        self.assertLess(comp_model.njnt, orig_model.njnt - 14)
        self.assertAlmostEqual(float(comp_model.body_mass.sum()), orig_mass, places=3)
        self.assertEqual(comp_model.neq, orig_model.neq)

    def test_compile_raw_urdf_with_equality_and_scaffold_toml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            urdf_path = os.path.join(td, "mini_wl.urdf")
            with open(urdf_path, "w", encoding="utf-8") as fh:
                fh.write(_SYNTHETIC_OPEN_URDF)

            toml_str = scaffold_toml_from_model(urdf_path, robot_id="mini_wl")
            self.assertIn('id = "mini_wl"', toml_str)
            self.assertIn("L_wheel_joint", toml_str)

            # 同时在 TOML 中注入等式约束与 joint_physics 物理参数覆写
            toml_str += (
                '\n[joint_physics]\ndefault_armature = 0.002\ndefault_damping = 0.03\n'
                '\n[[equality]]\ntype = "connect"\nbody1 = "L_thigh"\nbody2 = "R_thigh"\n'
                'anchor = [0.0, 0.0, -0.05]\nsolref = [0.004, 1.0]\n'
            )
            toml_path = os.path.join(td, "mini_wl.toml")
            with open(toml_path, "w", encoding="utf-8") as fh:
                fh.write(toml_str)

            cfg = load_robot_config(toml_path)
            xml_path = compile_robot_xml(cfg, cache_dir=os.path.join(td, "cache"))
            m = mujoco.MjModel.from_xml_path(xml_path)
            self.assertEqual(m.neq, 1)
            # 1 个自由关节 + 4 个铰链关节共 5 个关节、4 个执行器，且根刚体质量精确保持 2.0 kg
            self.assertEqual(m.njnt, 5)
            self.assertGreaterEqual(m.nu, 4)
            self.assertAlmostEqual(float(m.body_mass[1]), 2.0, places=4)


if __name__ == "__main__":
    unittest.main()
