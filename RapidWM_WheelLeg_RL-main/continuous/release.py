"""Publish a fully tested feedback actor inside the original L40 workspace, with inference parity results."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import torch

from . import evaluate, feedback, refine, reverse_fit, selection
from .bootstrap import ROOT, V5
from .tracking_probe import PROBE, load


def samples(name, pi):
    # Use measured inputs, including off-nominal states and independently drawn goals.
    history, goals = [], []
    gen = torch.Generator().manual_seed(56827)
    for prefix in ("continue", "stand"):
        files = sorted(PROBE.glob(f"{prefix}_{name}_*.pt"))
        for f in files[:2]:
            bundle = torch.load(f, map_location="cpu", weights_only=True)
            o, g = bundle["obs"], bundle["goal"]
            if prefix == "stand":
                o, g = o.transpose(0, 1), g.transpose(0, 1)
            hist = reverse_fit.histories(o).flatten(0, 1)
            ix = torch.randperm(len(hist), generator=gen)[:192]
            history.append(hist[ix])
            goals.append(g.flatten(0, 1)[ix])
    if not history:
        raise ValueError("Run the continuation or hold audit before release")
    noise = torch.randn(128, pi.hist, pi.obs_dim, generator=gen) * pi.obs_norm.std() + pi.obs_norm.mean
    cmd = torch.randn(128, 5, generator=gen)
    cmd[:, 1] = 0
    cmd[:, 3] = 0.225 + 0.045 * cmd[:, 3]
    cmd[:, 4] = 0
    cmd[::4, 4] = 0.5
    cmd[1::4, 4] = 1.0
    cmd[2::4, :3] = 0
    extra = cmd.repeat(1, 5)
    # Exercise ramp transitions in addition to constant five-frame references.
    extra[::4, 3::5] = torch.tensor([0.176, 0.176, 0.157, 0.157, 0.131])
    extra[1::4, 3::5] = torch.tensor([0.68, 0.68, 0.54, 0.54, 0.48])
    extra[3::8, 3::5] = torch.tensor([0.16, 0.168, 0.168, 0.176, 0.176])
    return torch.cat((*history, noise)), torch.cat((*goals, extra))


def ort_predictions(path, x, y):
    import onnx
    import onnxruntime as ort

    onnx.checker.check_model(str(path))
    opt = ort.SessionOptions()
    opt.intra_op_num_threads = opt.inter_op_num_threads = 1
    session = ort.InferenceSession(str(path), sess_options=opt, providers=["CPUExecutionProvider"])
    if {a.name: a.shape for a in session.get_inputs()} != {"obs_hist_flat": [1, 176], "goal": [1, 25]}:
        raise ValueError("Changed inference input")
    out = [
        session.run(None, {"obs_hist_flat": h.reshape(1, -1).numpy(), "goal": g[None].numpy()})[0]
        for h, g in zip(x, y, strict=True)
    ]
    return np.concatenate(out)


@torch.no_grad()
def export(name, *, with_c=False):
    path = refine.source(name)
    official = selection.candidate(name, path)
    if official["metrics"]["faults"]:
        raise ValueError("A faulted actor must not be published")
    _, pi, _, saved = load(path)
    if not isinstance(pi, feedback.FeedbackPolicy) or not pi.feedback:
        raise ValueError("Use the native export path for base policies")
    actor = pi.eval()
    folder = ROOT / "exports" / name
    folder.mkdir(exist_ok=True, parents=True)
    x, y = samples(name, pi)
    baseline = actor(x, y).numpy()
    deploy = {"robot_cfg": saved["robot_cfg"], "policy_meta": saved["policy_meta"], "pi": actor.state_dict()}
    report = dict(
        model=name,
        ckpt=str(path),
        arch=saved["policy_meta"]["arch"],
        n=len(x),
        inputs=[[1, 176], [1, 25]],
        learned=sum(q.numel() for q in actor.parameters()),
        guide_rule=evaluate.GUIDE_RULE,
        metrics=official["metrics"],
    )
    with TemporaryDirectory(dir=folder) as tmp:
        work = Path(tmp)
        onnx = work / "policy.onnx"
        torch.onnx.export(
            actor,
            (x[:1].reshape(1, -1), y[:1]),
            str(onnx),
            dynamo=False,
            opset_version=17,
            input_names=["obs_hist_flat", "goal"],
            output_names=["action"],
        )
        actual = ort_predictions(onnx, x, y)
        np.testing.assert_allclose(actual, baseline, atol=5e-5, rtol=5e-5)
        report["onnx_max_abs"] = float(np.abs(actual - baseline).max())
        if with_c:
            from . import feedback_c

            c99 = feedback_c.export(actor, saved, work, x, y)
            np.testing.assert_allclose(c99, baseline, atol=5e-5, rtol=5e-5)
            report["c99_max_abs"] = float(np.abs(c99 - baseline).max())
        torch.save(deploy, work / "policy_infer.pt")
        sweep = evaluate.read_report(ROOT / evaluate.REPORTS / name / "tunnel.json", path, "tunnel")
        doc = {k: sweep[k] for k in ("passed_press_s", "vx_cmd_m_s", "beam_top_m")}
        (work / "tunnel_eval.json").write_text(json.dumps(doc, indent=2))
        (work / "export_parity.json").write_text(json.dumps(report, indent=2, allow_nan=False))
        for f in work.iterdir():
            if f.name in ("policy.onnx", "policy_infer.pt", "policy_weights.h", "tunnel_eval.json"):
                f.replace(folder / f.name)
        (work / "export_parity.json").replace(folder / "export_parity.json")
    print({k: v for k, v in report.items() if k != "metrics"}, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--name", required=True)
    p.add_argument("--with-c", action="store_true")
    args = p.parse_args()
    if not V5.is_dir():
        p.error("Requires original L40 workspace")
    torch.set_num_threads(1)
    export(args.name, with_c=args.with_c)
