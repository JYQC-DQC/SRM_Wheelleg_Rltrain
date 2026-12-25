"""Direction-specific stair progression and the original per-environment checkpoint format."""

from math import isclose, isfinite
from warnings import warn

import torch


def _direction_tables(settings: dict, device: str | torch.device) -> tuple[torch.Tensor, torch.Tensor]:
    up, down = (settings["stair_levels"][key] for key in ("up", "down"))
    maximum = torch.tensor([len(up), len(down), len(down)], device=device) - 1
    lip_probability = torch.zeros(3, settings["rows"], device=device)
    for task, levels in enumerate((up, down, down)):
        lip_probability[task, : len(levels)] = torch.tensor(
            [level["lip_probability"] for level in levels], device=device
        )
    return maximum, lip_probability


class PerEnvStairCurriculum:
    """Independent rows per environment and direction, settled only at reset."""

    directions = ("up", "down", "reverse_down")
    _practice_names = (
        "up/random",
        "up/straight",
        "down/random",
        "down/straight",
        "down/lip_replay",
        "up/gentle",
        "down/gentle",
    )

    def __init__(self, settings: dict, count: int, device: str | torch.device) -> None:
        self.maximum, self.lip_probability = _direction_tables(settings, device)
        # Keep the archived third column for old checkpoints, without publishing a stale task.
        if "wz_range_rad_s" in settings["route"]:
            self.directions = ("up", "down")
        first = settings["curriculum"]["max_init_level"]
        if type(first) is not int or first < 0:
            raise ValueError("terrain.curriculum.max_init_level must be a nonnegative integer")
        initial = self.maximum.clamp_max(first) + 1
        self.levels = (torch.rand(count, 3, device=device) * initial).long()
        self._half_tile = settings["tile_size_m"][0] / 2
        self._counts = torch.zeros(3, 3, dtype=torch.long, device=device)
        crossing = settings["curriculum"].get("crossing", {})
        self._lip_rows = crossing.get("down_lip_levels", ())
        self._metric_names = tuple(f"StairPractice/{name}" for name in self._practice_names)
        if self._lip_rows:
            self._metric_names += ("StairDetail/up/slow_start", "StairDetail/up/fast_start")
            detail = ("forward_straight", "reverse_straight", "lip_static", "lip_moving")
            self._metric_names += tuple(f"StairDetail/down/{name}" for name in detail)
            self._metric_names += tuple(f"StairDetail/down/lip_lv{row}" for row in self._lip_rows)
        self._practice = torch.zeros(len(self._metric_names), 2, dtype=torch.long, device=device)

    def update(
        self, ids: torch.Tensor, tasks: torch.Tensor, displacement: torch.Tensor, tracking: torch.Tensor
    ) -> None:
        """All inputs align to the finished ids. Displacement is final distance from the tile center in metres."""
        # Fudan Upstairs v2, legged_robot.py _update_terrain_curriculum. SHU draws a fresh profile at every reset.
        passed = displacement > self._half_tile
        self._apply_grades(ids, tasks, passed, ~passed & (tracking < 0.4))

    def grade_crossing(
        self,
        ids,
        tasks,
        arrived,
        straight,
        lip_replay,
        tracking,
        *,
        up_gentle=None,
        down_gentle=None,
        straight_vx=None,
        birth_vx=None,
        rows=None,
        lip_static=None,
    ):
        """Only current-row attempts change levels. A confirmed crossing survives a later turn."""
        # Replay is outside grading, even if the sampled row happens to match the current level.
        group = torch.where(lip_replay, 4, tasks * 2 + straight.long())
        if up_gentle is not None:
            # Gentle turns are a distinct practice group, graded like random commands.
            group = torch.where(up_gentle, 5, group)
            straight = straight & ~up_gentle
        if down_gentle is not None:
            group = torch.where(down_gentle, 6, group)
            straight = straight & ~down_gentle
        membership = group[:, None] == torch.arange(len(self._practice_names), device=ids.device)
        if self._lip_rows:
            # Detail groups overlap the aggregates. Never count them again for grading.
            ordinary = (tasks == 1) & straight & ~lip_replay
            ascent = (tasks == 0) & (straight | up_gentle)
            detail = (
                ascent & (birth_vx < 1.5),
                ascent & (birth_vx >= 1.5),
                ordinary & (straight_vx > 0),
                ordinary & (straight_vx < 0),
                lip_replay & lip_static,
                lip_replay & ~lip_static,
                *(lip_replay & (rows == row) for row in self._lip_rows),
            )
            membership = torch.cat((membership, torch.stack(detail, dim=1)), dim=1)
        self._practice[:, 0] += membership.sum(0)
        self._practice[:, 1] += (membership & arrived[:, None]).sum(0)
        passed = arrived & ~lip_replay
        down = straight & ~arrived & ~lip_replay & (tracking < 0.4)
        self._apply_grades(ids, tasks, passed, down, exclude=lip_replay)

    def _apply_grades(self, ids, tasks, passed, down, *, exclude=None):
        limit = self.maximum[tasks]
        level = (self.levels[ids, tasks] + passed.long() - down.long()).clamp_min_(0)
        replay = (torch.rand(len(ids), device=ids.device) * (limit + 1)).long()
        self.levels[ids, tasks] = torch.where(level > limit, replay, level)
        # Rollout telemetry never feeds back into the row update.
        membership = tasks[:, None] == torch.arange(3, device=tasks.device)
        if exclude is not None:
            membership &= ~exclude[:, None]
        self._counts += (membership[:, :, None] & torch.stack((passed, down, ~(passed | down)), 1)[:, None, :]).sum(0)

    def metrics(self) -> dict[str, torch.Tensor]:
        """Drain directional outcomes since the last log, including all graded rows."""
        wins, losses, neutral = self._counts.unbind(1)
        self._counts = torch.zeros_like(self._counts)
        attempts = wins + losses
        fields = (
            ("level", self.levels.float().mean(0)),
            ("max_level", self.levels.amax(0)),
            ("top_fraction", (self.levels == self.maximum).float().mean(0)),
            ("attempts", attempts),
            ("neutral", neutral),
        )
        result = {
            f"Curriculum/{name}_{field}": data[i] for i, name in enumerate(self.directions) for field, data in fields
        }
        for name, (total, passed) in zip(self._metric_names, self._practice.tolist(), strict=True):
            if total:
                prefix = f"{name}/"
                result[prefix + "attempts"] = total
                result[prefix + "completions"] = passed
                result[prefix + "completion_rate"] = passed / total
        self._practice = torch.zeros_like(self._practice)
        for i, n in enumerate(attempts[: len(self.directions)].tolist()):
            if n:
                result[f"Curriculum/{self.directions[i]}_success_rate"] = wins[i] / n
        return result

    def state_dict(self) -> dict[str, torch.Tensor]:
        return {"levels": self.levels.clone()}

    def load_state_dict(self, state: dict[str, torch.Tensor]) -> None:
        if "levels" in state:
            levels = state["levels"]
            if levels.ndim == 1:
                if (levels < 0).any() or (levels > self.maximum.max().to(levels.device)).any():
                    raise ValueError("legacy stair levels exceed configured rows")
                levels = torch.minimum(levels[:, None], self.maximum.to(levels.device))
        elif "frontier" in state and state["frontier"].shape == (3,):
            # Previous direction-wide checkpoint: only the unlocked row was persistent.
            levels = state["frontier"][None, :].expand_as(self.levels)
        else:
            raise ValueError("expected saved stair levels or directional frontier")
        if levels.dtype != torch.long or levels.ndim != 2 or levels.shape[1] != 3 or not levels.shape[0]:
            raise ValueError("stair levels must have nonempty int64 shape (num_envs, 3)")
        if ((levels < 0) | (levels > self.maximum.to(levels.device))).any():
            raise ValueError("stair levels exceed configured rows")
        if levels.shape[0] != self.levels.shape[0]:
            # Frozen encoder collection can run 8192 envs from an 8096-env PPO snapshot.
            # Preserve the joint distribution of the three rows by resizing whole triples.
            n = self.levels.shape[0]
            levels = levels[torch.arange(n, device=levels.device) * levels.shape[0] // n]
        self.levels.copy_(levels)
        self._counts.zero_()
        self._practice.zero_()


class DirectionalStairCurriculum:
    """Grade current-level attempts only, independently for each direction."""

    directions = ("up", "down", "reverse_down")
    _saved = ("frontier", "attempts", "successes", "neutral", "low_windows", "last_rate")

    def __init__(self, settings: dict, device: str | torch.device) -> None:
        cfg = settings["curriculum"]
        self.minimum = cfg["min_attempts"]
        self.low_limit = cfg["demote_consecutive_windows"]
        self.promote = cfg["promote_success_rate"]
        self.demote = cfg["demote_success_rate"]
        self.replay = cfg["replay_weights"]
        if not all(type(n) is int and n > 0 for n in (self.minimum, self.low_limit)):
            raise ValueError("terrain.curriculum min_attempts and demote_consecutive_windows must be positive integers")
        if not 0 <= self.demote < self.promote <= 1:
            raise ValueError("terrain.curriculum requires 0 <= demote_success_rate < promote_success_rate <= 1")
        if len(self.replay) != 3 or min(self.replay) < 0 or self.replay[0] <= 0 or not isclose(sum(self.replay), 1):
            raise ValueError(
                "terrain.curriculum.replay_weights needs three shares totaling 1 with positive current share"
            )

        self.maximum, self.lip_probability = _direction_tables(settings, device)
        self.frontier = torch.zeros_like(self.maximum)
        self.attempts = torch.zeros_like(self.maximum)
        self.successes = torch.zeros_like(self.maximum)
        self.neutral = torch.zeros_like(self.maximum)
        self.low_windows = torch.zeros_like(self.maximum)
        self.last_rate = torch.zeros_like(self.maximum, dtype=torch.float32)
        # Old episodes must never grade a new level, even after a promotion followed by demotion.
        self.revision = torch.zeros_like(self.maximum)

    def sample(self, tasks: torch.Tensor) -> torch.Tensor:
        level = self.frontier[tasks]
        bucket, pick = torch.rand((2, len(tasks)), device=tasks.device)
        recent = level - 1 - (pick * 2).long()
        older = (pick * (level - 2)).long()
        # If there is no older history, use the whole unlocked replay pool.
        replay = torch.where((level <= 2) | (bucket < self.replay[0] + self.replay[1]), recent, older)
        return torch.where(bucket < self.replay[0], level, replay.clamp_min(0))

    def update(self, tasks: torch.Tensor, passed: torch.Tensor, tracking: torch.Tensor) -> None:
        # Preserve both strict Fudan comparisons. A hold is neither a promotion nor a demotion vote.
        membership = tasks[:, None] == torch.arange(3, device=tasks.device)
        decided = passed | (tracking < 0.4)
        self.successes += (membership & passed[:, None]).sum(0)
        self.attempts += (membership & decided[:, None]).sum(0)
        self.neutral += (membership & ~decided[:, None]).sum(0)
        # Settle the whole reset batch together to avoid ordering the environments by ID.
        ready = self.attempts >= self.minimum
        rate = self.successes / self.attempts.clamp_min(1)
        self.last_rate.copy_(torch.where(ready, rate, self.last_rate))
        self.low_windows.copy_(torch.where(ready, (self.low_windows + 1) * (rate < self.demote), self.low_windows))
        up = ready & (rate >= self.promote)
        down = ready & (self.low_windows >= self.low_limit)
        new = torch.minimum((self.frontier + up.long() - down.long()).clamp_min(0), self.maximum)
        self.revision += (new != self.frontier).long()
        self.frontier.copy_(new)
        self.low_windows.masked_fill_(down, 0)
        for count in (self.attempts, self.successes, self.neutral):
            count.masked_fill_(ready, 0)

    def metrics(self) -> dict[str, torch.Tensor]:
        rate = torch.where(self.attempts > 0, self.successes / self.attempts.clamp_min(1), self.last_rate)
        fields = (
            ("level", self.frontier),
            ("attempts", self.attempts),
            ("success_rate", rate),
            ("neutral", self.neutral),
            ("low_windows", self.low_windows),
            ("last_window_rate", self.last_rate),
        )
        return {
            f"Curriculum/{name}_{field}": data[i] for i, name in enumerate(self.directions) for field, data in fields
        }

    def state_dict(self) -> dict[str, torch.Tensor]:
        return {key: getattr(self, key).clone() for key in self._saved}

    def load_state_dict(self, state: dict[str, torch.Tensor]) -> None:
        if "levels" in state:
            warn(
                "Legacy per-environment stair levels cannot map to directional courses. Restarting all at Lv0.",
                UserWarning,
                stacklevel=2,
            )
            for key in self._saved:
                getattr(self, key).zero_()
            return
        for key in self._saved:
            target = getattr(self, key)
            if key not in state or state[key].shape != target.shape or state[key].dtype != target.dtype:
                raise ValueError(f"invalid directional stair checkpoint field {key}")
            if not (torch.isfinite(state[key]) & (state[key] >= 0)).all():
                raise ValueError(f"invalid directional stair checkpoint value {key}")
        if (state["frontier"] > self.maximum.to(state["frontier"].device)).any():
            raise ValueError("directional stair checkpoint exceeds the configured rows")
        if (state["successes"] > state["attempts"]).any() or (state["last_rate"] > 1).any():
            raise ValueError("inconsistent directional stair success counts")
        for key in self._saved:
            getattr(self, key).copy_(state[key])


class StairRowCurriculum:
    def __init__(
        self,
        num_envs: int,
        rows: int,
        tile_length: float,
        device: str | torch.device,
        *,
        generator: torch.Generator | None = None,
    ) -> None:
        if rows < 1:
            raise ValueError("rows must be positive")
        if not isfinite(tile_length) or tile_length <= 0:
            raise ValueError("tile_length must be finite and positive (meters)")
        self.rows = rows
        self._half_tile = tile_length / 2
        self._generator = generator
        self.levels = torch.randint(min(6, rows), (num_envs,), device=device, generator=generator)

    def update(
        self,
        env_ids: torch.Tensor,
        displacement: torch.Tensor,
        tracking_fraction: torch.Tensor,
    ) -> torch.Tensor:
        """Settle unique finished IDs; return their new rows in ID order.

        All inputs are aligned 1-D tensors on the curriculum device. Displacement is
        horizontal distance in meters. Route completion is a diagnostic, not an input.
        """
        up = displacement > self._half_tile
        down = (tracking_fraction < 0.4) & ~up
        levels = (self.levels[env_ids] + up.long() - down.long()).clamp_min_(0)
        # Entering the highest row is not a clear; promotion from it triggers replay only.
        replay = (levels >= self.rows).nonzero(as_tuple=True)[0]
        levels[replay] = torch.randint(self.rows, replay.shape, device=levels.device, generator=self._generator)
        self.levels[env_ids] = levels
        return levels

    def state_dict(self) -> dict[str, torch.Tensor]:
        return {"levels": self.levels.clone()}

    def load_state_dict(self, state: dict[str, torch.Tensor]) -> None:
        levels = state["levels"]  # Older checkpoints may also include an unused tower-unlock flag.
        if levels.shape != self.levels.shape:
            raise ValueError("stair-row checkpoint must match the number of environments")
        if levels.dtype != torch.long:
            raise ValueError("stair-row checkpoint requires integer levels")
        if ((levels < 0) | (levels >= self.rows)).any():
            raise ValueError("stair-row checkpoint levels are outside the configured rows")
        self.levels.copy_(levels)
