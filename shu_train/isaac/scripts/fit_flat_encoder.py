"""Isaac flat rollouts for frozen-actor, supervised encoder ablation (no PPO)."""
import argparse
import json
from copy import deepcopy
from pathlib import Path
import shutil

from isaaclab.app import AppLauncher


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--checkpoint", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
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
    from shu_train.wheelleg.training import load_training
    from shu_train.wheelleg.checkpoints import load_actor

    torch.manual_seed(5101)
    path, out = args.checkpoint, args.out
    params = path.parent / "params"
    out.mkdir(exist_ok=False, parents=True)
    shutil.copytree(params, out / "params")
    cfg = load_training("p1-flat", params / "robot.yaml", params / "policy_meta.yaml")
    src = torch.load(path, weights_only=True, map_location="cpu")
    assert src["infos"]["encoder_velocity_scale"] == 2
    policy = load_actor(path, cfg.policy, source_task="p1-flat").to(args.device).requires_grad_(False)
    n, ticks = 1200, 1000
    ec = make_env_cfg(cfg, n, args.device)
    ec.seed = 5101
    env = WheelLegEnv(ec)
    hist = torch.empty((n,ticks,130), dtype=torch.float32)
    labels = torch.empty((n,ticks,3))
    resets = torch.zeros(n, device=args.device)
    try:
        with torch.inference_mode():
            env.shu.load_curriculum_state_dict(src["infos"]["shu_curriculum"])
            obs, _ = env.reset()
            for i in range(ticks):
                hist[:,i].copy_(obs["history"])
                labels[:,i].copy_(obs["estimator_target"])
                obs, _, died, timeout, _ = env.step(policy(obs["policy"], obs["history"]))
                resets += died | timeout
                if (i+1)%200 == 0:
                    print("COLLECT", i+1, "/", ticks, flush=True)
    finally:
        env.close()
    perm = torch.randperm(n, generator=torch.Generator().manual_seed(5137))
    def subset(ids):
        x = hist[ids].flatten(0,1); y = labels[ids].flatten(0,1)
        ok = x.isfinite().all(1) & y.isfinite().all(1)
        x, y = x[ok].to(args.device), y[ok].to(args.device)
        still = (x[:,-26:-23]==0).all(1)
        masks = [still & (y[:,0].abs()<.01), still & (y[:,0]>=.01)&(y[:,0]<=.05),
                 still & (y[:,0]<=-.01)&(y[:,0]>=-.05), ~still]
        return x,y,still,masks
    def metrics(e,z):
        x,y,_,ms=z
        with torch.no_grad():
            pred=torch.cat([e(a)/2 for a in x.split(8192)])
            err=(pred[:,0]-y[:,0])*100
            return {k:dict(n=int(m.sum()),mae=float(err[m].abs().mean()),bias=float(err[m].mean()))
                    for k,m in zip(('all','still','forward_creep','reverse_creep','moving_command'),
                    [torch.ones_like(ms[0]),*ms]) if m.any()}
    val=subset(perm[1000:1100]); test=subset(perm[1100:])
    def score(m):
        return sum(m[k]['mae'] for k in ('all','forward_creep','reverse_creep'))/3
    base=metrics(policy.encoder,val);best=score(base);chosen=None
    report=dict(source=str(path), collection_resets=int(resets.sum()), frames=n*ticks, baseline_val=base, runs={})
    for size in [100,300,1000]:
        x,y,still,masks=subset(perm[:size])
        net=deepcopy(policy.encoder).requires_grad_(True)
        opt=torch.optim.Adam(net.parameters(),lr=1e-4)
        pools=[m.nonzero().flatten() for m in masks[1:3]]
        print("FIT",size,"creep bins",*[len(ix) for ix in pools],flush=True)
        assert all(len(ix)>0 for ix in pools)
        for epoch in range(1,9):
            for idx in torch.randperm(len(x),device=x.device).split(2048):
                # Cover normal operation plus an extra 12.5% each of positive and negative stand creep.
                ix=torch.cat([idx,*[pool[torch.randint(len(pool),(max(1,len(idx)//8),),device=x.device)] for pool in pools]])
                v=y[ix];sq=(net(x[ix])-2*v).square()
                extra=still[ix].float()*(1+(v[:,:2].norm(dim=1)<=.05).float())
                loss=sq.mean()+(sq[:,0]*extra).mean()/3
                opt.zero_grad();loss.backward();torch.nn.utils.clip_grad_norm_(net.parameters(),.1);opt.step()
            m=metrics(net,val);report['runs'][f'{size}:{epoch}']=m
            if score(m)<best:
                best=score(m);chosen=(size,epoch,deepcopy(net.state_dict()))
        del x,y,still,masks
    report['baseline_test']=metrics(policy.encoder,test)
    if chosen:
        net.load_state_dict(chosen[2]); report['selected']=chosen[:2];report['candidate_test']=metrics(net,test)
        state={k:v for k,v in src['model_state_dict'].items() if k.startswith('actor.')}
        state.update({'encoder.'+k:v.cpu() for k,v in net.state_dict().items()})
        cp=out/'model_5000_encoder_isaac.pt'
        torch.save(dict(model_state_dict=state,infos={k:src['infos'][k] for k in ('observation_contract','encoder_velocity_scale')}),cp)
        check=load_actor(cp,cfg.policy)
        assert all(torch.equal(v.cpu(),check.actor.state_dict()[k]) for k,v in policy.actor.state_dict().items())
    (out/'report.json').write_text(json.dumps(report,indent=2))
    print("DONE",report.get('selected'),report.get('candidate_test'),flush=True)


if __name__ == "__main__":
    main()
