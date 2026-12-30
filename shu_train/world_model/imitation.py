"""Training-only P1 demonstrations for the dynamics model and/or blind J001 actor."""

from pathlib import Path

import torch


class Examples:
    def __init__(self, path: str | Path, device, hist: int, window: int):
        data = torch.load(path, map_location="cpu", weights_only=True)
        widths = {"s": 89, "s1": 89, "a": 6, "a_prev": 6, "xi": 8, "obs": 22, "goal": 25}
        episodes, steps, _ = data["a"].shape
        if not episodes or steps < max(hist, window):
            raise ValueError("Not enough teacher transitions for a full window")
        for key, width in widths.items():
            t = data[key]
            if t.shape != (episodes, steps, width) or t.dtype != torch.float32 or not torch.isfinite(t).all():
                raise ValueError(f"Bad teacher field {key}")
        if (
            not torch.equal(data["s1"][:, :-1], data["s"][:, 1:])
            or not torch.equal(data["a"][:, :-1], data["a_prev"][:, 1:])
            or not torch.equal(data["obs"][..., -6:], data["a_prev"])
            or data["goal"][..., 4::5].any()
        ):
            raise ValueError("Demonstrations must be continuous and unassisted")
        self.data = {k: t.to(device) for k, t in data.items()}
        self.hist = hist
        self.device = device
        self.episodes, self.steps = episodes, steps
        self.back = torch.arange(1 - hist, 1, device=device)
        # Sample actual approaches, impacts, subsequent steps and the first part of the landing.
        # Avoid mostly copying the teacher driving away on the platform.
        active = (data["s"][..., 0] >= -0.65) & (data["s"][..., 0] <= 3.2)
        self.active = active.nonzero().to(device)
        if not len(self.active):
            raise ValueError("No stair examples in demonstration cache")

    def sample(self, n: int) -> tuple[torch.Tensor, torch.Tensor]:
        return self.active[torch.randint(len(self.active), (n,), device=self.device)].unbind(1)

    def mix(self, batch: dict, count: int, window: int) -> dict:
        if not count:
            return batch
        ep, step = self.sample(count)
        steps = step[:, None].clamp_max(self.steps - window) + torch.arange(window, device=self.device)
        for key in ("s", "s1", "a", "a_prev", "xi"):
            batch[key][-count:] = self.data[key][ep[:, None], steps]
        batch["mask"][-count:] = 1
        return batch

    def examples(self, count: int) -> tuple:
        ep, step = self.sample(count)
        history = self.data["obs"][ep[:, None], (step[:, None] + self.back).clamp_min(0)]
        return history, self.data["goal"][ep, step], self.data["a"][ep, step]


def install(trainer, args) -> None:
    samples = Examples(args.demo_path, args.device, args.hist, args.wm_window)
    print(f"[teacher] episodes={samples.episodes} active={len(samples.active)} wm={args.demo_wm} bc={args.demo_bc}")
    if args.demo_wm:

        class TeacherReplay(trainer.ReplayBuffer):
            def sample_windows(self, batch, window):
                data = super().sample_windows(batch, window)
                return samples.mix(data, max(1, round(batch * args.demo_wm)), window)

        trainer.ReplayBuffer = TeacherReplay
    if not args.demo_bc:
        return

    # RapidWM creates the optimized policy followed by its EMA. Keep the supervised
    # loss separate from the imagined reward, critic and raw inference contract.
    original = trainer.actor_objective
    student = None
    if args.retain_actor:
        from importlib import import_module

        from . import reference, stair_contact

        initial, robot, _ = import_module(f"{reference.PACKAGE}.eval").load_policy_bundle(
            args.resume, device=args.device
        )
        if robot.id != args.robot or initial.hist != args.hist:
            raise ValueError("Retention policy and student histories must match")
        initial.requires_grad_(False)
        mdp = None
        rehearsal = None

        class RetentionMDP(trainer.UniversalMDP):
            def __init__(self, *params, **kwargs):
                nonlocal mdp
                super().__init__(*params, **kwargs)
                mdp = self

        class RehearsalReplay(trainer.ReplayBuffer):
            def sample_starts(self, batch, hist):
                nonlocal rehearsal
                start, history = super().sample_starts(batch, hist)
                with torch.no_grad():
                    state = trainer.unflatten_state(history["s"], mdp.nj)
                    obs = mdp.obs(state, history["a_prev"])
                    goal = mdp.cmd.goal(start["f"], args.goal_frames)
                    ordinary = ~stair_contact.on_stairs(start["s"][:, :3], mdp.stair_bounds)
                    rehearsal = obs, goal, ordinary.float()
                return start, history

        trainer.UniversalMDP = RetentionMDP
        trainer.ReplayBuffer = RehearsalReplay

    class Student(trainer.Policy):
        def __init__(self, *params, **kwargs):
            nonlocal student
            super().__init__(*params, **kwargs)
            if student is None:
                student = self

    counter = torch.zeros((), device=args.device)
    updates = max(1, args.iterations - args.wm_only_iters)

    def objective(*params, **kwargs):
        value, survival, end = original(*params, **kwargs)
        hist, goal, target = samples.examples(args.demo_batch)
        prediction = student(hist, goal)
        error = (prediction - target).square()
        loss = error[:, :4].mean() + 0.25 * error[:, 4:].mean()
        # A tensor counter advances under CUDA graph replay as well as eager execution.
        weight = args.demo_bc * (1 - (1 - args.demo_end) * (counter / updates).clamp_max(1))
        counter.add_(1)
        value = value - weight * loss
        if args.retain_actor:
            obs, command, ordinary = rehearsal
            with torch.no_grad():
                baseline = initial(obs, command)
            deviation = (student(obs, command) - baseline).square().mean(-1)
            value = value - args.retain_actor * (ordinary * deviation).sum() / ordinary.sum().clamp_min(1)
        return value, survival, end

    trainer.Policy = Student
    trainer.actor_objective = objective
