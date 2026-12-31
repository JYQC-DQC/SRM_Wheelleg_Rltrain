"""Flat, steady joystick holds for the 1129 actor. No pose or velocity added to observations."""

import torch

from shu_train.world_model import reference


def add_holds(lib, count: int, seed: int, bounds: tuple[float, float]) -> None:
    # Use the same subset as stationary.stop_library. Slot 4 supplies the stand-up release reference.
    flat = torch.arange(4, len(lib.names), 6)
    slots = flat[torch.linspace(0, len(flat) - 1, count).round().long()][1:13]
    clips = lib.cmd.view(len(lib.names), 1600, 5)
    low, high = bounds
    standard = torch.tensor([0.16, (low + high) / 2, 0.28])
    g = torch.Generator().manual_seed(seed + 801)
    # Sampling only near the three targets left 19 and 25 cm prone to sustained creep.
    # Give every subinterval a separate random height without fixing diagnostic test points.
    fraction = (torch.randperm(9, generator=g) + torch.rand(9, generator=g)) / 9
    heights = torch.cat((standard, torch.lerp(standard[0], standard[-1], fraction)))
    indices = slots.to(lib.device)
    clips[indices] = 0.0
    clips[indices, :, 3] = heights.clamp(low, high).to(lib.device)[:, None]


def hold_frames(cmd) -> torch.Tensor:
    # Never classify a clipped brake, a height transition, a stair pause or a recovery clip as steady.
    c = cmd.cmd
    neutral = (c[:, :3] == 0).all(1) & (c[:, 4] == 0)
    change = ~neutral | (c[:, 3] != c[:, 3].roll(1))
    change[cmd.clip_start] = True
    idx = torch.arange(len(c), device=c.device)
    since = idx - torch.where(change, idx, 0).cummax(0).values
    flat = torch.tensor([name.startswith("aio") and i % 6 == 4 for i, name in enumerate(cmd.names)], device=c.device)
    return flat[cmd.clip_id] & neutral & (since >= 100)


def slow_drift(velocity: torch.Tensor) -> torch.Tensor:
    # A 1 cm/s creep is already 15 cm in a 15 s hold. The original brake cost uses 15 cm/s.
    return -torch.expm1(-velocity[..., :2].square().sum(-1) / 0.02**2)


def install(trainer, count: int, weight: float) -> None:
    cls = reference.command.CommandLib
    original = cls.random_all_in_one

    def commands(**kwargs):
        lib = original(**kwargs)
        add_holds(lib, count, kwargs["seed"], kwargs["height"])
        return lib

    class HoldMDP(trainer.UniversalMDP):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.holding = hold_frames(self.cmd)

        def reward(self, S, f, a, a_prev, terms=False, include_term=True, a_prev2=None):
            out = super().reward(S, f, a, a_prev, terms=terms, include_term=include_term, a_prev2=a_prev2)
            cost = self.control_dt * weight * self.holding[f] * slow_drift(S[2])
            if terms:
                return out[0] - cost, dict(out[1], slow_drift=cost)
            return out - cost

    cls.random_all_in_one = staticmethod(commands)
    trainer.UniversalMDP = HoldMDP
