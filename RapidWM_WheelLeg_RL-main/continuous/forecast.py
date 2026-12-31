"""Replay real action sequences through each learned model. This diagnostic never trains on test routes."""

import argparse
import json

import torch

from shu_train.world_model import j001, reference, stairs

from . import descent_range, population, refine
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE, load

STEPS = (1, 4, 8, 16, 32, 64)


def clips(path, task):
    src = torch.load(path, map_location="cpu", weights_only=True)
    if task == "idle":
        return {k: x.transpose(0, 1) for k, x in src.items()}
    if task in ("down", "reverse"):
        mask = src["goal"][:, 0, 0] > 0 if task == "down" else src["goal"][:, 0, 0] < 0
        mask[:42] = False
        return {k: x[mask] for k, x in src.items()}
    return {k: x[:16] for k, x in src.items()}


@torch.no_grad()
def predict(ckpt, source, device):
    ev, _, cfg, saved = load(ckpt, device)
    import mujoco

    model = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(model, cfg)
    table = j001.asset.make_reset_table(model, cfg, topo)
    geo = stairs.geo
    terrain = geo.ArenaTerrain(descent_range.lip_boxes(), device, probe_offsets=geo._ALL_PROBES_9, terrain_mode="all")
    unflat = population.trainer.unflatten_state
    lib = j001.OnlineCommands(torch.zeros(100, 5), [100], device=device)
    task = reference.reference_task("all_in_one_blind")
    fk = ev.DiffFK.from_mj_model(model, topo, device=device)
    mdp = ev.UniversalMDP(cfg, task, topo, fk, lib, table.q_default_leg, table.z_stand, device, terrain)
    layout = j001.base.XiLayout(cfg.dr, True, cfg.spring.bias_range, device)
    sd = saved["wm"]
    hidden = [x.shape[0] for k, x in sd.items() if k.startswith("net.") and k.endswith("weight") and x.ndim == 2][:-1]
    wm = population.trainer.WorldModel(
        topo.nj, topo.na, 8, hidden=hidden, dt=0.01, pos_mask=mdp.pos_mask, terrain_feat_dim=9
    ).to(device)
    wm.load_state_dict(sd)
    wm.eval()
    datasets = dict(
        idle=PROBE / f"stand_{source}_15.pt",
        recover=PROBE / f"continue_{source}_481793.pt",
        down=ROOT / "teacher_lip_v1/mixed.pt",
        reverse=ROOT / "teacher_lip_v1/mixed.pt",
    )
    result = {}
    for name, path in datasets.items():
        inputs = clips(path, name)
        frames = inputs["s"].shape[1]
        row, time = torch.meshgrid(
            torch.arange(len(inputs["s"])), torch.arange(0, frames - max(STEPS) - 1, 8), indexing="ij"
        )
        row, time = row.flatten(), time.flatten()
        if name == "recover":
            keep = time < 85
        elif name == "idle":
            keep = time > 100
        else:
            x = inputs["s"][row, time, 0]
            keep = (x < 2.85) & (x > 0)
        row, time = row[keep], time[keep]

        def at(k, j=0):
            return inputs[k][row, time + j].to(device)

        state = unflat(at("s"), topo.nj)
        report = {}
        for j in range(max(STEPS)):
            state = mdp.sanitize(
                wm.step(state, at("a", j), at("a_prev", j), layout.normalize(at("xi", j)), terrain=terrain)
            )
            if j + 1 not in STEPS:
                continue
            true = unflat(at("s1", j), topo.nj)
            err = wm.state_error(state, true)
            angle = err[:, 3:6].norm(dim=1).rad2deg()
            delta_v = (state[2] - true[2]).norm(dim=1)
            xy = (state[0] - true[0])[:, :2].norm(dim=1)
            z = (state[0] - true[0])[:, 2].abs()
            wheel = (state[5] - true[5])[:, mdp.act_wheel_idx].abs().mean(1)
            report[j + 1] = dict(
                n=len(xy),
                deg=float(angle.mean()),
                dv=float(delta_v.mean()),
                wheel=float(wheel.mean()),
                xy_mm=float(xy.mean() * 1000),
                z_mm=float(z.mean() * 1000),
                dv_p90=float(delta_v.quantile(0.90)),
            )
        result[name] = report
        print(
            name,
            "n",
            len(row),
            "angle deg, dv m/s, xy/z mm",
            [[round(r[k], 4) for k in ("deg", "dv", "xy_mm", "z_mm")] for r in report.values()],
            flush=True,
        )
    return result


if __name__ == "__main__":
    if not V5.is_dir():
        raise SystemExit("Use the original L40 instance")
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    data = predict(refine.source(args.name), args.source, "cpu")
    (PROBE / (args.tag + ".json")).write_text(json.dumps(data, allow_nan=False, indent=2))
