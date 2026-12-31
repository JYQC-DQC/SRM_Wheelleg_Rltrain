"""Training-only changes for descent transitions and causal button duration diversity."""

import random

import torch

from shu_train.world_model import focus, reference, stairs


def both_directions(state: torch.Tensor, batch: int, quota: int, *, flight: bool = False) -> torch.Tensor:
    # Like the original focus replay, the uniform part never depends on the future outcome.
    # Both descending modes travel toward decreasing world x, regardless of the sign of body vx.
    n = batch - quota
    x, y, z = state[n:, :3].unbind(-1)
    folded = (x < -64) & (z < 0.16)
    inside = (y > 49) & (x > -0.42) & (x < (3.1 if flight else 0.28))
    priority = torch.rand_like(x) + (folded | (inside & (state[n:, 7].abs() > 0.15))).float()
    return torch.cat((torch.arange(n, device=x.device), n + priority.topk(quota, sorted=False).indices))


def descent_commands(clips: torch.Tensor, *, edge_band: bool = False) -> torch.Tensor:
    clips = clips.view(3, stairs.PER_DIRECTION, -1, 5)
    # Include slower forward drop-offs and the actual test command in addition to the full fast pool.
    clips[1, ::3, :, 0] *= 0.70
    for i in (1, 2):
        clips[i, 2::6, :, 0] = 1.5 if i == 1 else -1.5
        clips[i, 2::6, :, 3] = 0.24
    if edge_band:
        # The 90-case probe found forward completions near 1 m/s at 30 cm.
        # Reverse made most progress near -2 m/s. Keep the stops and standard ±1.5 clips.
        forward = [(1.0, 0.30), (1.05, 0.295), (1.0, 0.30), (1.12, 0.285)]
        reverse = [(-2.0, 0.24), (-1.95, 0.25), (-2.0, 0.30), (-1.90, 0.28)]
        for direction, pairs in enumerate((forward, reverse), 1):
            for slot, (vx, height) in enumerate(pairs):
                segment = clips[direction, 3 + 6 * slot]
                segment[:, 0] = vx
                segment[:, 3] = height
    return clips.flatten(0, 1)


def install_descent(*, edge_band: bool = False) -> None:
    original = stairs.commands
    stairs.commands = lambda seed: descent_commands(original(seed), edge_band=edge_band)
    focus.indices = both_directions


def install_crouch(seed: int, minimum: int) -> None:
    # 50 Hz commands are repeated twice at the 100 Hz control rate. Keep a 45-frame pulse and
    # retain half of native pulses for unchanged evaluation, Sim2Sim and exported controllers.
    original = reference.command.inject_jump_pulse
    rng = random.Random(seed + 811)

    def pulse(*args, **kwargs):
        steps = 10 if rng.random() < 0.5 else rng.randrange(minimum, 10)
        return original(*args, **kwargs, crouch_steps=steps, land_steps=29 - steps)

    reference.command.inject_jump_pulse = pulse
