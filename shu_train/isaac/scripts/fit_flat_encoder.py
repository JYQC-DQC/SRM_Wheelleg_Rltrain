"""Isaac P1 flat or stairs rollouts for frozen-actor, supervised encoder replay (no PPO)."""

import argparse
import json
import shutil
from copy import deepcopy
from pathlib import Path


def main():
    from isaaclab.app import AppLauncher

    p = argparse.ArgumentParser()
    p.add_argument("--checkpoint", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--large", action="store_true", help="8192 environments, 2000 ticks, GPU-resident replay")
    AppLauncher.add_app_launcher_args(p)
    args = p.parse_args()
    app = AppLauncher(args).app
    try:
        experiment(args)
    except BaseException:
        import traceback

        traceback.print_exc()
        raise
    finally:
        app.close()


def experiment(args):
    import torch

    from shu_train.isaac.wheelleg_tasks.env import WheelLegEnv
    from shu_train.isaac.wheelleg_tasks.env_cfg import make_env_cfg
    from shu_train.wheelleg.checkpoints import load_actor
    from shu_train.wheelleg.training import load_training, snapshot_training_robot

    torch.manual_seed(5101)
    path, out = args.checkpoint, args.out
    params = path.parent / "params"
    src = torch.load(path, weights_only=True, map_location="cpu")
    infos = src["infos"]
    task = infos["observation_contract"]["task"]
    if task not in ("p1-flat", "p1-stairs") or infos["encoder_velocity_scale"] != 2:
        raise ValueError("Replay requires a P1 flat or stairs checkpoint with 2x velocity labels")
    cfg = load_training(task, params / "robot.yaml", params / "policy_meta.yaml")
    if task == "p1-stairs":
        if not args.large or "stair_levels" not in cfg.stage["terrain"]:
            raise ValueError("Stair replay requires --large and a directional stair curriculum")
        saved = infos.get("mixed_curriculum", {}).get("stair_rows", {})
        per_env = cfg.stage["terrain"]["curriculum"].get("mode") == "per_env"
        if "frontier" not in saved and not (per_env and "levels" in saved):
            raise ValueError("Supply a full directional stair training checkpoint with saved levels")
    policy = load_actor(path, cfg.policy, source_task=task).to(args.device).requires_grad_(False)
    out.mkdir(exist_ok=False, parents=True)
    shutil.copytree(params, out / "params")
    snapshot_training_robot(cfg, out / "params/robot.yaml")
    n, ticks = (8192, 2000) if args.large else (1200, 1000)
    ec = make_env_cfg(cfg, n, args.device)
    ec.seed = 5101
    env = WheelLegEnv(ec)
    store_device = args.device if args.large else "cpu"
    hist = torch.empty((n, ticks, 130), dtype=torch.float16 if args.large else torch.float32, device=store_device)
    labels = torch.empty((n, ticks, 3), device=store_device)
    resets = torch.zeros(n, device=args.device)
    try:
        with torch.inference_mode():
            env.shu.load_curriculum_state_dict(infos["shu_curriculum"])
            if task == "p1-stairs":
                env.mixed_curriculum.load_state_dict(infos["mixed_curriculum"])
                # Restore the saved row distribution without grading during collection.
                env.mixed_curriculum.freeze_grading = True
            obs, _ = env.reset()
            for i in range(ticks):
                hist[:, i].copy_(obs["history"])
                labels[:, i].copy_(obs["estimator_target"])
                obs, _, died, timeout, _ = env.step(policy(obs["policy"], obs["history"]))
                resets += died | timeout
                if (i + 1) % 200 == 0:
                    print("COLLECT", i + 1, "/", ticks, flush=True)
    finally:
        env.close()
    if args.large:
        fit_large(hist, labels, policy, src, cfg, out, path, int(resets.sum()))
        return
    perm = torch.randperm(n, generator=torch.Generator().manual_seed(5137))

    def subset(ids):
        x = hist[ids].flatten(0, 1)
        y = labels[ids].flatten(0, 1)
        ok = x.isfinite().all(1) & y.isfinite().all(1)
        x, y = x[ok].to(args.device), y[ok].to(args.device)
        still = (x[:, -26:-23] == 0).all(1)
        masks = [
            still & (y[:, 0].abs() < 0.01),
            still & (y[:, 0] >= 0.01) & (y[:, 0] <= 0.05),
            still & (y[:, 0] <= -0.01) & (y[:, 0] >= -0.05),
            ~still,
        ]
        return x, y, still, masks

    def metrics(e, z):
        x, y, _, ms = z
        with torch.no_grad():
            pred = torch.cat([e(a) / 2 for a in x.split(8192)])
            err = (pred[:, 0] - y[:, 0]) * 100
            return {
                k: dict(n=int(m.sum()), mae=float(err[m].abs().mean()), bias=float(err[m].mean()))
                for k, m in zip(
                    ("all", "still", "forward_creep", "reverse_creep", "moving_command"), [torch.ones_like(ms[0]), *ms]
                )
                if m.any()
            }

    val = subset(perm[1000:1100])
    test = subset(perm[1100:])

    def score(m):
        return sum(m[k]["mae"] for k in ("all", "forward_creep", "reverse_creep")) / 3

    base = metrics(policy.encoder, val)
    best = score(base)
    chosen = None
    report = dict(source=str(path), collection_resets=int(resets.sum()), frames=n * ticks, baseline_val=base, runs={})
    for size in [100, 300, 1000]:
        x, y, still, masks = subset(perm[:size])
        net = deepcopy(policy.encoder).requires_grad_(True)
        opt = torch.optim.Adam(net.parameters(), lr=1e-4)
        pools = [m.nonzero().flatten() for m in masks[1:3]]
        print("FIT", size, "creep bins", *[len(ix) for ix in pools], flush=True)
        assert all(len(ix) > 0 for ix in pools)
        for epoch in range(1, 9):
            for idx in torch.randperm(len(x), device=x.device).split(2048):
                # Cover normal operation plus an extra 12.5% each of positive and negative stand creep.
                ix = torch.cat(
                    [
                        idx,
                        *[pool[torch.randint(len(pool), (max(1, len(idx) // 8),), device=x.device)] for pool in pools],
                    ]
                )
                v = y[ix]
                sq = (net(x[ix]) - 2 * v).square()
                extra = still[ix].float() * (1 + (v[:, :2].norm(dim=1) <= 0.05).float())
                loss = sq.mean() + (sq[:, 0] * extra).mean() / 3
                opt.zero_grad()
                loss.backward()
                torch.nn.utils.clip_grad_norm_(net.parameters(), 0.1)
                opt.step()
            m = metrics(net, val)
            report["runs"][f"{size}:{epoch}"] = m
            if score(m) < best:
                best = score(m)
                chosen = (size, epoch, deepcopy(net.state_dict()))
        del x, y, still, masks
    report["baseline_test"] = metrics(policy.encoder, test)
    if chosen:
        net.load_state_dict(chosen[2])
        report["selected"] = chosen[:2]
        report["candidate_test"] = metrics(net, test)
        state = {k: v for k, v in src["model_state_dict"].items() if k.startswith("actor.")}
        state.update({"encoder." + k: v.cpu() for k, v in net.state_dict().items()})
        cp = out / "model_5000_encoder_isaac.pt"
        torch.save(
            dict(
                model_state_dict=state,
                infos={k: src["infos"][k] for k in ("observation_contract", "encoder_velocity_scale")},
            ),
            cp,
        )
        check = load_actor(cp, cfg.policy)
        assert all(torch.equal(v.cpu(), check.actor.state_dict()[k]) for k, v in policy.actor.state_dict().items())
    (out / "report.json").write_text(json.dumps(report, indent=2))
    print("DONE", report.get("selected"), report.get("candidate_test"), flush=True)


def fit_large(hist, labels, policy, src, cfg, out, path, resets):
    import torch

    from shu_train.wheelleg.checkpoints import load_actor

    device = hist.device
    n, ticks, _ = hist.shape
    # Randomize the assignment by environment, never by individual frames.
    ids = torch.randperm(n, device=device)
    x, y = hist.view(-1, 130), labels.view(-1, 3)
    valid = torch.isfinite(y).all(-1)
    for lo in range(0, len(x), 65536):
        valid[lo : lo + 65536] &= x[lo : lo + 65536].isfinite().all(-1)
    stand = (x[:, -26:-23] == 0).all(-1)

    def indices(env_ids):
        ix = (env_ids[:, None] * ticks + torch.arange(ticks, device=device)).flatten()
        return ix[valid[ix]]

    train, val, test = (indices(g) for g in (ids[:7168], ids[7168:7680], ids[7680:]))

    def masks(ix):
        vx, st = y[ix, 0], stand[ix]
        return [
            torch.ones_like(st),
            st & (vx.abs() < 0.01),
            st & (vx >= 0.01) & (vx <= 0.05),
            st & (vx <= -0.01) & (vx >= -0.05),
            ~st,
        ]

    pools = [train[m] for m in masks(train)[2:4]]
    assert all(len(b) for b in pools)

    @torch.no_grad()
    def metrics(net, ix):
        stats = torch.zeros((5, 3), device=device, dtype=torch.float64)
        for b in ix.split(16384):
            err = (net(x[b].float())[:, 0] / 2 - y[b, 0]) * 100
            ms = torch.stack(masks(b)).float()
            stats += torch.stack((ms.sum(1), ms @ err.abs(), ms @ err), 1)
        return {
            k: dict(n=int(cnt), mae=ma / max(cnt, 1), bias=bi / max(cnt, 1))
            for k, (cnt, ma, bi) in zip(("all", "still", "forward_creep", "reverse_creep", "moving"), stats.tolist())
        }

    def score(m):
        return sum(m[k]["mae"] for k in ("all", "forward_creep", "reverse_creep")) / 3

    net = deepcopy(policy.encoder).requires_grad_(True)
    opt = torch.optim.Adam(net.parameters(), lr=1e-4)
    baseline = metrics(net, val)
    best = score(baseline)
    selected = 0
    report = dict(
        source=str(path),
        frames=n * ticks,
        splits=[len(train), len(val), len(test)],
        resets=resets,
        training_creep_counts=[len(b) for b in pools],
        baseline_val=baseline,
        epochs={},
    )
    print("FIT LARGE", report, flush=True)
    cp = out / f"{path.stem}_encoder_isaac.pt"
    report["task"] = cfg.task
    if cfg.task == "p1-stairs":
        saved = src["infos"]["mixed_curriculum"]["stair_rows"]
        if "levels" in saved:
            report["mean_stair_levels"] = saved["levels"].float().mean(0).tolist()
        else:
            report["frontier"] = saved["frontier"].tolist()
    for epoch in range(1, 49):
        for idx in train[torch.randperm(len(train), device=device)].split(8192):
            ix = torch.cat([idx, *[b[torch.randint(len(b), (max(1, len(idx) // 8),), device=device)] for b in pools]])
            v = y[ix]
            sq = (net(x[ix].float()) - 2 * v).square()
            extra = stand[ix].float() * (1 + (v[:, :2].norm(dim=1) <= 0.05).float())
            loss = sq.mean() + (sq[:, 0] * extra).mean() / 3
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(net.parameters(), 0.1)
            opt.step()
        m = metrics(net, val)
        report["epochs"][epoch] = m
        if score(m) < best:
            best = score(m)
            selected = epoch
            state = {k: v for k, v in src["model_state_dict"].items() if k.startswith("actor.")}
            state.update({"encoder." + k: v.cpu() for k, v in net.state_dict().items()})
            tmp = cp.with_suffix(".tmp")
            torch.save(
                dict(
                    model_state_dict=state,
                    infos={k: src["infos"][k] for k in ("observation_contract", "encoder_velocity_scale")},
                ),
                tmp,
            )
            tmp.replace(cp)
        report["selected"] = selected
        (out / "report.json").write_text(json.dumps(report, indent=2))
        print("EPOCH", epoch, "selector", score(m), "best", best, flush=True)
    report["baseline_test"] = metrics(policy.encoder, test)
    if selected:
        check = load_actor(cp, cfg.policy).to(device)
        assert all(torch.equal(v, check.actor.state_dict()[k]) for k, v in policy.actor.state_dict().items())
        report["candidate_test"] = metrics(check.encoder, test)
    (out / "report.json").write_text(json.dumps(report, indent=2))
    print("DONE", selected, flush=True)


if __name__ == "__main__":
    main()
