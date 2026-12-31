"""Distill corrective actions from successful P1 transitions. The teacher stays on the server."""

import argparse
import json
import time

import torch
from torch.nn import functional as F

from shu_train.world_model.demonstrations import Teacher

from . import feedback, refine, tracking_probe
from .bootstrap import ROOT, V5
from .descent_demo import DEST, TEACHER

DEV = "cuda:0"


def histories(observations, steps=8):
    t = torch.arange(observations.size(1), device=observations.device)
    k = torch.arange(1 - steps, 1, device=observations.device)
    return observations[:, (t[:, None] + k).clamp_min(0)]


class Labels:
    def __init__(self, device):
        source = Teacher(TEACHER, 1)
        self.policy = source.actor.to(device).requires_grad_(False)
        self.forward_order = source.order
        self.inverse = source.inverse
        cfg = source.policy
        self.scales = torch.tensor([*cfg.command_scale, cfg.height_scale], device=device)
        self.constants = [
            cfg.angular_velocity_scale,
            cfg.gravity_scale,
            cfg.joint_position_scale,
            cfg.joint_velocity_scale,
        ]

    def __call__(self, hist, goal):
        h = hist[:, -5:]
        w, g, q, qd = self.constants
        y = torch.cat(
            (
                (goal[:, :4] * self.scales)[:, None].expand(-1, 5, -1),
                h[:, :, 10:13] * w,
                h[:, :, 13:16] * g,
                h[:, :, :4] * q,
                h[:, :, 4:10][:, :, self.inverse] * qd,
                h[:, :, 16:][:, :, self.inverse],
            ),
            2,
        )
        raw = self.policy(torch.cat((y[:, -1], torch.zeros_like(goal[:, :1])), 1), y.flatten(1))
        return raw[:, self.forward_order]


def examples(device):
    data = torch.load(DEST / "mixed.pt", weights_only=True, map_location="cpu")
    use = data["goal"][:, 0, 0] < 0
    obs = data["obs"][use].to(device)
    s = data["s"][use].to(device)
    x = s[:, :, 0]
    # A third of the sample mass goes to approaches and nominal driving after the last landing.
    prob = torch.where((x >= -0.40) & (x <= 2.9), 2.0, 1.0)
    return (
        histories(obs).flatten(0, 1),
        data["goal"][use].to(device).flatten(0, 1),
        data["a"][use].to(device).flatten(0, 1),
        prob.flatten(),
    )


def save(name, parent, source, net, extra):
    directory = refine.MODELS / name
    directory.mkdir(exist_ok=False, parents=True)
    config = dict(parent=parent, **extra)
    state = {k: v.cpu() for k, v in source["pi_ema"].items()}
    state.setdefault("travel", torch.zeros(2, 3 * feedback.N_FEATURES))
    state["controls"] = torch.tensor([1.0, 0.93, 0.38])
    state.update({"adapter." + k: v.detach().cpu() for k, v in net.state_dict().items()})
    out = {k: source[k] for k in ("robot_cfg", "task_cfg", "wm", "critic")}
    out.update(
        pi=state,
        pi_ema=state,
        policy_meta=dict(source["policy_meta"], arch=feedback.ADAPT_ARCH),
        args=config,
        iteration=0,
    )
    path = directory / "actor.pt"
    torch.save(out, path)
    (directory / "config.json").write_text(json.dumps(config, indent=2))
    return path


def fit(args):
    torch.manual_seed(args.seed)
    torch.set_num_threads(1)
    _, frozen, cfg, source = tracking_probe.load(refine.source(args.parent), DEV)
    if source["policy_meta"]["arch"] not in (feedback.SLOPE_ARCH, feedback.ARCH):
        raise ValueError("Initialize from a feedback actor")
    frozen.requires_grad_(False)
    mentor = Labels(DEV)
    clip = cfg.commands.action_clip
    hist, goals, actions, weight = examples(DEV)
    if args.extra:
        d = torch.load(args.extra, weights_only=True, map_location=DEV)
        hist = torch.cat((hist, d["history"]))
        goals = torch.cat((goals, d["goal"]))
        actions = torch.cat((actions, d["target"]))
        weight = torch.cat((weight, d["weight"] * args.strength))
    with torch.no_grad():
        check = mentor(hist[:3000], goals[:3000]).clamp(-clip, clip)
        err = (check - actions[:3000]).abs().mean()
        print("reconstructed teacher MAE", round(float(err), 6), "samples", len(hist), flush=True)
        if err > 0.12:
            raise ValueError("Incompatible teacher input convention")
    net = feedback.network.build_mlp(120, (128, 64, 32), 6).to(DEV)
    if args.warm:
        _, model, _, _ = tracking_probe.load(refine.source(args.warm), DEV)
        net.load_state_dict(model.adapter.state_dict())
    optim = torch.optim.AdamW(net.parameters(), lr=args.lr, weight_decay=2e-5)
    schedule = torch.optim.lr_scheduler.CosineAnnealingLR(optim, args.iterations, eta_min=args.lr * 0.07)
    scale = hist.new_tensor([0.02] * 4 + [0.75] * 4 + [1.55] * 2 + [0.17] * 3 + [0.018] * 3 + [0.18] * 4 + [0.45] * 2)
    w = hist.new_tensor([1.0, 1.0, 1.0, 1.0, 0.50, 0.50])
    last = time.monotonic()
    for i in range(1, args.iterations + 1):
        with torch.no_grad():
            ix = torch.multinomial(weight, args.batch, replacement=True)
            h, g, a = hist[ix], goals[ix].clone(), actions[ix]
            strength = torch.rand((args.batch, 1, 1), device=DEV).square() * args.noise
            h = h + strength * (0.6 * torch.randn_like(h) + torch.randn_like(h[:, :1])) * scale
            g[:, 0::5] += 0.2 * strength[:, :, 0] * torch.randn_like(g[:, :1])
            g[:, 3::5] += 0.015 * strength[:, :, 0] * torch.randn_like(g[:, :1])
            g[:, 2::5] += 0.2 * strength[:, :, 0] * torch.randn_like(g[:, :1])
            raw = mentor(h, g)
            label = raw.clamp(-clip, clip)
            blend = (0.4 - strength[:, :, 0] * 4).clamp_min(0.0)
            label = label.lerp(a, blend)
            core = frozen(h, g).clamp(-clip, clip)
            features = feedback.slip_context(h, g, core)
        pred = net(features) + core
        loss = F.smooth_l1_loss(pred * w, label * w, beta=0.16)
        optim.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(net.parameters(), 1.0)
        optim.step()
        schedule.step()
        if i % 500 == 0 or i == 1:
            if not torch.isfinite(loss):
                raise FloatingPointError("Bad residual loss")
            print(
                i,
                round(time.monotonic() - last, 2),
                round(loss.item(), 5),
                [round(x, 4) for x in (pred.detach() - label).abs().mean(0).tolist()],
                flush=True,
            )
            if (ROOT / "STOP").exists():
                return
        if i in args.save or i == args.iterations:
            name = f"ctrl_{args.tag}_{i}"
            saved = save(
                name,
                args.parent,
                source,
                net,
                dict(seed=args.seed, iterations=i, noise=args.noise, extra=args.extra, warm=args.warm),
            )
            tracking_probe.load(saved)
            print("saved", name, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--parent", required=True)
    p.add_argument("--tag", required=True)
    p.add_argument("--seed", type=int, default=618)
    p.add_argument("--iterations", type=int, default=9000)
    p.add_argument("--batch", type=int, default=1024)
    p.add_argument("--lr", type=float, default=0.0018)
    p.add_argument("--noise", type=float, default=1.0)
    p.add_argument("--save", type=int, nargs="*", default=[])
    p.add_argument("--extra")
    p.add_argument("--strength", type=float, default=1.0)
    p.add_argument("--warm")
    args = p.parse_args()
    if not V5.is_dir() or not TEACHER.exists():
        p.error("Original L40 workspace required")
    fit(args)
