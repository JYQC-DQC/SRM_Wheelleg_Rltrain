"""Rehearse D2's stair and jump actions while leaving 21 cm lip descents free to adapt."""

import torch

from .evaluate import BASELINES
from .lip import _LIP, stairs


def masks(cmd, f: torch.Tensor, pos: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    clip = cmd.clip_id[f]
    offset = clip - cmd.stair_start
    stair = (offset >= 0) & (offset < 3 * stairs.PER_DIRECTION)
    # A forward descent also has positive commanded vx. Classify by clip, not instantaneous velocity.
    target = ((pos[:, 1] - _LIP.y).abs() < 2.0) & (offset >= stairs.PER_DIRECTION)
    press = cmd.last_press[f]
    jumping = (press >= cmd.clip_start[clip]) & ((f - press) < 90)
    return stair & ~target, jumping & ~stair


def penalty(pred: torch.Tensor, target: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
    loss = (pred - target).square().mean(-1)
    return (loss * mask).sum() / mask.sum().clamp_min(1)


def install(trainer, evaluation, args, options: dict) -> None:
    def frozen(path):
        policy, cfg, _ = evaluation.load_policy_bundle(str(path), device=args.device)
        if cfg.id != args.robot or policy.hist != args.hist:
            raise ValueError("Teacher and actor must have the same robot and history")
        return policy.requires_grad_(False)

    teacher = frozen(BASELINES["D2"])
    idle = frozen(options["hold_teacher"]) if options["hold_bc"] else None
    student = mdp = samples = None
    objective = trainer.actor_objective

    class Actor(trainer.Policy):
        def __init__(self, *params, **kwargs):
            nonlocal student
            super().__init__(*params, **kwargs)
            if student is None:
                student = self

    class Task(trainer.UniversalMDP):
        def __init__(self, *params, **kwargs):
            nonlocal mdp
            super().__init__(*params, **kwargs)
            mdp = self

    class Replay(trainer.ReplayBuffer):
        def sample_starts(self, batch, hist):
            nonlocal samples
            start, history = super().sample_starts(batch, hist)
            with torch.no_grad():
                obs = mdp.obs(trainer.unflatten_state(history["s"], mdp.nj), history["a_prev"])
                goal = mdp.cmd.goal(start["f"], args.goal_frames)
                samples = obs, goal, start["f"], *masks(mdp.cmd, start["f"], start["s"][:, :3])
            return start, history

    def regularized(*params, **kwargs):
        value, survival, end = objective(*params, **kwargs)
        obs, goal, frames, stair, jump = samples
        with torch.no_grad():
            expert = teacher(obs, goal)
        pred = student(obs, goal)
        cost = penalty(pred, expert, stair) + 0.5 * penalty(pred, expert, jump)
        value = value - options["retain_skills"] * cost
        if idle is not None:
            with torch.no_grad():
                reference = idle(obs, goal)
            value = value - options["hold_bc"] * penalty(pred, reference, mdp.holding[frames])
        return value, survival, end

    trainer.Policy, trainer.UniversalMDP, trainer.ReplayBuffer = Actor, Task, Replay
    trainer.actor_objective = regularized
