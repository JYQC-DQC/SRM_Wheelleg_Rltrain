"""测试 WorldModel/Policy/Critic 网络、MuonAdam 优化器、ActionLayout 分组梯度钩子、BoostCosineSchedule 与 ReplayBuffer。"""

from __future__ import annotations

import unittest

import torch

from rapidwm_wheelleg.buffer import ReplayBuffer
from rapidwm_wheelleg.networks import POLICY_ARCHS, Critic, Policy, WorldModel, actor_objective, gae_targets
from rapidwm_wheelleg.optim import ActionLayout, BoostCosineSchedule, MuonAdam, apply_grouped_grad_hook


class TestOptimAndBuffer(unittest.TestCase):
    def test_action_layout_isolates_wheel_spike_from_leg_gradients_and_preserves_decay(self) -> None:
        layout = ActionLayout(pos_idx=(0, 1, 2, 3), vel_idx=(4, 5), cap_pos=1.0, cap_vel=1.0)
        a = torch.zeros(16, 6, requires_grad=True)
        y = apply_grouped_grad_hook(a, layout, trust_scale=1.0)
        # 轮毂存在极大梯度脉冲（1000 倍量级），腿部梯度温和（0.2）
        grad_in = torch.zeros_like(a)
        grad_in[:, :4] = 0.2
        grad_in[:, 4:] = 500.0
        y.backward(grad_in)

        g_leg = a.grad[:, :4]
        g_whl = a.grad[:, 4:]
        # 低于上限的腿部梯度保持完全不变（保留时间衰减特性）
        self.assertTrue(torch.allclose(g_leg, torch.full_like(g_leg, 0.2), atol=1e-5))
        # 尽管输入存在 500 倍脉冲，轮毂梯度 RMS 仍被限制在 <= 1.0
        whl_rms = float(torch.sqrt(g_whl.pow(2).mean()).item())
        self.assertLessEqual(whl_rms, 1.0 + 1e-4)

    def test_action_layout_clips_single_row_outlier(self) -> None:
        layout = ActionLayout(pos_idx=(0, 1, 2, 3), vel_idx=(4, 5), cap_pos=100.0, cap_vel=100.0)
        a = torch.zeros(32, 6, requires_grad=True)
        y = apply_grouped_grad_hook(a, layout, trust_scale=1.0)
        grad_in = torch.ones(32, 6) * 0.1
        grad_in[0, :4] = 100.0  # 单条接触尖峰样本行
        y.backward(grad_in)
        self.assertLess(float(a.grad[0, :4].norm().item()), 100.0)

    def test_muon_adam_step_and_state_roundtrip(self) -> None:
        pi = Policy(obs_dim=22, goal_dim=20, act_dim=6, hist=8, **POLICY_ARCHS["stm32"])
        opt = MuonAdam(pi, [pi.enc, pi.dec], lr=1e-3, capturable=False)
        o = torch.randn(4, 8, 22)
        g = torch.randn(4, 20)
        loss = pi(o, g).pow(2).mean()
        opt.zero_grad()
        loss.backward()
        opt.step()
        opt.set_lr(5e-4)
        sd = opt.state_dict()
        opt.load_state_dict(sd)
        self.assertGreater(len(opt.param_groups), 0)

    def test_boost_cosine_schedule_monotonic_phases(self) -> None:
        sched = BoostCosineSchedule(base_lr=4e-4, total_iters=1000, warmup_iters=100, boost_factor=1.5, boost_hold=200, lr_floor=0.05)
        self.assertLess(sched.lr_at(10), sched.lr_at(100))
        self.assertAlmostEqual(sched.lr_at(150), 4e-4 * 1.5, places=7)
        self.assertGreater(sched.lr_at(400), sched.lr_at(900))
        self.assertAlmostEqual(sched.lr_at(1000), 4e-4 * 0.05, places=7)
        self.assertAlmostEqual(sched.trust_scale(0), 1.0, places=6)
        self.assertAlmostEqual(sched.trust_scale(1000), 0.3, places=6)

    def test_gpu_pointer_replay_buffer_boundary_clamping(self) -> None:
        buf = ReplayBuffer(cap=20, num_envs=4, state_dim=15, act_dim=6, xi_dim=7, device="cpu")
        for t in range(15):
            done = torch.zeros(4, dtype=torch.bool)
            if t == 7:
                done[:] = True
            buf.add_device(
                {
                    "s": torch.full((4, 15), float(t)),
                    "s1": torch.full((4, 15), float(t + 1)),
                    "a": torch.zeros(4, 6),
                    "a_prev": torch.zeros(4, 6),
                    "done": done,
                    "f": torch.full((4,), t, dtype=torch.long),
                    "xi": torch.zeros(4, 7),
                }
            )
            buf.advance_host()

        self.assertEqual(buf.size, 15)
        s0, h0 = buf.sample_starts(batch=64, hist=6)
        # 对于 done@7 之后的任意起点（即 t >= 8），历史帧均不得跨越回 t <= 7
        after_reset = s0["f"] >= 8
        if after_reset.any():
            self.assertTrue((h0["f"][after_reset] >= 8).all())

        w = buf.sample_windows(batch=32, window=5)
        self.assertEqual(tuple(w["mask"].shape), (32, 5))

    def test_replay_buffer_device_pointer_sampling_ignores_stale_host_ptr(self) -> None:
        buf = ReplayBuffer(cap=12, num_envs=2, state_dim=4, act_dim=2, xi_dim=2, device="cpu")
        for t in range(10):
            buf.add(
                {
                    "s": torch.full((2, 4), float(t)),
                    "s1": torch.full((2, 4), float(t + 1)),
                    "a": torch.zeros(2, 2),
                    "a_prev": torch.zeros(2, 2),
                    "done": torch.zeros(2, dtype=torch.bool),
                    "f": torch.full((2,), t, dtype=torch.long),
                    "xi": torch.zeros(2, 2),
                }
            )
        # 模拟 CUDA Graph 重放：仅设备端指针通过 add_device 推进（主机端 ptr/size 停留在旧值 10）
        for t in range(100, 120):
            buf.add_device(
                {
                    "s": torch.full((2, 4), float(t)),
                    "s1": torch.full((2, 4), float(t + 1)),
                    "a": torch.zeros(2, 2),
                    "a_prev": torch.zeros(2, 2),
                    "done": torch.zeros(2, dtype=torch.bool),
                    "f": torch.full((2,), t, dtype=torch.long),
                    "xi": torch.zeros(2, 2),
                }
            )
        w = buf.sample_windows(batch=64, window=4)
        self.assertGreaterEqual(float(w["s"].min().item()), 100.0)
        s0, _ = buf.sample_starts(batch=64, hist=4)
        self.assertGreaterEqual(int(s0["f"].min().item()), 100)

    def test_action_layout_dynamic_tensor_trust_scale(self) -> None:
        layout = ActionLayout(pos_idx=(0, 1, 2, 3), vel_idx=(4, 5), cap_pos=1.0, cap_vel=1.0)
        trust = torch.tensor(1.0)
        a1 = torch.zeros(8, 6, requires_grad=True)
        apply_grouped_grad_hook(a1, layout, trust_scale=trust).backward(torch.full((8, 6), 50.0))
        rms1 = float(torch.sqrt(a1.grad[:, :4].pow(2).mean()).item())

        trust.fill_(0.3)
        a2 = torch.zeros(8, 6, requires_grad=True)
        apply_grouped_grad_hook(a2, layout, trust_scale=trust).backward(torch.full((8, 6), 50.0))
        rms2 = float(torch.sqrt(a2.grad[:, :4].pow(2).mean()).item())

        self.assertAlmostEqual(rms1, 1.0, places=3)
        self.assertAlmostEqual(rms2, 0.3, places=3)

    def test_ema_step_skips_when_not_ok(self) -> None:
        from rapidwm_wheelleg.train import _ema_step

        pi = Policy(obs_dim=22, goal_dim=20, act_dim=6, hist=4, **POLICY_ARCHS["stm32"])
        pi_ema = Policy(obs_dim=22, goal_dim=20, act_dim=6, hist=4, **POLICY_ARCHS["stm32"])
        pi_ema.load_state_dict(pi.state_dict())
        before = [p.detach().clone() for p in pi_ema.parameters()]
        with torch.no_grad():
            for p in pi.parameters():
                p.add_(5.0)
        _ema_step(pi_ema, pi, decay=0.5, ok=torch.tensor(False))
        for b, p in zip(before, pi_ema.parameters()):
            self.assertTrue(torch.equal(b, p))
        _ema_step(pi_ema, pi, decay=0.5, ok=torch.tensor(True))
        self.assertFalse(torch.equal(before[0], next(pi_ema.parameters())))

    def test_networks_and_bptt_shapes(self) -> None:
        wm = WorldModel(nj=10, na=6, xi_dim=7, hidden=(64, 64), dt=0.02)
        critic = Critic(in_dim=40, hidden=(64, 64))
        p = torch.zeros(4, 3)
        R = torch.eye(3).unsqueeze(0).repeat(4, 1, 1)
        S = (p, R, torch.zeros(4, 3), torch.zeros(4, 3), torch.zeros(4, 10), torch.zeros(4, 10))
        S1 = wm.step(S, torch.zeros(4, 6), torch.zeros(4, 6), torch.zeros(4, 7))
        self.assertEqual(tuple(S1[0].shape), (4, 3))
        v = critic(torch.randn(4, 40))
        self.assertEqual(tuple(v.shape), (4,))
        J, c_t, c_end = actor_objective(torch.ones(8, 4), torch.zeros(8, 4), torch.ones(4), gamma=0.99)
        self.assertEqual(tuple(J.shape), (4,))
        tgt = gae_targets(torch.ones(9, 4), torch.ones(8, 4), torch.zeros(8, 4), gamma=0.99, lam=0.95)
        self.assertEqual(tuple(tgt.shape), (8, 4))

    def test_running_norm_ignores_non_finite_batch(self) -> None:
        from rapidwm_wheelleg.networks import RunningNorm

        rn = RunningNorm(4)
        rn.update(torch.ones(16, 4) * 2.0)
        mean_ok = rn.mean.clone()
        var_ok = rn.var.clone()
        cnt_ok = rn.count.clone()

        bad = torch.ones(16, 4)
        bad[3, 1] = float("nan")
        rn.update(bad)
        self.assertTrue(torch.isfinite(rn.mean).all())
        self.assertTrue(torch.isfinite(rn.var).all())
        self.assertTrue(torch.allclose(rn.mean, mean_ok))
        self.assertTrue(torch.allclose(rn.var, var_ok))
        self.assertTrue(torch.allclose(rn.count, cnt_ok))


if __name__ == "__main__":
    unittest.main()
