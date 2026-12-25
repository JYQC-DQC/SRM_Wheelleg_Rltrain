"""GPU telemetry for the assigned pyramid, independent of row grading and reward."""

from math import ceil, radians

import torch

from .stair_layout import natural_pyramid_layout, stair_geometry

_ENCODER_STATES = ("flat", "stair_approach", "stair_impact_window", "stair_stuck", "stair_airborne", "stair_landing")
_PEAKS = ("pitch_rad", "pitch_rate_rad_s", "wheel_speed_rad_s", "leg_torque_nm", "wheel_torque_nm")


class StairMeasurements:
    """Labels cover the assigned staircase only. Free-map and post-route driving are not flat replay."""

    def __init__(self, count, device, terrain, dt, radius, electrical_limit):
        self.dt, self.radius, self.electrical_limit = dt, radius, electrical_limit
        self.bidirectional = "wz_range_rad_s" in terrain.get("route", {})
        self.stable_ticks = ceil(0.05 / dt - 1e-8)
        # The ascent starts inside the inverted tower. A descent lip precedes its main vertical edge.
        table = []
        for name in ("pyramid_down", "pyramid_up"):
            for lip in (False, True):
                depth = terrain["stair_lip"]["width_m"] if lip else 0.0
                rows = []
                for i in range(terrain["rows"]):
                    g = stair_geometry(terrain, name, i)
                    layout = natural_pyramid_layout(
                        terrain["tile_size_m"], g, down=name == "pyramid_down", lip_width_m=depth
                    )
                    edges = layout.riser_half_widths_m
                    rows.append((edges[-1], g["step_width_m"], len(edges), layout.platform_half_width_m))
                table.append(rows)
        self.table = torch.tensor(table, device=device)
        max_steps = max(row[2] for rows in table for row in rows)
        self.levels = torch.arange(1, max_steps + 1, device=device)
        self.route = torch.full((count,), -1, dtype=torch.long, device=device)
        self.flat = torch.zeros(count, device=device, dtype=torch.bool)
        self.active = self.flat.clone()
        self.origin = torch.zeros(count, 2, device=device)
        self.geometry = torch.ones(count, 4, device=device)
        self.first, self.width, self.count, self.deck = self.geometry.unbind(-1)
        self.counters = torch.zeros(count, 12, device=device)
        (
            self.duration,
            self.best,
            self.since_edge,
            self.approach_vx,
            self.approach_cmd,
            self.in_air,
            self.stable,
            self.recovery,
            self.saturated,
            self.motor_ticks,
            self.last_impact,
            self.next_edge,
        ) = self.counters.unbind(-1)
        self.flags = torch.zeros(count, 4, dtype=torch.bool, device=device)
        self.airborne, self.landing, self.stuck, self.second_reached = self.flags.unbind(-1)
        self.peaks = torch.zeros(count, len(_PEAKS), device=device)
        self._encoder = self._ended = None

    def reset(self, ids, route, lip, row, origin_xy, flat_replay):
        self.route[ids] = route
        self.flat[ids] = flat_replay
        self.active[ids] = route >= 0
        self.origin[ids] = origin_xy
        self.geometry[ids] = self.table[(route > 0).long() * 2 + lip.long(), row]
        self.flags[ids] = False
        self.counters[ids] = 0
        self.peaks[ids] = 0
        self.next_edge[ids] = self.deck[ids]
        self.last_impact[ids] = -1

    def motor_limits(self, requested, limited, wheels):
        """Fraction of pre-completion physics ticks clipped by PD, signed DC or wheel current limits."""
        clipped = (requested != limited).any(-1) | (limited[:, wheels].abs() > self.electrical_limit).any(-1)
        self.saturated += clipped & self.active
        self.motor_ticks += self.active

    def step(self, s, legs, vx_cmd, completed, invalid, stuck):
        # Concentric squares use the infinity norm, including oblique and reverse descents.
        active = self.active & ~invalid
        self.duration += active
        distance = (s["wheel_position_w"][:, :, :2] - self.origin[:, None]).abs().amax(-1)
        back, front = distance.amin(-1), distance.amax(-1)
        near = active & (front + self.radius >= self.next_edge)
        first = near & (self.since_edge == 0)
        # Prevent cancellation between forward and reverse samples, but retain wrong-way velocity.
        vx = s["velocity"][:, 0]
        if self.bidirectional:
            vx = vx * vx_cmd.sign()
            vx_cmd = vx_cmd.abs()
        self.approach_vx.copy_(torch.where(first, vx, self.approach_vx))
        self.approach_cmd.copy_(torch.where(first, vx_cmd, self.approach_cmd))
        self.since_edge += active & (first | (self.since_edge > 0))
        self.last_impact.copy_(torch.where(near, self.duration, self.last_impact))
        self.next_edge += near * self.width
        self.next_edge.masked_fill_(self.next_edge > self.deck + (self.count - 1) * self.width + 1e-4, torch.inf)
        self.second_reached |= near & ~first

        both = s["wheel_contact"].all(-1)
        supported = active & both
        steps = ((back - self.first) / self.width + 1).floor().clamp_min_(0).minimum(self.count)
        self.best.copy_(torch.where(supported, self.best.maximum(steps), self.best))
        self.landing.copy_(active & self.airborne & s["wheel_contact"].any(-1))
        self.airborne.copy_(active & ~s["wheel_contact"].any(-1))
        self.stuck.copy_(stuck)
        self.in_air += self.airborne
        pitch, rate = s["pitch"].abs(), s["angular_velocity"][:, 1].abs()
        # First double support on the first tread held quietly for 50 ms, before approaching edge two.
        stable = supported & (steps == 1) & ~self.second_reached & (pitch < radians(10)) & (rate < 1)
        self.stable.copy_(torch.where(stable, self.stable + 1, 0))
        recovered = (self.stable == self.stable_ticks) & (self.recovery == 0)
        self.recovery.copy_(torch.where(recovered, self.since_edge, self.recovery))
        values = torch.stack(
            (
                pitch,
                rate,
                s["wheel_velocity"].abs().amax(-1),
                s["torque"][:, legs].abs().amax(-1),
                s["wheel_torque"].abs().amax(-1),
            ),
            -1,
        )
        self.peaks.copy_(self.peaks.maximum(torch.where((active & (self.since_edge > 0))[:, None], values, 0)))
        self.active &= ~completed & ~invalid

    @torch.no_grad()
    def encoder(self, estimate, truth):
        """Use the actual pre-action prediction at this observation. Labels may overlap."""
        error = (estimate - truth).abs()
        impact = (self.last_impact >= 0) & ((self.duration - self.last_impact) * self.dt < 0.1)
        route = self.active
        masks = torch.stack(
            (
                self.flat,
                route & (self.since_edge == 0),
                route & impact,
                route & self.stuck,
                route & self.airborne,
                route & self.landing,
            )
        )
        masks &= error.isfinite()[None]
        totals = torch.stack((masks.sum(1), torch.where(masks, error[None], 0).sum(1)))
        if self._encoder is None:
            self._encoder = totals
        else:
            self._encoder += totals

    def end(self, ids, terminated, timeout, physical, numeric, completed, stuck):
        # Exclude invalid/numerical resets and non-routes. Later failures don't negate an arrival.
        valid = ((physical | (timeout & ~terminated)) & ~numeric)[ids]
        group = torch.where(valid, self.route[ids], -1)
        reached, recovered = self.since_edge[ids] > 0, self.recovery[ids] > 0
        done = completed[ids]
        counts = torch.stack(
            (
                torch.ones_like(done),
                reached,
                self.best[ids],
                done,
                stuck[ids],
                physical[ids] & ~done,
                timeout[ids] & ~done & ~physical[ids],
                self.duration[ids] * done,
                self.in_air[ids],
                self.approach_vx[ids],
                self.approach_cmd[ids],
                recovered,
                self.recovery[ids],
                self.saturated[ids],
                self.motor_ticks[ids],
            ),
            1,
        )
        values = torch.cat(
            (counts, self.peaks[ids], self.count[ids, None] >= self.levels, self.best[ids, None] >= self.levels), 1
        )
        if self._ended is None:
            self._ended = values.new_zeros(4, values.shape[1])
        self._ended.index_add_(0, group + 1, values)

    def take(self, routes):
        out = {}
        if self._encoder is not None:
            samples, errors = self._encoder.tolist()
            self._encoder = None
            for state, n, error in zip(_ENCODER_STATES, samples, errors, strict=True):
                if n:
                    out[f"Encoder/{state}_vx_mae_m_s"] = error / n
                    out[f"Encoder/{state}_samples"] = int(n)
        if self._ended is None:
            return out
        for name, row in zip(routes, self._ended[1:].tolist(), strict=True):
            n, reached, best, done, stuck, falls, timeouts, duration, air, vx, cmd, rec, rec_ticks, sat, ticks = row[
                :15
            ]
            if not n:
                continue
            prefix = f"Stairs/{name}/"
            out.update(
                {
                    prefix + k: v / n
                    for k, v in (
                        ("reach_first_step_rate", reached),
                        ("mean_steps_cleared", best),
                        ("full_route_success_rate", done),
                        ("stuck_rate", stuck),
                        ("fall_before_finish_rate", falls),
                        ("timeout_before_finish_rate", timeouts),
                        ("airborne_s_mean", air * self.dt),
                    )
                }
            )
            out[prefix + "attempts"] = int(n)
            if ticks:
                out[prefix + "motor_clip_fraction"] = sat / ticks
            if done:
                out[prefix + "completion_time_s"] = duration * self.dt / done
            if reached:
                out[prefix + ("approach_along_cmd_m_s" if self.bidirectional else "approach_vx_m_s")] = vx / reached
                out[prefix + ("approach_abs_cmd_m_s" if self.bidirectional else "approach_cmd_m_s")] = cmd / reached
                out[prefix + "first_recovery_rate"] = rec / reached
                for i, key in enumerate(_PEAKS):
                    out[prefix + "mean_peak_" + key] = row[15 + i] / reached
            if rec:
                out[prefix + "first_recovery_s"] = rec_ticks * self.dt / rec
            steps = row[15 + len(_PEAKS) :]
            k = len(steps) // 2
            for i, eligible in enumerate(steps[:k]):
                if eligible:
                    out[prefix + f"step_{i + 1}_attempts"] = int(eligible)
                    out[prefix + f"step_{i + 1}_success_rate"] = steps[k + i] / eligible
        self._ended = None
        return out
