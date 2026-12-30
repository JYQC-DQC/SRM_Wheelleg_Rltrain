"""测试 SO(3) 旋转运算、通用树形 DiffFK（铰链与滑动关节）、气弹簧力学及自动静平衡标定。"""

from __future__ import annotations

import unittest

import mujoco
import numpy as np
import torch

from rapidwm_wheelleg.assets import compile_robot_xml
from rapidwm_wheelleg.config import load_robot_config
from rapidwm_wheelleg.diff_fk import DiffFK
from rapidwm_wheelleg.robot import RobotTopology, calibrate_reset_table
from rapidwm_wheelleg.rotations import mat_to_6d, mat_to_quat, quat_to_mat, so3_exp, so3_log, yaw_mat
from rapidwm_wheelleg.springs import compute_spring_force


class TestDiffFKAndRobot(unittest.TestCase):
    def test_rotations_roundtrip(self) -> None:
        torch.manual_seed(0)
        w = torch.randn(32, 3) * 0.8
        R = so3_exp(w)
        q = mat_to_quat(R)
        R2 = quat_to_mat(q)
        self.assertTrue(torch.allclose(R, R2, atol=1e-5))
        w2 = so3_log(R)
        self.assertTrue(torch.allclose(w, w2, atol=1e-4))
        self.assertEqual(tuple(mat_to_6d(R).shape), (32, 6))
        self.assertEqual(tuple(yaw_mat(R).shape), (32, 3, 3))

    def _assert_diff_fk_matches_mujoco(self, robot_id: str) -> None:
        cfg = load_robot_config(robot_id)
        xml = compile_robot_xml(cfg)
        m = mujoco.MjModel.from_xml_path(xml)
        d = mujoco.MjData(m)
        topo = RobotTopology.from_mj_model(m, cfg)
        fk = DiffFK.from_mj_model(m, topo, device="cpu")

        rng = np.random.default_rng(7)
        for _ in range(5):
            mujoco.mj_resetData(m, d)
            d.qpos[0:3] = rng.uniform(-0.5, 0.5, size=3) + np.array([0.0, 0.0, 0.5])
            qraw = rng.normal(size=4)
            d.qpos[3:7] = qraw / np.linalg.norm(qraw)
            for j, adr in enumerate(topo.qpos_adr):
                lo, hi = topo.q_lo[j], topo.q_hi[j]
                span = min(0.35, 0.4 * (hi - lo))
                d.qpos[adr] = float(rng.uniform(-span, span))
            mujoco.mj_forward(m, d)

            p = torch.tensor(d.qpos[0:3], dtype=torch.float32).unsqueeze(0)
            R = quat_to_mat(torch.tensor(d.qpos[3:7], dtype=torch.float32).unsqueeze(0))
            q_j = torch.tensor(d.qpos[list(topo.qpos_adr)], dtype=torch.float32).unsqueeze(0)
            q_j.requires_grad_(True)

            xpos, xmat = fk(p, R, q_j)
            for k, bid in enumerate(topo.wheel_body_ids):
                mj_pos = torch.tensor(d.xpos[bid], dtype=torch.float32)
                mj_mat = torch.tensor(d.xmat[bid].reshape(3, 3), dtype=torch.float32)
                err_p = float((xpos[0, k] - mj_pos).abs().max().item())
                err_r = float((xmat[0, k] - mj_mat).abs().max().item())
                self.assertLess(err_p, 1e-4, f"{robot_id} wheel {k} pos err={err_p}")
                self.assertLess(err_r, 1e-4, f"{robot_id} wheel {k} mat err={err_r}")

            # 验证梯度能够通过 DiffFK 正常反向传播
            xpos.sum().backward()
            self.assertTrue(torch.isfinite(q_j.grad).all())

    def test_diff_fk_matches_mujoco_wheelbipe(self) -> None:
        self._assert_diff_fk_matches_mujoco("wheelbipe_v14_2")

    def test_linear_spring_force(self) -> None:
        cfg = load_robot_config("wheelbipe_v14_2")
        q_sp = torch.tensor([[0.0, 0.06076]])
        bias = torch.tensor([[10.0]])
        f = compute_spring_force(cfg.spring, q_sp, bias)
        expected0 = 400.0 + (600.0 - 400.0) / 0.07 * 0.06076 + 10.0
        self.assertAlmostEqual(float(f[0, 0].item()), expected0, places=3)
        self.assertAlmostEqual(float(f[0, 1].item()), 410.0, places=3)

    def test_auto_settle_calibration_wheelbipe(self) -> None:
        for robot_id in ("wheelbipe_v14_2",):
            cfg = load_robot_config(robot_id)
            xml = compile_robot_xml(cfg)
            m = mujoco.MjModel.from_xml_path(xml)
            topo = RobotTopology.from_mj_model(m, cfg)
            table = calibrate_reset_table(m, cfg, topo, use_cache=False)

            self.assertGreaterEqual(len(table.heights), 5)
            h_lo, h_hi = cfg.commands.height_range
            self.assertGreaterEqual(table.z_stand, h_lo - 0.015, f"{robot_id} z_stand={table.z_stand} too low")
            self.assertLessEqual(table.z_stand, h_hi + 0.015, f"{robot_id} z_stand={table.z_stand} too high")
            self.assertLessEqual(table.max_loop_err_mm, cfg.reset.max_loop_err_mm + 0.2)
            # 车体底部采样点必须排除固连子几何体，且在 z_stand 站立高度下严格高于地面
            min_clear = table.z_stand + float(topo.chassis_bottom_pts[:, 2].min())
            self.assertGreater(min_clear, 0.015, f"{robot_id} chassis clearance at z_stand too small: {min_clear}")


if __name__ == "__main__":
    unittest.main()
