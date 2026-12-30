"""Optional drift experiment for the single-policy RapidWM trainer, no policy input changes."""

from functools import partial

import torch

from . import reference as ref


def stop_library(original, count: int, **kwargs):
    lib = original(**kwargs)
    # Only replace a subset of the agile-flat pool. Terrain, jumps, spins and transition clips stay intact.
    slots = torch.arange(4, len(lib.names), 6)
    if not 0 < count <= len(slots):
        raise ValueError("stop_clips exceeds available flat clips")
    ids = slots[torch.linspace(0, len(slots) - 1, count).round().long()]
    clips = lib.cmd.view(len(lib.names), 2, 800, 5)
    g = torch.Generator().manual_seed(kwargs["seed"] + 1701)
    low, high = kwargs["height"]
    sample = torch.zeros(count, 2, 800, 5)
    sample[..., 3] = low + (high - low) * torch.rand(count, 2, 1, generator=g)
    sample[::3, :, :, 3] = (low + high) / 2
    # Half the 8 s segments are stationary throughout. Others brake after 2 s of travel or spin.
    sample[0::2, 1, :200, 0] = (torch.rand(len(ids[::2]), 1, generator=g) * 2 - 1) * kwargs["lin_vel_x"][1]
    sample[1::2, 0, :200, 2] = (torch.rand(len(ids[1::2]), 1, generator=g) * 2 - 1) * kwargs["ang_vel_z"][1]
    clips[ids.to(lib.device)] = sample.to(lib.device)
    return lib


def stop_cost(v_world: torch.Tensor, cmd: torch.Tensor) -> torch.Tensor:
    # Smooth command gate. No penalty for takeoff, active yaw or driving. No global pose in the actor.
    moving = (cmd[..., :2] / 0.10).square().sum(-1) + (cmd[..., 2] / 0.20).square() + (cmd[..., 4] / 0.10).square()
    speed_sq = v_world[..., :2].square().sum(-1)
    return torch.exp(-moving) * (-torch.expm1(-speed_sq / 0.15**2) + 0.5 * (torch.sqrt(speed_sq + 0.01) - 0.1))


def install(trainer, weight: float, count: int) -> None:
    if weight < 0 or count < 0:
        raise ValueError("idle_weight and stop_clips must be nonnegative")
    lib = ref.command.CommandLib
    if count:
        lib.random_all_in_one = staticmethod(partial(stop_library, lib.random_all_in_one, count))

    class IdleMDP(trainer.UniversalMDP):
        def reward(self, S, f, a, a_prev, terms=False, include_term=True, a_prev2=None):
            result = super().reward(S, f, a, a_prev, terms=terms, include_term=include_term, a_prev2=a_prev2)
            penalty = self.control_dt * weight * stop_cost(S[2], self.cmd.cmd_at(f))
            if terms:
                return result[0] - penalty, dict(result[1], idle_cost=penalty)
            return result - penalty

    trainer.UniversalMDP = IdleMDP
