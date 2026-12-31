"""Operator-style hold, reversal, turn and jump sequences. Supplemental to the fixed ten suites."""

import argparse
import json
from statistics import mean

import torch

from shu_train.world_model import reference

from . import drive, guide, refine, tracking_probe
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE

HZ = 100
STEPS = 1500
NOMINAL = 0.2225


def commands(seed, jump):
    gen = torch.Generator().manual_seed(seed)
    samples = torch.empty(4).uniform_(0.16, 0.28, generator=gen)
    heights = [*tracking_probe.HEIGHTS, *samples.tolist()]
    rows = []
    plans = []

    def add(key, h=NOMINAL):
        rows.append(dict(kind=key, height=h))
        c = torch.zeros(STEPS, 5)
        c[:, 3] = h
        plans.append(c)
        return c

    for h in heights:
        add("hold", h)
    for sign in (1, -1):
        for h in (0.17, NOMINAL, 0.28):
            c = add("reverse", h)
            for k in range(9):
                c[40 + 15 * k :, 0] = sign * (k + 1) * 0.25
            c[295:387, 2] = sign * 1.9
            c[387:476, 2] = -sign * 1.9
            c[510:590, 0] = 0.0
            c[590:810, 0] = -sign * 1.35
            c[810:1030, 0] = sign * 1.72
            c[1030:, 0] = 0
            c = add("spin_stop", h)
            c[35:285, 2] = sign * 11.75
            c[285:535, 2] = drive._variable(250, HZ, sign, gen)
            c[605:850, 0] = sign * 1.72
            c[683:791, 2] = sign * 2.0
            c[936:1180, 2] = -sign * 9.1
        for vx in (0.0, 1.6, 2.35):
            c = add("jump_resume")
            c[45:610, 0] = sign * vx
            c[415:570, 2] = -sign * 1.2
            c[670:1010, 0] = -sign * 1.4
            for k in (230, 835, 1170):
                pulse = torch.zeros(60, 5)
                n = reference.command.inject_jump_pulse(
                    pulse,
                    0,
                    NOMINAL,
                    jump["peak_range"][1],
                    h_crouch=jump["h_crouch"],
                    h_land=jump["h_land"],
                    air_steps=jump["air_steps"],
                )
                c[k : k + 2 * n, 3:] = pulse[:n, 3:].repeat_interleave(2, 0)
    return rows, torch.stack(plans)


def stats(rows, trace, cmd, failed, act):
    R = drive.rot.quat_to_mat(trace[:, :, 3:7])
    vx = (drive.rot.yaw_mat(R)[..., 0] * trace[:, :, 7:10]).sum(-1)
    wz = (R[..., 2] * trace[:, :, 10:13]).sum(-1)
    tilt = R[..., 2, 2].clamp(-1, 1).acos().rad2deg()
    out = []
    for i, r in enumerate(rows):
        bad = failed[:, i].nonzero().flatten()
        end = int(bad[0]) if len(bad) else len(trace)
        item = dict(**r, failed=bool(len(bad)), failure_s=(end + 1) / HZ if len(bad) else None)
        if end > 0:
            item.update(tilt_peak_deg=float(tilt[:end, i].max()), tilt95_deg=float(tilt[:end, i].quantile(0.95)))
        if len(bad):
            out.append(item)
            continue
        if r["kind"] == "hold":
            rest = trace[HZ:, i]
            xy = trace[:, i, :2]
            path = rest[:, :2].diff(dim=0).norm(dim=1)
            apart = rest[:, :2].amax(0) - rest[:, :2].amin(0)
            # Slow sway and rapid shake have very different effects. Record path, never use it as a veto.
            body = rest[:, 10:12]
            jerk = act[HZ:, i].diff(n=2, dim=0)
            item.update(
                peak_cm=float(100 * xy.norm(dim=1).max()),
                net_cm=float(100 * xy[-1].norm()),
                span_cm=float(100 * apart.norm()),
                path_cm=float(100 * path.sum()),
                horizontal_rms_mm_s=float(1000 * rest[:, 7:9].square().sum(1).mean().sqrt()),
                angular_rms_deg_s=float(body.square().sum(1).mean().sqrt().rad2deg()),
                angular_change_deg_s=float(body.diff(dim=0).square().sum(1).mean().sqrt().rad2deg()),
                action_jerk=float(jerk.square().mean().sqrt()),
                z_std_mm=float(rest[:, 2].std() * 1000),
                height_err_cm=float((rest[-100:, 2].mean() - r["height"]).abs() * 100),
            )
        else:
            v, w = cmd[i, :, 0], cmd[i, :, 2]
            active = v.abs() > 0.25
            turn = w.abs() > 0.25
            stop = 500 if r["kind"] == "spin_stop" else 200
            stationary = trace[-stop:, i]
            item.update(
                vx_mae=float((vx[active, i] - v[active]).abs().mean()),
                wz_mae=float((wz[turn, i] - w[turn]).abs().mean()),
                end_v=float(stationary[-50:, 7:9].norm(dim=1).mean()),
                end_drift_cm=float(100 * (stationary[-100:, :2] - stationary[-100, :2]).norm(dim=1).max()),
            )
        out.append(item)
    summary = {}
    for kind in sorted({r["kind"] for r in rows}):
        group = [r for r in out if r["kind"] == kind]
        good = [r for r in group if not r["failed"]]
        s = {"cases": len(group), "failed": len(group) - len(good)}
        if good:
            for k in good[0]:
                if k in ("kind", "height", "failure_s", "failed"):
                    continue
                s[k] = round(mean(r[k] for r in good), 5)
                s[k + "_max"] = round(max(r[k] for r in good), 5)
        summary[kind] = s
    return summary, out


@torch.inference_mode()
def run(name, seed, observation_noise=0.0):
    guide.install()
    path = refine.source(name)
    ev, pi, cfg, saved = tracking_probe.load(path)
    # Use the calibrated robot jump definition; no knowledge of future edges.
    xml = ev.compile_robot_xml(cfg)
    model = ev.mujoco.MjModel.from_xml_path(xml)
    topo = ev.RobotTopology.from_mj_model(model, cfg)
    jump = cfg.resolved_jump(saved["policy_meta"]["z_stand"], topo.chassis_bottom_offset)
    rows, plan = commands(seed, jump)
    clips = torch.cat((plan[:, :1], plan, plan[:, -1:].expand(-1, 5, -1)), 1)
    env = tracking_probe.plant(ev, cfg, clips)
    gen = torch.Generator().manual_seed(seed + 21)
    history = env.observe()[:, None].repeat(1, 8, 1)
    record = []
    for t in range(STEPS):
        o = env.observe()
        if observation_noise:
            o = o + (2 * torch.rand(o.shape, generator=gen) - 1) * env.mdp.obs_noise * observation_noise
        history = torch.cat((history[:, 1:], o[:, None]), 1)
        a = pi(history, env.cmd.goal(env.f, 5))
        step = env.step_core(a.nan_to_num())
        invalid = ~torch.isfinite(a).all(1) | ~torch.isfinite(step["s1"]).all(1)
        record.append((step["s1"][:, :13], step["term"] | invalid, step["a"]))
    trace, failed, act = (torch.stack(t) for t in zip(*record, strict=True))
    summary, result = stats(rows, trace, plan, failed, act)
    data = dict(
        name=name,
        ckpt=str(path),
        seed=seed,
        noise=observation_noise,
        guide_rule=guide.RULE,
        guide_summary=guide.summary(),
        summary=summary,
        rows=result,
    )
    dest = PROBE / f"handling_{name}_{seed}_{observation_noise:g}.json"
    temp = dest.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2, allow_nan=False))
    temp.replace(dest)
    print(name, "failures", {k: r["failed"] for k, r in summary.items()}, "hold", summary["hold"], flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--name", required=True)
    p.add_argument("--seed", type=int, default=791873)
    p.add_argument("--noise", type=float, default=0.0)
    a = p.parse_args()
    if not V5.is_dir() or (ROOT / "STOP").exists():
        p.error("Use the original L40 workspace")
    torch.set_num_threads(1)
    run(a.name, a.seed, a.noise)
