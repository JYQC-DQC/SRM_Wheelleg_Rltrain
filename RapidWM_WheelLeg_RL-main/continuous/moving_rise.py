"""Teach the original RapidWM actor to unload its guides with the stick still held."""

import torch

from .feedback import receptive_goal


def set_commands(cmd, seed):
    if cmd.names[-64:] != [f"release{i}" for i in range(64)]:
        raise ValueError("Expected 64 J001 releases after the driving and stair clips")
    # Each group of four shares an initial command but has four distinct leg configurations.
    g = torch.Generator().manual_seed(seed + 2971)
    row = cmd.cmd[-64000:].view(16, 4, 1000, 5)
    # The source includes the next drive prefix after 501 neutral frames.
    if row[:, :, :501, :3].any() or row[:, :, :, 4].any():
        raise ValueError("Expected a neutral five-second start and no jump")
    row[:, :, :, :3] = 0
    row[:, :, :, 3] = 0.2225
    sign = torch.tensor([1.0, -1.0] * 5)
    speed = sign * (0.75 + 1.75 * torch.rand(10, generator=g))
    height = 0.18 + 0.10 * torch.rand(10, generator=g)
    # The first 24 release clips keep the nominal posture command; 40 carry motion.
    target = row[6:]
    target[:, :, :, 0] = speed.to(cmd.device)[:, None, None]
    target[:, :, :, 3] = height.to(cmd.device)[:, None, None]
    # Continue driving, stop, then request a new direction with small steering.
    target[:, :, 360:430, 0] = 0
    target[:, :, 430:785, 0] *= -0.75
    target[:, :, 490:625, 2] = (0.9 * (torch.rand(10, generator=g) - 0.5)).to(cmd.device)[:, None, None]
    target[:, :, 785:, 0] = 0


def install(trainer, evaluation, args, weight):
    original = trainer._build_cmd_and_terrain
    teacher, cfg, _ = evaluation.load_policy_bundle(args.resume, device=args.device)
    teacher.requires_grad_(False)
    if cfg.id != "shu_j001_1129" or teacher.hist != 8:
        raise ValueError("Release supervision requires the fixed-gimbal parent")

    def build(*params):
        result = original(*params)
        set_commands(result[0], args.seed)
        return result

    trainer._build_cmd_and_terrain = build
    student = mdp = samples = None
    original_objective = trainer.actor_objective

    class Actor(trainer.Policy):
        def __init__(self, *a, **kw):
            nonlocal student
            super().__init__(*a, **kw)
            if student is None:
                student = self

    class Task(trainer.UniversalMDP):
        def __init__(self, *a, **kw):
            nonlocal mdp
            super().__init__(*a, **kw)
            mdp = self

        def reward(self, S, f, a, a_prev, terms=False, include_term=True, a_prev2=None):
            value, parts = super().reward(S, f, a, a_prev, terms=True, include_term=include_term, a_prev2=a_prev2)
            # During recovery do not pay for sliding on a folded body. Keep all termination costs.
            p, R, v, _, q, qd = S
            release = self.cmd.clip_id[f] >= len(self.cmd.names) - 64
            angle = (q[..., self.act_leg_idx] - self.q_default_leg).view(-1, 2, 2).mean(-1) - R[:, 2, :1]
            tucked = ((angle.abs().amax(1) - 0.40) / 0.55).clamp(0, 1)
            low = ((0.16 - p[:, 2]) / 0.065).clamp(0, 1)
            mask = release * torch.maximum(low, tucked)
            roll = (qd[:, self.act_wheel_idx].abs().mean(1) * self.robot_cfg.wheel_radius).clamp_max(4.0)
            creep = v[:, :2].norm(dim=1).clamp_max(4)
            extra = -mask.detach() * (parts["r_lin"] + parts["r_ang"]) - mask * self.control_dt * (
                0.45 * roll + 0.95 * creep
            )
            return (value + extra, dict(parts, unload=extra)) if terms else value + extra

    class Replay(trainer.ReplayBuffer):
        def sample_starts(self, batch, hist):
            nonlocal samples
            start, previous = super().sample_starts(batch, hist)
            with torch.no_grad():
                h = mdp.obs(trainer.unflatten_state(previous["s"], mdp.nj), previous["a_prev"])
                reference = mdp.cmd.goal(start["f"], args.goal_frames)
                selected = mdp.cmd.clip_id[start["f"]] >= len(mdp.cmd.names) - 64
                target = receptive_goal(h, reference, 0.49, 0.97)
                active = selected & (reference[:, 0] - target[:, 0]).abs().gt(0.05)
                # Keep a small rehearsal set outside the recovery distribution.
                samples = h, reference, torch.where(active[:, None], target, reference), active
            return start, previous

    def objective(*args, **kwargs):
        value, survival, end = original_objective(*args, **kwargs)
        h, goal, target, active = samples
        with torch.no_grad():
            expected = teacher(h, target)
        actual = student(h, goal)
        diff = (expected - actual).square()
        loss = diff[:, :4].mean(-1) + 0.15 * diff[:, 4:].mean(-1)
        imitation = (active * loss).sum() / active.sum().clamp_min(6)
        keep = (~active * loss).mean()
        return value - weight * imitation - 1.5 * keep, survival, end

    trainer.UniversalMDP, trainer.Policy, trainer.ReplayBuffer = Task, Actor, Replay
    trainer.actor_objective = objective
