"""Optional oversampling of short J001 transitions inside RapidWM's ordinary replay."""

import torch


def indices(state: torch.Tensor, batch: int, quota: int, *, flight: bool = False) -> torch.Tensor:
    # Keep the uniform majority. Draw the remainder without replacement from extra candidates.
    # Only use the initial state: future failure or survival is never a selection signal.
    n = batch - quota
    x, y, z = state[n:, :3].unbind(-1)
    folded = (x < -64) & (z < 0.16)
    # Extend priority past the first step to include the first landing and the next approach.
    entry = (y > 49) & (x > -0.42) & (x < (3.0 if flight else 0.28)) & (state[n:, 7] > 0.15)
    priority = torch.rand_like(x) + (folded | entry).float()
    return torch.cat((torch.arange(n, device=x.device), n + priority.topk(quota, sorted=False).indices))


def freeze_norm(trainer) -> None:
    # Only freeze actor normalization for a warm start. WM and critic must still adapt to impacts.
    class FixedNormPolicy(trainer.Policy):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.obs_norm.max_count = self.goal_norm.max_count = 0.0

    trainer.Policy = FixedNormPolicy


def install(trainer, fraction: float, *, flight: bool = False) -> None:
    class FocusReplay(trainer.ReplayBuffer):
        def sample_windows(self, batch, window):
            data = super().sample_windows(2 * batch, window)
            pick = indices(data["s"][:, 0], batch, round(batch * fraction), flight=flight)
            return {k: v[pick] for k, v in data.items()}

        def sample_starts(self, batch, hist):
            start, history = super().sample_starts(3 * batch, hist)
            pick = indices(start["s"], batch, round(batch * fraction), flight=flight)
            return {k: v[pick] for k, v in start.items()}, {k: v[pick] for k, v in history.items()}

    trainer.ReplayBuffer = FocusReplay
