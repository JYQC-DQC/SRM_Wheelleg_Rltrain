"""Compare jump-specialized RapidWM rollouts with and without causal actuator state."""

import argparse
import json
import math
import time

import torch
from torch import nn

from shu_train.world_model import j001

from . import guide, population, refine
from .bootstrap import ROOT, V5
from .flight_data import BANK, EDGE, PRE
from .tracking_probe import PROBE, load

DEV = population.DEVICE
BASE = population.trainer
PRESS = EDGE - PRE
STEPS = (1, 4, 8, 16, 32)


class Plane:
    """All collected launch rollouts have a horizontal plane under every probe."""

    @staticmethod
    def local_terrain_features(p, R):
        return torch.zeros_like(p[..., :1]), p.new_zeros((*p.shape[:-1], 9))


def stack(tags, device):
    rows = []
    for tag in tags:
        if not tag.isidentifier():
            raise ValueError("Use a flight bank name")
        data = BANK / (tag + ".pt")
        info = json.loads(data.with_suffix(".json").read_text())
        if (
            info["guide_rule"] != guide.RULE
            or info["press"] != PRESS
            or info["memory_fields"] != ["filtered", "previous_command", "z", "previous_delta"]
        ):
            raise ValueError("Incompatible time base or actuator memory")
        rows.append(torch.load(data, map_location="cpu", weights_only=True))
    return {k: torch.cat([r[k] for r in rows], 0).to(device) for k in rows[0]}


def starts(data, horizon, *, validation):
    # Every rollout is anchored in an actual stage of a jump. Never include a real failure.
    failed = data["failed"]
    t = torch.arange(failed.shape[1] - horizon, device=failed.device)
    if validation:
        t = t[(t >= PRESS - 12) & (t <= PRESS + 105) & ((t - PRESS) % 9 == 0)]
    else:
        t = t[(t >= PRESS - 18) & (t <= PRESS + 114)]
    i, j = (~failed[:, t + horizon]).nonzero(as_tuple=True)
    return i, t[j]


class Dynamics(nn.Module):
    def __init__(self, wm, with_drive):
        super().__init__()
        self.wm = wm
        self.with_drive = with_drive
        if with_drive:
            self.from_drive = nn.Linear(12, wm.net[0].out_features, bias=False)
            nn.init.zeros_(self.from_drive.weight)
            self.predict_drive = nn.Linear(wm.net[-1].in_features, 12)
        self.register_buffer("drive_center", torch.zeros(12))
        self.register_buffer("drive_scale", torch.ones(12))

    def norm(self, memory):
        return (memory - self.drive_center) / self.drive_scale

    def step(self, s, a, ap, xi, memory):
        wm = self.wm
        x = wm.in_norm(wm.inputs(s, a, ap, xi, terrain=Plane))
        h = wm.net[0](x)
        if self.with_drive:
            h = h + self.from_drive(memory)
        for layer in list(wm.net.children())[1:-1]:
            h = layer(h)
        pred = wm.net[-1](h)
        if self.with_drive:
            memory = self.predict_drive(h)
        return wm.integrate(s, pred * wm.out_norm.std() + wm.out_norm.mean), memory


def bundle(name, with_drive, device):
    ckpt = refine.source(name)
    _, _, cfg, src = load(ckpt)
    sd = src["wm"]
    hidden = tuple(x.shape[0] for k, x in sd.items() if k.startswith("net.") and k.endswith(".weight") and x.ndim == 2)[
        :-1
    ]
    nj = len(sd["pos_mask"])
    wm = BASE.WorldModel(nj, 6, 8, hidden=hidden, dt=0.01, pos_mask=sd["pos_mask"], terrain_feat_dim=9)
    wm.load_state_dict(sd)
    return Dynamics(wm, with_drive).to(device), j001.base.XiLayout(cfg.dr, True, cfg.spring.bias_range, device)


def initial(model, layout, data, i, t):
    s = BASE.unflatten_state(data["s"][i, t], model.wm.nj)
    return s, data["ap"][i, t], layout.normalize(data["xi"][i]), model.norm(data["mem"][i, t])


@torch.no_grad()
def validate(model, layout, data):
    i, t = starts(data, max(STEPS), validation=True)
    report = {}
    s, prev, xi, memory = initial(model, layout, data, i, t)
    for j in range(1, max(STEPS) + 1):
        a = data["a"][i, t + j - 1]
        s, memory = model.step(s, a, prev, xi, memory)
        prev = a
        if j in STEPS:
            actual = BASE.unflatten_state(data["s"][i, t + j], model.wm.nj)
            err = model.wm.state_error(s, actual)
            tilt = err[:, 3:6].norm(dim=1).rad2deg()
            dp = s[0] - actual[0]
            dz = dp[:, 2].abs() * 1000
            dv = (s[2] - actual[2]).norm(dim=1)
            sample = (t >= PRESS + 8) & (t <= PRESS + 31)
            report[j] = dict(
                n=len(i),
                deg=float(tilt.mean()),
                deg90=float(tilt.quantile(0.9)),
                dz_mm=float(dz.mean()),
                dx_mm=float(dp[:, 0].abs().mean() * 1000),
                dv=float(dv.mean()),
                dv90=float(dv.quantile(0.9)),
                vz_launch=float((s[2][sample, 2] - actual[2][sample, 2]).abs().mean()),
                z_launch=float(dz[sample].mean()),
            )
    return report


def err_scale(wm):
    floor = wm.pos_mask.new_tensor(
        [0.003] * 3 + [0.005] * 3 + [0.02] * 3 + [0.05] * 3 + [0.003] * wm.nj + [0.05] * wm.nj
    )
    return torch.maximum(wm.inc_norm.std(), floor)


def fitting(model, layout, bank, steps, batch, opt):
    rows, times = starts(bank, steps, validation=False)
    wm = model.wm
    denom = err_scale(wm)

    def train_step():
        ix = torch.randint(len(rows), (batch,), device=rows.device)
        i, t = rows[ix], times[ix]
        s, prev, xi, memory = initial(model, layout, bank, i, t)
        cost = bank["s"].new_zeros(batch)
        for k in range(steps):
            a = bank["a"][i, t + k]
            s, memory = model.step(s, a, prev, xi, memory)
            prev = a
            target = BASE.unflatten_state(bank["s"][i, t + k + 1], wm.nj)
            error = wm.state_error(s, target) / denom
            # The base velocity and orientation at thrust/landing determine the flight envelope.
            loss = error.square().mean(1) + 0.30 * error[:, :12].square().mean(1)
            if model.with_drive:
                ref = model.norm(bank["mem"][i, t + k + 1])
                loss = loss + 0.21 * (memory - ref).square().mean(1)
            cost = cost + loss / (k + 1) ** 0.5
        value = (cost / steps + 0.04).sqrt().mean()
        opt.zero_grad(set_to_none=True)
        value.backward()
        norm = nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        opt.step()
        return torch.stack((value.detach(), norm))

    return train_step


def summary(row):
    return [[round(row[j][k], 4) for k in ("deg", "dz_mm", "dv", "vz_launch")] for j in STEPS]


def fit(a):
    torch.set_num_threads(1)
    torch.manual_seed(a.seed)
    train = stack(a.training, DEV)
    test = stack(a.validation, DEV)
    model, layout = bundle(a.name, a.drive, DEV)
    m = train["mem"].flatten(0, 1)
    model.drive_center.copy_(m.mean(0))
    model.drive_scale.copy_(m.std(0).clamp_min(0.01))
    dest = PROBE / a.tag
    dest.mkdir(exist_ok=False)
    report = dict(args=vars(a), validation={}, control=validate(model, layout, test))
    print("pre", summary(report["control"]), flush=True)
    opt = torch.optim.AdamW(model.parameters(), lr=a.lr, weight_decay=0.00001, capturable=True)
    step = fitting(model, layout, train, a.horizon, a.batch, opt)
    stream = torch.cuda.Stream()
    stream.wait_stream(torch.cuda.current_stream())
    with torch.cuda.stream(stream):
        for _ in range(4):
            step()
    torch.cuda.current_stream().wait_stream(stream)
    graph = torch.cuda.CUDAGraph()
    opt.zero_grad(set_to_none=True)
    with torch.cuda.graph(graph):
        stat = step()
    before = time.monotonic()
    best = float("inf")
    for epoch in range(1, a.rounds + 1):
        if (ROOT / "STOP").exists():
            break
        for _ in range(a.interval):
            graph.replay()
        if not stat.isfinite().all():
            raise ValueError("Non-finite prediction loss")
        valid = validate(model, layout, test)
        value = sum(
            valid[j]["vz_launch"] + 0.5 * valid[j]["dv"] + 0.035 * valid[j]["deg"] + 0.005 * valid[j]["dz_mm"]
            for j in (4, 8, 16)
        )
        if not math.isfinite(value):
            raise ValueError("Invalid validation trajectory")
        if value < best:
            best = value
            report["best"] = epoch
            tmp = dest / "model.tmp"
            torch.save(
                dict(epoch=epoch, source=str(refine.source(a.name)), drive=a.drive, weights=model.state_dict()), tmp
            )
            tmp.replace(dest / "model.pt")
        report["validation"][epoch] = valid
        report["updates"] = 4 + epoch * a.interval
        print(
            epoch, round(time.monotonic() - before, 2), [round(x, 4) for x in stat.tolist()], summary(valid), flush=True
        )
        (dest / "report.json").write_text(json.dumps(report, allow_nan=False, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--name", default="ctrl_m01")
    p.add_argument("--tag", required=True)
    p.add_argument("--training", nargs="+", default=["flight_a", "flight_b", "flight_c"])
    p.add_argument("--validation", nargs="+", default=["valid_j", "valid_k"])
    p.add_argument("--seed", type=int, default=513084)
    p.add_argument("--horizon", type=int, default=6)
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--interval", type=int, default=150)
    p.add_argument("--batch", type=int, default=768)
    p.add_argument("--lr", type=float, default=0.00014)
    p.add_argument("--drive", action="store_true")
    a = p.parse_args()
    if not V5.is_dir() or set(a.training) & set(a.validation) or not a.tag.isidentifier() or not 1 <= a.horizon <= 32:
        p.error("Use independent trajectories on the original L40 workspace")
    fit(a)
