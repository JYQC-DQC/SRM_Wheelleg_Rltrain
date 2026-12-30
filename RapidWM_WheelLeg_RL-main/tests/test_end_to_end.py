"""wheelbipe_v14_2 的端到端 CPU 冒烟测试（训练 -> 断点续训 -> 评估 -> 导出 -> C99 数值一致性 -> 手柄无头运行）。"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest

import numpy as np
import torch

from rapidwm_wheelleg.eval import evaluate_policy, load_policy_bundle
from rapidwm_wheelleg.export import export_all
from rapidwm_wheelleg.play_gamepad import run_headless
from rapidwm_wheelleg.train import parse_args, train


class TestEndToEndPipeline(unittest.TestCase):
    def _run_smoke_pipeline(self, robot: str, task: str, check_c_parity: bool = False) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_dir = os.path.join(td, f"{robot}_{task}")
            args = parse_args([
                "--robot", robot,
                "--task", task,
                "--backend", "cpu",
                "--device", "cpu",
                "--num_envs", "4",
                "--iterations", "4",
                "--wm_only_iters", "2",
                "--warmup_steps", "12",
                "--buffer_steps", "40",
                "--collect_steps", "1",
                "--horizon", "4",
                "--wm_window", "4",
                "--wm_batches", "1",
                "--wm_batch", "8",
                "--pi_batch", "8",
                "--wm_hidden", "64,64",
                "--arch", "stm32",
                "--hist", "4",
                "--goal_frames", "3",
                "--critic_epochs", "1",
                "--critic_minibatches", "2",
                "--amp", "none",
                "--no_compile",
                "--no_cuda_graph",
                "--log_every", "2",
                "--ckpt_every", "4",
                "--log_dir", log_dir,
            ])
            m1 = train(args)
            self.assertEqual(int(m1["iteration"]), 4)
            last_pt = os.path.join(log_dir, "last.pt")
            self.assertTrue(os.path.exists(last_pt))

            # 断点续训 2 轮迭代
            args_r = parse_args([
                "--robot", robot,
                "--task", task,
                "--backend", "cpu",
                "--device", "cpu",
                "--num_envs", "4",
                "--iterations", "6",
                "--wm_only_iters", "2",
                "--warmup_steps", "12",
                "--buffer_steps", "40",
                "--collect_steps", "1",
                "--horizon", "4",
                "--wm_window", "4",
                "--wm_batches", "1",
                "--wm_batch", "8",
                "--pi_batch", "8",
                "--wm_hidden", "64,64",
                "--arch", "stm32",
                "--hist", "4",
                "--goal_frames", "3",
                "--critic_epochs", "1",
                "--critic_minibatches", "2",
                "--resume", last_pt,
                "--amp", "none",
                "--no_compile",
                "--no_cuda_graph",
                "--log_every", "2",
                "--ckpt_every", "2",
                "--log_dir", log_dir,
            ])
            m2 = train(args_r)
            self.assertEqual(int(m2["iteration"]), 6)

            # 策略评估、模型导出与无头手柄运行验证
            ev = evaluate_policy(last_pt, seconds=0.4)
            self.assertEqual(ev["robot"], robot)
            self.assertEqual(ev["task"], task)
            self.assertIn(ev["num_scenarios"], (16, 18, 24, 25))
            if task == "all_in_one_blind":
                self.assertEqual(ev["num_scenarios"], 25)
                scen_names = {s["name"] for s in ev["scenarios"]}
                self.assertIn("spin_ultra", scen_names)
                self.assertIn("ramp_steep_down", scen_names)
                self.assertIn("ramp_steep_jump", scen_names)
                self.assertIn("stair_gentle_up", scen_names)
                self.assertIn("fly_ramp_speed", scen_names)
                self.assertIn("climb_2step_80cm_cmd", scen_names)
                self.assertIn("jump_beam", scen_names)

            exp_dir = os.path.join(td, "exported")
            out = export_all(last_pt, exp_dir)
            self.assertTrue(os.path.exists(out["pt"]))
            self.assertTrue(os.path.exists(out["c_header"]))

            # 使用导出的自包含 policy_infer.pt 运行无头手柄测试
            gp = run_headless(out["pt"], seconds=0.3, quiet=True)
            self.assertEqual(gp["robot"], robot)
            self.assertGreaterEqual(gp["steps"], 10)

            # 可选验证：编译导出的 C99 头文件并与 PyTorch 推理结果做数值一致性比对
            if check_c_parity and shutil.which("gcc"):
                pi, _, _ = load_policy_bundle(out["pt"], device="cpu")
                torch.manual_seed(42)
                o = torch.randn(1, pi.hist * pi.obs_dim)
                g = torch.randn(1, pi.goal_dim)
                with torch.no_grad():
                    a_pt = pi(o, g)[0].numpy()

                c_driver = os.path.join(td, "check_c.c")
                exe = os.path.join(td, "check_c")
                o_vals = ", ".join(f"{float(v):.8e}f" for v in o[0].tolist())
                g_vals = ", ".join(f"{float(v):.8e}f" for v in g[0].tolist())
                with open(c_driver, "w", encoding="utf-8") as fh:
                    fh.write(
                        f'#include <stdio.h>\n#include "{out["c_header"]}"\n'
                        f"int main(void) {{\n"
                        f"  float obs[RL_HIST * RL_OBS_DIM] = {{{o_vals}}};\n"
                        f"  float goal[RL_GOAL_DIM] = {{{g_vals}}};\n"
                        f"  float act[RL_ACT_DIM];\n"
                        f"  rl_policy_step(obs, goal, act);\n"
                        f'  for (int i = 0; i < RL_ACT_DIM; ++i) printf("%.8e\\n", act[i]);\n'
                        f"  return 0;\n}}\n"
                    )
                subprocess.run(["gcc", "-O2", c_driver, "-lm", "-o", exe], check=True)
                stdout = subprocess.check_output([exe], text=True)
                a_c = np.array([float(x) for x in stdout.strip().splitlines()], dtype=np.float32)
                self.assertTrue(np.allclose(a_pt, a_c, atol=1e-5), f"C99 parity mismatch: pt={a_pt} vs c={a_c}")

    def test_wheelbipe_v14_2_flat_and_c99_parity(self) -> None:
        self._run_smoke_pipeline("wheelbipe_v14_2", "flat", check_c_parity=True)

    def test_wheelbipe_v14_2_jump_step(self) -> None:
        self._run_smoke_pipeline("wheelbipe_v14_2", "jump_step", check_c_parity=False)

    def test_wheelbipe_v14_2_all_in_one_full_pipeline(self) -> None:
        self._run_smoke_pipeline("wheelbipe_v14_2", "all_in_one_blind", check_c_parity=False)

    def test_wstream_dream_starts_push_eval_and_muon_toggle_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_dir = os.path.join(td, "wstream_run")
            args = parse_args([
                "--robot", "wheelbipe_v14_2",
                "--task", "flat",
                "--backend", "cpu",
                "--device", "cpu",
                "--num_envs", "4",
                "--iterations", "4",
                "--wm_only_iters", "1",
                "--warmup_steps", "10",
                "--buffer_steps", "32",
                "--collect_steps", "1",
                "--horizon", "4",
                "--wm_window", "4",
                "--wm_batches", "1",
                "--wm_batch", "8",
                "--pi_batch", "8",
                "--wm_hidden", "64,64",
                "--arch", "stm32",
                "--hist", "4",
                "--goal_frames", "3",
                "--critic_epochs", "1",
                "--critic_minibatches", "2",
                "--wstream_frac", "0.25",
                "--wstream_worlds", "8",
                "--amp", "none",
                "--no_compile",
                "--no_cuda_graph",
                "--log_every", "2",
                "--ckpt_every", "4",
                "--log_dir", log_dir,
            ])
            m1 = train(args)
            self.assertEqual(int(m1["iteration"]), 4)
            last_pt = os.path.join(log_dir, "last.pt")

            # 使用 --no_muon 与 --reset_schedule 续训（热启动权重并从第 0 轮重置学习率调度）
            args_r = parse_args([
                "--robot", "wheelbipe_v14_2",
                "--task", "flat",
                "--backend", "cpu",
                "--device", "cpu",
                "--num_envs", "4",
                "--iterations", "2",
                "--wm_only_iters", "1",
                "--warmup_steps", "10",
                "--buffer_steps", "32",
                "--collect_steps", "1",
                "--horizon", "4",
                "--wm_window", "4",
                "--wm_batches", "1",
                "--wm_batch", "8",
                "--pi_batch", "8",
                "--wm_hidden", "64,64",
                "--arch", "stm32",
                "--hist", "4",
                "--goal_frames", "3",
                "--critic_epochs", "1",
                "--critic_minibatches", "2",
                "--no_muon",
                "--resume", last_pt,
                "--reset_schedule",
                "--amp", "none",
                "--no_compile",
                "--no_cuda_graph",
                "--log_every", "1",
                "--ckpt_every", "1",
                "--log_dir", os.path.join(td, "wstream_ft"),
            ])
            m2 = train(args_r)
            self.assertEqual(int(m2["iteration"]), 2)

            # 使用 push_vel 覆写参数进行外力推扰评估
            ev_push = evaluate_policy(last_pt, seconds=0.3, push_vel=0.60)
            self.assertAlmostEqual(ev_push["push_vel"], 0.60, places=5)
            self.assertEqual(ev_push["num_scenarios"], 18)

    def test_eval_suite_matches_25_core_timeline_groups(self) -> None:
        import mujoco
        from rapidwm_wheelleg.assets import compile_robot_xml
        from rapidwm_wheelleg.config import load_robot_config
        from rapidwm_wheelleg.eval import build_all_in_one_eval_suite
        from rapidwm_wheelleg.robot import RobotTopology, calibrate_reset_table
        from rapidwm_wheelleg.terrain import ArenaTerrain
        from tools.extract_unlock_timeline import CAPABILITY_GROUPS

        wb = load_robot_config("wheelbipe_v14_2")
        m = mujoco.MjModel.from_xml_path(compile_robot_xml(wb))
        topo = RobotTopology.from_mj_model(m, wb)
        table = calibrate_reset_table(m, wb, topo)
        jcfg = wb.resolved_jump(table.z_stand, topo.chassis_bottom_offset)
        terrain = ArenaTerrain.from_step_heights(
            jcfg["step_heights"], device="cpu", terrain_mode="all", z_stand=table.z_stand, wheel_radius=wb.wheel_radius
        )
        _, _, names, _, _ = build_all_in_one_eval_suite(wb, table.z_stand, terrain, jcfg, steps=10)
        timeline_names = [s for g in CAPABILITY_GROUPS for s in g["scenarios"]]
        self.assertEqual(len(names), 25)
        self.assertEqual(set(names), set(timeline_names))


if __name__ == "__main__":
    unittest.main()
