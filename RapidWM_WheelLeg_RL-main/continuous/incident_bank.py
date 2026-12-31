"""Save physical states and causal drive histories after unexpected collapse, for training only."""

import argparse
import json

import numpy as np
import torch

from shu_train.world_model import rise

from . import continuation, guide, refine
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE, load

FIELDS = ("filtered", "previous_command", "z", "previous_delta")


def training_cases(seed):
    rows = continuation.scenarios(seed)
    gen = np.random.default_rng(seed + 97)
    for row in rows:
        speed = abs(row["vx"])
        if row["kind"] == "release":
            speed = gen.uniform(0.6, 2.6)
        elif row["kind"] == "impact":
            speed = gen.uniform(1.35, 2.7)
        else:
            speed = gen.uniform(0.88, 1.85)
        row["vx"] = float(np.sign(row["vx"]) * speed)
        row["h"] = float(gen.uniform(0.16, 0.303))
    return rows


@torch.inference_mode()
def collect(name, seed, tag):
    guide.install()
    ev, pi, cfg, _ = load(refine.source(name))
    rows = training_cases(seed)
    env = continuation.setup(ev, cfg, rows, 640)
    rise.force(env, torch.tensor([i if r["kind"] == "release" else -1 for i, r in enumerate(rows)]), seed=seed)
    hist = env.observe()[:, None].repeat(1, pi.hist, 1)
    last = torch.full((len(rows),), -100, dtype=torch.long)
    sampled = []
    for tick in range(600):
        obs = env.observe()
        # Leave the current observation for the next step. The rollout runner appends it once.
        goal = env.cmd.goal(env.f, 5)
        one = env.state()
        p, R, v, w = one[:4]
        tilt = R[:, 2, 2].clamp(-1, 1).acos().rad2deg()
        support = env.guide_force > 3.0
        slow_turn = w.norm(dim=1) < 4
        key = torch.zeros(len(rows), dtype=torch.long)
        if tick == 0:
            key[env.rising] = 1
        else:
            unsafe = (support | (env.stair_force > 3)) & (tilt < 67) & (tilt > 3) & (v.norm(dim=1) < 5)
            fast = unsafe & (obs[:, 8:10].abs().mean(1) > 25.0)
            key[unsafe & slow_turn] = 2
            key[fast & slow_turn] = 3
            key[unsafe & ~slow_turn] = 4
        for i in ((key > 0) & (tick - last >= 50)).nonzero().flatten().tolist():
            d = env.datas[i]
            if d.warning.number.any():
                continue
            sample = dict(
                qpos=torch.from_numpy(d.qpos.copy()).float(),
                qvel=torch.from_numpy(d.qvel.copy()).float(),
                history=hist[i].clone(),
                previous=env.a_prev[i].clone(),
                goal=goal[i].clone(),
                key=key[i].clone(),
                row=torch.tensor(i),
                step=torch.tensor(tick),
            )
            sample.update({k: getattr(env.drive, k)[i].clone() for k in FIELDS})
            sampled.append(sample)
            last[i] = tick
        hist = torch.cat((hist[:, 1:], obs[:, None]), 1)
        out = env.step_core(pi(hist, goal))
        if not torch.isfinite(out["s1"]).all():
            raise FloatingPointError("Bad plant state")
    pack = {k: torch.stack([r[k] for r in sampled]) for k in sampled[0]}
    if not all(x.isfinite().all() for x in pack.values()):
        raise ValueError("Nonfinite snapshots")
    folder = PROBE / "incidents"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / (tag + ".pt")
    if dest.exists():
        raise FileExistsError(dest)
    tmp = dest.with_suffix(".tmp")
    torch.save(pack, tmp)
    tmp.replace(dest)
    info = dict(name=name, seed=seed, counts=pack["key"].bincount(minlength=5).tolist(), rows=rows)
    dest.with_suffix(".json").write_text(json.dumps(info, allow_nan=False))
    print(tag, name, info["counts"], flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--name", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--seed", required=True, type=int)
    a = p.parse_args()
    if not V5.is_dir() or (ROOT / "STOP").exists():
        p.error("Use the cloud training workspace")
    torch.set_num_threads(1)
    collect(a.name, a.seed, a.tag)
