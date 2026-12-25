"""SHU P1 commands. All motion clocks count executed 100 Hz policy intervals, not physics substeps."""

from collections.abc import Callable, Mapping
from copy import deepcopy
from math import ceil, floor, isfinite, pi

import torch

from .shu_curriculum import BRAKE_REVERSE, COMBINED, DASH, N_KINDS, STRAIGHT, TURN, FlatCommandCurriculum
from .tensor_ops import slew_yaw_rate
from .training import command_rate, mutable

Criterion = Callable[[torch.Tensor, torch.Tensor, torch.Tensor], torch.Tensor]
_DT = 0.01


def matching_flat_transfer(proof: Mapping, commands: Mapping) -> dict | None:
    """Accept old flat proofs while comparing every command setting still in use."""
    saved = proof.get("commands")
    if not (
        proof.get("stage") == "p1-flat"
        and proof.get("all_full") is True
        and proof.get("fractions") == [1.0] * N_KINDS
        and isinstance(saved, Mapping)
    ):
        return None

    def active(settings):
        return {k: mutable(v) for k, v in settings.items() if k not in ("heading_kp", "heading_max_wz")}

    current = active(commands)
    return dict(proof, commands=current) if active(saved) == current else None


class ShuCommands:
    """One driver for flat or landing. ``prepare`` -> physics -> ``finish`` once per policy tick.

    Keep settings equal across transfer. Six buckets are the requested motion profiles; braking
    still has zero-translation semantics. From rest, a brake/reverse request first draws a real straight lead-in;
    never score a fictitious brake.
    ``value`` is the ACTUALLY issued [vx, 0, wz], after slew and birth restrictions.
    All phase/age arguments have shape (N,); age_steps=0 on the first interval after birth.
    """

    def __init__(
        self,
        settings: dict,
        count: int,
        device: str,
        *,
        flat: FlatCommandCurriculum | None = None,
        landing_metadata: dict | None = None,
        _fixed_mixed: bool = False,
        _route_settings: dict | None = None,
        _crossing: dict | None = None,
    ):
        if sum((flat is not None, landing_metadata is not None, _fixed_mixed)) != 1:
            raise ValueError("pass either flat curriculum or landing_metadata from a fully open p1-flat run")
        self.settings = {}
        for key in (
            "segment_probabilities",
            "segment_duration_s",
            "height_duration_s",
            "vx_range_m_s",
            "wz_range_rad_s",
            "dash_speed_abs_m_s",
            "height_range_m",
            "combined_wz_limit_rad_s",
            "linear_slew_m_s2",
            "angular_slew_rad_s2",
        ):
            v = settings[key]
            self.settings[key] = list(v) if isinstance(v, (list, tuple)) else v
        p = self.settings
        for key in (
            "vx_range_m_s",
            "wz_range_rad_s",
            "dash_speed_abs_m_s",
            "height_range_m",
            "segment_duration_s",
            "height_duration_s",
        ):
            lo, hi = p[key]
            if not (isfinite(lo) and isfinite(hi) and lo <= hi):
                raise ValueError(f"invalid {key} interval")
        if p["dash_speed_abs_m_s"][0] <= 0:
            raise ValueError("dash_speed_abs_m_s requires positive magnitudes")
        for key in ("segment_duration_s", "height_duration_s"):
            lo, hi = self._ticks(key)
            if lo <= 0 or lo > hi:
                raise ValueError(f"{key} must admit at least one positive 100 Hz duration")
        if not isfinite(p["combined_wz_limit_rad_s"]) or p["combined_wz_limit_rad_s"] <= 0:
            raise ValueError("combined_wz_limit_rad_s must be positive and finite")
        self.flat = flat
        self._rollout_fraction = flat.fraction.clone() if flat is not None else None
        if landing_metadata is not None and matching_flat_transfer(landing_metadata, settings) is None:
            raise ValueError("landing requires full p1-flat fractions and the same final command settings")
        self.value = torch.zeros(count, 3, device=device)
        self.prob = self.value.new_tensor(p["segment_probabilities"])
        if (
            self.prob.shape != (N_KINDS,)
            or not (torch.isfinite(self.prob) & (self.prob >= 0)).all()
            or self.prob.sum() <= 0
        ):
            raise ValueError("segment_probabilities must have six nonnegative finite weights with positive sum")
        if self.prob[BRAKE_REVERSE] > 0 and not (p["vx_range_m_s"][0] < 0 < p["vx_range_m_s"][1]):
            raise ValueError("brake/reverse needs bidirectional vx_range_m_s for an executable lead-in and reversal")
        self.target = torch.zeros_like(self.value)
        self.height = self.value.new_zeros(count, 1)
        self.height_target = torch.zeros_like(self.height)
        self.height_rate = self.value.new_zeros(count)
        self.kind = torch.zeros(count, device=device, dtype=torch.long)
        self.remaining = torch.zeros_like(self.kind)
        self.height_remaining = torch.zeros_like(self.kind)
        self.steps = torch.zeros_like(self.kind)
        self.fraction = torch.ones_like(self.height_rate)
        self.vx_active = torch.zeros_like(self.kind, dtype=torch.bool)
        self.wz_active = self.vx_active.clone()
        self.route = self.vx_active.clone()
        self.upstairs = self.route.clone()
        self.reverse_descent = self.route.clone()
        self.route_height_bounds = self.value.new_tensor(p["height_range_m"]).expand(count, 2).clone()
        self._route_open = self.vx_active.clone()
        self._route_settings = _route_settings
        self._crossing = _crossing
        self.up_gentle = self.route.clone()
        self.down_gentle = self.route.clone()
        self.straight_min_vx = torch.zeros_like(self.height_rate)
        self._route_ticks = None
        self.route_yaw_bounds = None if _route_settings is None else _route_settings.get("wz_range_rad_s")
        if _route_settings is not None:
            self.route_speed_bounds = self.value.new_tensor(_route_settings["vx_range_m_s"]).expand(count, 2).clone()
            if "resampling_time_s" in _route_settings:
                self._route_ticks = round(_route_settings["resampling_time_s"] / _DT)
        self._driving = self.vx_active.clone()
        self._recovering = self.vx_active.clone()
        self._air_limit = self.vx_active.clone()
        self._first_interval = self.vx_active.clone()
        self._brake_pending = self.vx_active.clone()
        self._whole_drive = self.vx_active.clone()
        self._height_held = self.vx_active.clone()
        self._issued = torch.zeros_like(self.value)
        self._transition_tail_vx_sum = torch.zeros_like(self.height_rate)
        self._error_sum = torch.zeros_like(self.value)
        self._magnitude_sum = torch.zeros_like(self.value)
        self._previous = torch.zeros_like(self.value)
        self._rates = (
            self.value.new_tensor([command_rate(p, "linear_slew_m_s2"), 0.0, command_rate(p, "angular_slew_rad_s2")])
            * _DT
        )
        self.free_limits = None  # (N, 2) absolute vx/wz caps looked up at the current world position

    @classmethod
    def for_mixed(
        cls, settings: dict, count: int, device: str, *, route: dict | None = None, crossing: dict | None = None
    ) -> "ShuCommands":
        """Fixed full-range free driver, plus independent route settings for route-labelled episodes."""
        return cls(settings, count, device, _fixed_mixed=True, _route_settings=route, _crossing=crossing)

    @property
    def zero_translation(self) -> torch.Tensor:
        return ~self.vx_active

    def begin_rollout(self) -> None:
        if self.flat is not None:
            self._rollout_fraction.copy_(self.flat.fraction)

    @property
    def reward_height_fraction(self) -> torch.Tensor:
        """Width annealing uses the rollout's bucket level, independent of command sampling."""
        return self.fraction if self._rollout_fraction is None else self._rollout_fraction[self.kind]

    def transfer_metadata(self) -> dict:
        """Portable checkpoint proof; never infer all_full from PPO iteration or the loaded network."""
        if self.flat is None:
            raise ValueError("only p1-flat can supply landing transfer metadata")
        fractions = self.flat.fraction.tolist()
        return dict(
            stage="p1-flat",
            all_full=all(f == 1 for f in fractions),
            fractions=fractions,
            commands=deepcopy(self.settings),
        )

    def _ticks(self, key: str) -> tuple[int, int]:
        lo, hi = self.settings[key]
        return ceil(lo * 100 - 1e-9), floor(hi * 100 + 1e-9)

    def _duration(self, ids: torch.Tensor, key: str) -> torch.Tensor:
        lo, hi = self._ticks(key)
        return torch.randint(lo, hi + 1, (len(ids),), device=ids.device)

    def _uniform(self, ids: torch.Tensor, key: str) -> torch.Tensor:
        lo, hi = self.settings[key]
        return lo + (hi - lo) * torch.rand(len(ids), device=ids.device)

    def _motion(self, ids: torch.Tensor) -> None:
        if not ids.numel():
            return
        if self._route_settings is not None:
            route_ids = ids[self.route[ids]]
            if route_ids.numel():
                lo, hi = self.route_speed_bounds[route_ids].unbind(-1)
                self.target[route_ids] = 0
                sample = torch.rand(len(route_ids), device=ids.device)
                speed = lo + (hi - lo) * sample
                if self.route_yaw_bounds is None:
                    self.target[route_ids, 0] = torch.where(self.reverse_descent[route_ids], -speed, speed)
                    self.kind[route_ids] = STRAIGHT
                else:
                    # Keep the chosen sign until a supported exit. Magnitude and height still resample.
                    floor = self.straight_min_vx[route_ids]
                    straight = floor != 0
                    low, high = self.route_yaw_bounds
                    turn_sample = torch.rand_like(speed)
                    yaw = low + (high - low) * turn_sample
                    if self._crossing is not None and "up_gentle_share" in self._crossing:
                        # The forward-only rows use (0, hi], including after release and during evaluation.
                        speed = torch.where(lo == 0, hi * (1 - sample), speed)
                        up = self.up_gentle[route_ids]
                        up_floor = self._crossing.get("up_min_speed_m_s", self._crossing["min_speed_m_s"])
                        floor = torch.where(up, up_floor, floor)
                        turn = 2 * turn_sample - 1
                        yaw = torch.where(up, turn * self._crossing["up_gentle_wz_max_rad_s"], yaw)
                        if "down_gentle_share" in self._crossing:
                            down = self.down_gentle[route_ids]
                            floor = torch.where(down, self._crossing["min_speed_m_s"], floor)
                            yaw = torch.where(down, turn * self._crossing["down_gentle_wz_max_rad_s"], yaw)
                    limit = torch.where(floor < 0, lo, hi)
                    signed_speed = floor + (limit - floor) * sample
                    self.target[route_ids, 0] = torch.where(floor != 0, signed_speed, speed)
                    self.target[route_ids, 2] = torch.where(straight, 0.0, yaw)
                    self.kind[route_ids] = torch.where(straight, STRAIGHT, COMBINED)
                self.remaining[route_ids] = (
                    self._duration(route_ids, "segment_duration_s") if self._route_ticks is None else self._route_ticks
                )
                self.steps[route_ids] = 0
                self._brake_pending[route_ids] = False
            ids = ids[~self.route[ids]]
            if not ids.numel():
                return
        k = torch.multinomial(self.prob, len(ids), replacement=True)
        incoming = self.value[ids, 0]
        # A transition needs an actual incoming velocity. Preserve the requested brake until the
        # lead-in has really executed, rather than relabeling zero-to-zero as a successful brake.
        k = torch.where(self._brake_pending[ids], BRAKE_REVERSE, k)
        needs_lead = (k == BRAKE_REVERSE) & (incoming == 0)
        self._brake_pending[ids] = needs_lead
        k = torch.where(needs_lead, STRAIGHT, k)
        self.kind[ids] = k
        f = self.flat.fraction[k] if self.flat is not None else torch.ones_like(incoming)
        self.fraction[ids] = f
        self.remaining[ids] = self._duration(ids, "segment_duration_s")
        self.steps[ids] = 0
        self._transition_tail_vx_sum[ids] = 0
        self._magnitude_sum[ids] = self._error_sum[ids] = 0
        self._whole_drive[ids] = True
        self.target[ids] = 0
        vx = self._uniform(ids, "vx_range_m_s") * f
        magnitude = self._uniform(ids, "dash_speed_abs_m_s") * f
        dash = torch.where(torch.rand_like(magnitude) < 0.5, magnitude, -magnitude)
        vx_lo, vx_hi = self.settings["vx_range_m_s"]
        reverse = (-incoming).clamp(vx_lo * f, vx_hi * f)
        reverse = torch.where(torch.rand_like(reverse) < 0.5, reverse, 0.0)
        self.target[ids, 0] = torch.where(
            k == DASH,
            dash,
            torch.where(k == BRAKE_REVERSE, reverse, torch.where((k == STRAIGHT) | (k == COMBINED), vx, 0.0)),
        )
        wz = self._uniform(ids, "wz_range_rad_s") * f
        limit = max(abs(v) for v in self.settings["wz_range_rad_s"]) * f
        scale = (self.settings["combined_wz_limit_rad_s"] / limit.clamp_min(torch.finfo(f.dtype).tiny)).clamp_max(1.0)
        self.target[ids, 2] = torch.where(k == TURN, wz, torch.where(k == COMBINED, wz * scale, 0.0))

    def _heights(self, ids: torch.Tensor) -> None:
        lo, hi = self.settings["height_range_m"]
        mid = (lo + hi) / 2
        u = torch.rand(len(ids), device=ids.device)
        free = mid + self.fraction[ids] * (lo + (hi - lo) * u - mid)
        route_lo, route_hi = self.route_height_bounds[ids].unbind(-1)
        self.height_target[ids, 0] = torch.where(self.route[ids], route_lo + (route_hi - route_lo) * u, free)
        duration = self._duration(ids, "height_duration_s")
        if self._route_ticks is not None:
            duration = torch.where(self.route[ids], self.remaining[ids], duration)
        self.height_remaining[ids] = duration

    def reset(
        self,
        ids: torch.Tensor,
        *,
        route: torch.Tensor | None = None,
        reverse_descent: torch.Tensor | None = None,
        upstairs: torch.Tensor | None = None,
        birth_height_bounds: torch.Tensor | None = None,
        route_speed_bounds: torch.Tensor | None = None,
        straight_min_vx: torch.Tensor | None = None,
        up_gentle: torch.Tensor | None = None,
        down_gentle: torch.Tensor | None = None,
    ) -> None:
        """True resets only. Route labels are set before the first motion sample."""
        if route is not None:
            if self._route_settings is None:
                raise ValueError("Route-labelled resets require mixed terrain route settings")
            self.route[ids] = self._route_open[ids] = route
        self.straight_min_vx[ids] = 0.0 if straight_min_vx is None else straight_min_vx
        self.up_gentle[ids] = False if up_gentle is None else up_gentle
        self.down_gentle[ids] = False if down_gentle is None else down_gentle
        self.reverse_descent[ids] = False if reverse_descent is None else self.route[ids] & reverse_descent
        self.upstairs[ids] = False if upstairs is None else self.route[ids] & upstairs
        if route_speed_bounds is not None:
            self.route_speed_bounds[ids] = route_speed_bounds
        if birth_height_bounds is not None:
            self.route_height_bounds[ids] = birth_height_bounds
        self.value[ids] = 0
        self._brake_pending[ids] = False
        self._first_interval[ids] = True
        self._driving[ids] = self.vx_active[ids] = self.wz_active[ids] = False
        self._motion(ids)
        self._heights(ids)
        self.height[ids] = self.height_target[ids]
        self.height_rate[ids] = 0

    def clamp_free_motion(self, command: torch.Tensor, ids=slice(None)) -> None:
        if self.free_limits is not None:
            vx, wz = self.free_limits[ids].unbind(-1)
            command[:, 0].clamp_(-vx, vx)
            command[:, 2].clamp_(-wz, wz)

    def _issue(self, ids: torch.Tensor) -> None:
        k = self.kind[ids]
        moving = (k == STRAIGHT) | (k == DASH) | (k == COMBINED) | ((k == BRAKE_REVERSE) & (self.target[ids, 0] != 0))
        turning = (k == TURN) | (k == COMBINED)
        rise = self._recovering[ids]
        route = self.route[ids]
        drive = self._driving[ids]
        route_open = self._route_open[ids] & drive
        self.vx_active[ids] = torch.where(route, route_open, moving) & ~rise
        self.wz_active[ids] = turning & ~rise & (~route | route_open)
        prev = self._previous[ids]
        target = self.target[ids]
        cmd = prev + (target - prev).clamp(-self._rates, self._rates)
        cmd[:, 2] = slew_yaw_rate(prev[:, 2], target[:, 2], self._rates[2])
        # A straight segment starts at zero yaw rate even immediately after a turn.
        cmd[:, 2].masked_fill_(~self.wz_active[ids], 0.0)
        air = self._air_limit[ids]
        cmd[:, 0] = torch.where(air, cmd[:, 0].clamp(-2.5, 2.5), cmd[:, 0])
        cmd[:, 2] = torch.where(air, cmd[:, 2].clamp(-pi / 2, pi / 2), cmd[:, 2])
        self.clamp_free_motion(cmd, ids)
        # Stair routes track signed body vx, never a world yaw (including in rewards).
        cmd[:, 1].masked_fill_(route, 0.0)
        self.value[ids] = torch.where((rise | (route & ~route_open))[:, None], 0.0, cmd)

    def prepare_reset_rows(
        self,
        ids: torch.Tensor,
        driving: torch.Tensor,
        recovering: torch.Tensor,
        air_birth: torch.Tensor,
        age_steps: torch.Tensor,
        *,
        route_open: torch.Tensor | None = None,
    ) -> None:
        """Issue the first observation after a subset reset on an already-prepared physics tick.

        Inputs other than ids are full (N,) vectors, just like prepare(). reset(ids) already
        sampled motion and set height=height_target, height_rate=0. No clocks, RNG or survivors
        are touched. A repeated call before the next true reset does not apply slew twice.
        """
        ids = ids[self._first_interval[ids]]
        if not ids.numel():
            return
        if route_open is not None:
            self._route_open[ids] = route_open[ids]
        drive, rise, air = driving[ids], recovering[ids], air_birth[ids]
        self._driving[ids], self._recovering[ids], self._height_held[ids] = drive, rise, rise | self.upstairs[ids]
        self._air_limit[ids] = air & (age_steps[ids] < 300)
        self._previous[ids] = torch.where(air[:, None], self.target[ids], self.value[ids])
        self._issue(ids)
        self._issued[ids] = torch.stack((self.value[ids, 0], self.value[ids, 2], self.height[ids, 0]), -1)
        self._whole_drive[ids] &= drive & ~rise
        self._first_interval[ids] = False

    def prepare(
        self,
        driving: torch.Tensor,
        recovering: torch.Tensor,
        air_birth: torch.Tensor,
        age_steps: torch.Tensor,
        *,
        route_open: torch.Tensor | None = None,
    ) -> None:
        """Before policy execution; recovering=True throughout release/rise; driving=False until handoff."""
        if route_open is not None:
            self._route_open.copy_(route_open)
        motion_due = self.remaining == 0
        self._motion(motion_due.nonzero().flatten())
        # A new bucket changes the range of the next height draw, not the timing of that draw.
        due = self.height_remaining == 0
        if self._route_ticks is not None:
            # A stair segment has one boundary for vx, yaw rate and height. Free driving keeps both clocks.
            due = torch.where(self.route, motion_due, due)
        self._height_held.copy_(recovering | self.upstairs)
        self._heights((due & ~self._height_held).nonzero().flatten())
        issued_height = torch.where(recovering[:, None], self.height, self.height_target)
        self.height_rate.copy_((issued_height[:, 0] - self.height[:, 0]) / _DT)
        self.height.copy_(issued_height)
        self._driving.copy_(driving)
        self._recovering.copy_(recovering)
        self._air_limit.copy_(air_birth & (age_steps < 300))
        # Air starts at a moving request, independent of sampled root speed. Apply the birth
        # cap in _issue; after the first interval, ordinary slew and segment resampling resume.
        self._previous.copy_(torch.where((air_birth & self._first_interval)[:, None], self.target, self.value))
        self._issue(torch.arange(len(driving), device=driving.device))
        self._first_interval.zero_()
        # Freeze the evidence for the interval. A post-physics handoff cannot rewrite its sampled commands.
        self._issued[:, 0], self._issued[:, 1], self._issued[:, 2] = (
            self.value[:, 0],
            self.value[:, 2],
            self.height[:, 0],
        )
        self._whole_drive &= driving & ~recovering

    def handoff(self, mask: torch.Tensor) -> None:
        """After event detection, BEFORE handing the same observation/reward to driving. No second timer tick."""
        ids = mask.nonzero().flatten()
        self._driving[ids], self._recovering[ids] = True, False
        self._issue(ids)

    def finish(
        self,
        actual: torch.Tensor,
        fell: torch.Tensor,
        interrupted: torch.Tensor,
        criterion: Criterion | None = None,
        *,
        invalid: torch.Tensor | None = None,
    ) -> None:
        """After one policy interval (before reset): actual = heading vx, body wz, ground-relative root z.

        External horizon at a natural segment end leaves that completed segment intact. A physical fall wins
        even on the last tick. invalid (e.g. numerical failure) always censors, even at the exact end;
        it is distinct from an ordinary external horizon. Never score a partial recovery/handoff fragment.
        criterion(kind[M], mean_abs_error[M,3], mean_abs_command[M,3]) -> bool[M], flat only.
        """
        self.remaining -= 1
        self.height_remaining -= (~self._height_held).long()
        self.steps += 1
        if self.flat is None:
            return
        error = (actual - self._issued).abs()
        self._error_sum += error  # keep full-interval numerical validity, including the braking transient
        tail_steps = round(1.0 / _DT)
        self._transition_tail_vx_sum += torch.where(self.remaining < tail_steps, error[:, 0], 0.0)
        self._magnitude_sum += self._issued.abs()
        at_end = self.remaining == 0
        # Nonfinite telemetry poisons the entire interval, even if a permissive criterion ignores that axis.
        bad = ~(torch.isfinite(self._error_sum).all(-1) & torch.isfinite(self._magnitude_sum).all(-1))
        if invalid is not None:
            bad |= invalid
        # Bad telemetry is not a physical failure. Record once at settlement/reset (not a fictitious early boundary).
        done = at_end | fell | interrupted
        if invalid is not None:
            done |= invalid
        ids = (done & self._whole_drive).nonzero().flatten()
        if not ids.numel():
            return
        ok = at_end[ids] & ~fell[ids] & ~bad[ids]
        passed = torch.zeros_like(ok)
        completed = ids[ok]
        if completed.numel():
            if criterion is None:
                raise ValueError("flat command segment success criterion is not calibrated")
            n = self.steps[completed, None]
            mean_error = self._error_sum[completed] / n
            transition = self.kind[completed] == BRAKE_REVERSE
            mean_error[:, 0] = torch.where(
                transition, self._transition_tail_vx_sum[completed] / n[:, 0].clamp_max(tail_steps), mean_error[:, 0]
            )
            passed[ok] = criterion(self.kind[completed], mean_error, self._magnitude_sum[completed] / n)
        self.flat.record(
            self.kind[ids],
            self.fraction[ids],
            ok,
            passed,
            fell[ids] & ~bad[ids],
            bad[ids] | (interrupted[ids] & ~at_end[ids]),
        )
        self._whole_drive[ids] = False
