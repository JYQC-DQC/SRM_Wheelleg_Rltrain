"""Deterministic online J001 flat-ground screening. The actor never sees future button presses."""

import argparse
import json
from importlib import import_module
from pathlib import Path
from statistics import mean

import mujoco
import numpy as np
import torch

from . import j001
from . import reference as ref

STEPS = 500  # 5 seconds at 100 Hz
BRAKE = 200


def _suite(cfg, nominal: float, jump: dict) -> dict[str, torch.Tensor]:
    cases = {}

    def add(name, height=nominal):
        clip = torch.zeros(STEPS, 5)
        clip[:, 3] = height
        cases[name] = clip
        return clip

    add("idle_low", 0.16)
    add("idle_nominal")
    add("idle_high", 0.28)
    wave = add("height_wave")
    wave[:, 0] = 1.2
    wave[:, 3] += 0.08 * torch.sin(torch.arange(STEPS) * (torch.pi / 100))
    for sign in (-1, 1):
        for speed in (1.5, 2.8):
            vx = speed * sign
            add(f"brake_{vx}")[:BRAKE, 0] = vx
            turn = add(f"turn_{vx}", 0.18 if speed < 2 else 0.26)
            turn[:360, 0] = vx
            turn[120:200, 2] = 3.0 * sign
            turn[200:280, 2] = -3.0 * sign
        add(f"spin_{sign}")[50:300, 2] = 10.0 * sign
    for vx in (0.0, 2.5):
        for label, peak in zip(("low", "high"), jump["peak_range"], strict=True):
            clip = add(f"jump_{label}_{vx}")
            clip[:, 0] = vx
            pulse = torch.zeros(60, 5)
            n = ref.command.inject_jump_pulse(
                pulse, 0, nominal, peak, h_crouch=jump["h_crouch"], h_land=jump["h_land"], air_steps=jump["air_steps"]
            )
            clip[120 : 120 + 2 * n, 3:] = pulse[:n, 3:].repeat_interleave(2, dim=0)
    c = cfg.commands
    for name, segment in zip(
        ref.NAMES, ref.sequences(c.vx_range[1], c.wz_range[1], c.height_range, jump, None), strict=True
    ):
        block = segment.repeat_interleave(2, dim=0)
        cases[name] = torch.cat((block, block[-1:].expand(STEPS - len(block), -1)))
    return cases


def _first_hold(mask: np.ndarray, frames: int) -> int | None:
    if len(mask) < frames:
        return None
    indices = np.flatnonzero(np.lib.stride_tricks.sliding_window_view(mask, frames).all(-1))
    return int(indices[0]) if indices.size else None


def _brake(state: np.ndarray, fell: bool) -> dict:
    # Include the state at the zero-command edge. Reject policies that never drove up to speed.
    state = state.astype(np.float64)
    distance = np.linalg.norm(state[:, :2] - state[0, :2], axis=1)
    speed = np.linalg.norm(state[:, 7:9], axis=1)
    stop = None if fell or speed[0] < 0.5 else _first_hold(speed < 0.10, 20)
    return dict(
        entry_speed_m_s=float(speed[0]),
        brake_missed=stop is None,
        brake_time_s=3.0 if stop is None else stop / 100,
        brake_distance_m=max(3.0, float(distance.max())) if stop is None else float(distance[: stop + 1].max()),
    )


def _jump(samples: np.ndarray, target: float, fell: bool) -> dict:
    # 500 Hz, first sample at the press. A brief wheel bounce alone is not a jump.
    if not np.isfinite(samples).all():
        samples = np.zeros_like(samples)
    height, vz, clearance, grounded, supported, up = samples.T
    flying = (clearance > 0.01) & ~grounded.astype(bool)
    start = _first_hold(flying, 15)
    missed = start is None or start > 300 or bool(vz[start] <= 0)
    touch = None if missed else _first_hold(grounded[start:].astype(bool), 1)
    stable = supported.astype(bool) & (up >= np.cos(np.deg2rad(15))) & (np.abs(vz) < 0.25)
    settled = None if touch is None else _first_hold(stable[start + touch : 1000], 75)
    peak = 0.0 if missed else float(height[start : start + (touch or 500)].max())
    return dict(
        target_m=target,
        jump_missed=missed,
        jump_latency_s=0.60 if missed else start / 500,
        peak_m=peak,
        rise_m=None if missed else peak - float(height[0]),
        jump_mae_m=abs(peak - target),
        landing_failed=fell or settled is None,
        settled_after_press_s=None if settled is None else (start + touch + settled + 75) / 500,
    )


class FlatCPU(j001.J001CPU):
    """Record only jump trials at 500 Hz. Contact geometry is from the beginning of mj_step."""

    def _step_physics_substep(self, policy_ctrl, spring_ctrl) -> None:
        super()._step_physics_substep(policy_ctrl, spring_ctrl)
        bodies = self.base_m.geom_bodyid
        root = self.topo.root_body_id
        for i, (press, samples) in self.jumps.items():
            t = self.tick - press * 5
            if not 0 <= t < len(samples):
                continue
            d = self.datas[i]
            ground = set()
            for contact in d.contact:
                if contact.dist <= 0:
                    a, b = bodies[contact.geom]
                    if a == 0 or b == 0:
                        ground.add(int(a + b))
            clearance = min(d.xpos[k, 2] for k in self.wheels) - self.robot_cfg.wheel_radius
            samples[t] = d.xpos[root, 2], d.qvel[2], clearance, bool(ground), ground == self.wheels, d.xmat[root, 8]
        self.tick += 1


def _report(cases, trace, failed, jumps) -> dict:
    rotations = import_module(f"{ref.PACKAGE}.rotations")
    # State is indexed at the end of each command interval. Match training's heading vx and body wz.
    rotation = rotations.quat_to_mat(trace[:, :, 3:7])
    vx = (rotations.yaw_mat(rotation)[..., 0] * trace[:, :, 7:10]).sum(-1)
    wz = (rotation[..., 2] * trace[:, :, 10:13]).sum(-1)
    tilt = torch.rad2deg(torch.acos(rotation[..., 2, 2].clamp(-1, 1)))
    rows = {}
    for i, (name, clip) in enumerate(cases.items()):
        state = trace[:, i].numpy()
        fell = bool(failed[:, i].any())
        row = rows[name] = dict(fell=fell, tilt_p95_deg=90.0 if fell else float(torch.quantile(tilt[:, i], 0.95)))
        if i in jumps:
            press, samples = jumps[i]
            row.update(press_s=press / 100, **_jump(samples, float(clip[:, 3].max()), fell))
        else:
            row["height_mae_m"] = 0.20 if fell else float((trace[:, i, 2] - clip[:, 3]).abs().mean())
        if name.startswith("idle_"):
            drift = float(np.linalg.norm(state[:, :2].astype(np.float64), axis=1).max())
            row["idle_peak_m"] = max(drift, 1.0) if fell else drift
        if name in ref.NAMES:
            continue
        if name.startswith("brake_"):
            row.update(_brake(state[BRAKE - 1 :], fell))
        if name.startswith(("brake_", "turn_")):
            # Include transients and countersteering. Never give a stationary policy good braking scores.
            key = "forward_mae_m_s" if clip[0, 0] > 0 else "reverse_mae_m_s"
            moving = clip[:, 0] != 0
            row[key] = 4.0 if fell else float((vx[moving, i] - clip[moving, 0]).abs().mean())
        if name.startswith(("turn_", "spin_")):
            key = "turn_mae_rad_s" if name.startswith("turn_") else "spin_mae_rad_s"
            active = clip[:, 2] != 0
            row[key] = 12.0 if fell else float((wz[active, i] - clip[active, 2]).abs().mean())

    summary = dict(
        cases=len(rows),
        falls=sum(r["fell"] for r in rows.values()),
        continuous_falls=sum(rows[n]["fell"] for n in ref.NAMES),
        jump_count=len(jumps),
        jump_misses=sum(r["jump_missed"] for r in rows.values() if "jump_missed" in r),
        landing_failures=sum(r["landing_failed"] for r in rows.values() if "landing_failed" in r),
        brake_misses=sum(r["brake_missed"] for r in rows.values() if "brake_missed" in r),
        idle_nominal_m=rows["idle_nominal"]["idle_peak_m"],
        jump_low_m=rows["jump_low_0.0"]["peak_m"],
        jump_high_m=rows["jump_high_0.0"]["peak_m"],
    )
    for key in (
        "jump_latency_s",
        "jump_mae_m",
        "forward_mae_m_s",
        "reverse_mae_m_s",
        "turn_mae_rad_s",
        "spin_mae_rad_s",
        "height_mae_m",
        "brake_distance_m",
        "brake_time_s",
        "tilt_p95_deg",
        "idle_peak_m",
    ):
        summary[key] = mean(r[key] for r in rows.values() if key in r)
    return dict(summary=summary, scenarios=rows)


@torch.inference_mode()
def evaluate(ckpt: Path) -> dict:
    ev = import_module(f"{ref.PACKAGE}.eval")
    ev.POLICY_ARCHS["h7"] = ref.SETTINGS["h7"]
    j001.cpu.prepare_mj_model = j001.prepare
    ev.robot_config_from_dict = j001.asset.checkpoint_robot
    pi, cfg, saved = ev.load_policy_bundle(str(ckpt))
    if cfg.id != "shu_j001_1129" or cfg.sim.control_dt != 0.01 or cfg.sim.decimation != 5:
        raise ValueError("Expected 1129 fixed-gimbal J001 at 500/100 Hz")
    frames = saved["policy_meta"]["goal_frames"]
    xml = ev.compile_robot_xml(cfg)
    model = mujoco.MjModel.from_xml_path(xml)
    topo = ev.RobotTopology.from_mj_model(model, cfg)
    table = j001.asset.make_reset_table(model, cfg, topo)
    jump = cfg.resolved_jump(table.z_stand, topo.chassis_bottom_offset)
    cases = _suite(cfg, table.z_stand, jump)
    # goal(f) starts at f+1. Pad f=0 and the final goal preview, with no lookahead at button edges.
    clips = torch.stack(list(cases.values()))
    padded = torch.cat((clips[:, :1], clips, clips[:, -1:].expand(-1, frames, -1)), dim=1)
    cmd = j001.OnlineCommands(padded.flatten(0, 1), [padded.shape[1]] * len(cases), names=list(cases))
    fk = ev.DiffFK.from_mj_model(model, topo, device="cpu")
    task = ref.reference_task("all_in_one_blind")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand)
    env = FlatCPU(len(cases), cfg, xml, topo, table, cmd, mdp, eval_mode=True, randomize=False)
    env.tick = 0
    env.wheels = set(topo.wheel_body_ids)
    env.jumps = {
        i: (int(clip[:, 4].nonzero()[0, 0]), np.zeros((1000, 6))) for i, clip in enumerate(clips) if clip[:, 4].any()
    }
    hist = env.observe().unsqueeze(1).repeat(1, pi.hist, 1)
    trace = torch.empty(STEPS, len(cases), 13)
    failures = torch.empty(STEPS, len(cases), dtype=torch.bool)
    for t in range(STEPS):
        hist = torch.cat((hist[:, 1:], env.observe().unsqueeze(1)), 1)
        action = pi(hist, cmd.goal(env.f, frames))
        out = env.step(action.nan_to_num())
        failures[t] = out["term"] | ~torch.isfinite(action).all(1) | ~torch.isfinite(out["s1"]).all(1)
        trace[t] = out["s1"][:, :13].nan_to_num(posinf=0.0, neginf=0.0)
    return dict(ckpt=str(ckpt), **_report(cases, trace, failures, env.jumps))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    report = evaluate(args.ckpt)
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps(report["summary"]))


if __name__ == "__main__":
    main()
