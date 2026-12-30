"""通用策略导出器：导出自包含 policy_infer.pt（含 q_default）、FP32 ONNX 与 C99 头文件。"""

from __future__ import annotations

import argparse
import os

import numpy as np
import torch
import torch.nn as nn

from .eval import load_policy_bundle


class _FlatPolicyWrapper(nn.Module):
    def __init__(self, pi):
        super().__init__()
        self.pi = pi

    def forward(self, obs_hist_flat: torch.Tensor, goal: torch.Tensor) -> torch.Tensor:
        return self.pi(obs_hist_flat, goal)


def _format_c_array(name: str, arr: np.ndarray) -> str:
    flat = arr.astype(np.float32).ravel()
    vals = ", ".join(f"{float(v):.8e}f" for v in flat)
    return f"static const float {name}[{len(flat)}] = {{{vals}}};\n"


def export_c_header(pi, q_default_leg: list[float], out_path: str) -> None:
    """将策略权重与默认腿部关节角 RL_Q_DEFAULT_LEG 导出为独立 C99 头文件（float32，ELU 激活）。"""
    q_def_arr = np.array(q_default_leg, dtype=np.float32)
    lines = [
        "/* 自动生成的 RapidWM_WheelLeg_RL 策略权重（float32，ELU 激活）。 */",
        "#pragma once",
        "#include <math.h>",
        "",
        f"#define RL_OBS_DIM {pi.obs_dim}",
        f"#define RL_HIST {pi.hist}",
        f"#define RL_GOAL_DIM {pi.goal_dim}",
        f"#define RL_Z_DIM {pi.z_dim}",
        f"#define RL_ACT_DIM {pi.act_dim}",
        f"#define RL_N_LEG {len(q_def_arr)}",
        "",
        _format_c_array("RL_Q_DEFAULT_LEG", q_def_arr),
        _format_c_array("RL_OBS_MEAN", pi.obs_norm.mean.detach().cpu().numpy()),
        _format_c_array("RL_OBS_STD", pi.obs_norm.std().detach().cpu().numpy()),
        _format_c_array("RL_GOAL_MEAN", pi.goal_norm.mean.detach().cpu().numpy()),
        _format_c_array("RL_GOAL_STD", pi.goal_norm.std().detach().cpu().numpy()),
    ]

    def _dump_seq(prefix: str, seq: nn.Sequential) -> list[tuple[int, int]]:
        shapes, idx = [], 0
        for mod in seq:
            if isinstance(mod, nn.Linear):
                w = mod.weight.detach().cpu().numpy()
                b = mod.bias.detach().cpu().numpy()
                lines.append(_format_c_array(f"{prefix}_W{idx}", w))
                lines.append(_format_c_array(f"{prefix}_B{idx}", b))
                shapes.append((w.shape[1], w.shape[0]))
                idx += 1
        return shapes

    enc_shapes = _dump_seq("RL_ENC", pi.enc)
    dec_shapes = _dump_seq("RL_DEC", pi.dec)
    max_w = max([s[0] for s in enc_shapes + dec_shapes] + [s[1] for s in enc_shapes + dec_shapes])

    lines.extend([
        "static inline float rl_elu(float x) { return x > 0.0f ? x : expf(x) - 1.0f; }",
        "static inline void rl_linear(const float* in, int in_d, const float* w, const float* b, float* out, int out_d, int apply_elu) {",
        "    for (int o = 0; o < out_d; ++o) {",
        "        float acc = b[o];",
        "        const float* row = w + o * in_d;",
        "        for (int i = 0; i < in_d; ++i) acc += row[i] * in[i];",
        "        out[o] = apply_elu ? rl_elu(acc) : acc;",
        "    }",
        "}",
        "",
        "/* obs_hist: float[RL_HIST * RL_OBS_DIM]，goal: float[RL_GOAL_DIM]，act_out: float[RL_ACT_DIM] */",
        "static inline void rl_policy_step(const float* obs_hist, const float* goal, float* act_out) {",
        f"    float buf_a[{max_w}];",
        f"    float buf_b[{max_w}];",
        "    for (int i = 0; i < RL_GOAL_DIM; ++i) buf_a[i] = (goal[i] - RL_GOAL_MEAN[i]) / RL_GOAL_STD[i];",
    ])
    src, dst = "buf_a", "buf_b"
    for i, (ind, outd) in enumerate(enc_shapes):
        is_last = i == len(enc_shapes) - 1
        lines.append(f"    rl_linear({src}, {ind}, RL_ENC_W{i}, RL_ENC_B{i}, {dst}, {outd}, {0 if is_last else 1});")
        src, dst = dst, src
    lines.append(f"    float dec_in[{pi.z_dim + pi.hist * pi.obs_dim}];")
    lines.append("    for (int i = 0; i < RL_Z_DIM; ++i) dec_in[i] = tanhf(" + src + "[i]);")
    lines.append("    for (int h = 0; h < RL_HIST; ++h) {")
    lines.append("        for (int i = 0; i < RL_OBS_DIM; ++i) {")
    lines.append("            int k = h * RL_OBS_DIM + i;")
    lines.append("            dec_in[RL_Z_DIM + k] = (obs_hist[k] - RL_OBS_MEAN[i]) / RL_OBS_STD[i];")
    lines.append("        }")
    lines.append("    }")
    src, dst = "dec_in", "buf_a"
    for i, (ind, outd) in enumerate(dec_shapes):
        is_last = i == len(dec_shapes) - 1
        out_buf = "act_out" if is_last else dst
        lines.append(f"    rl_linear({src}, {ind}, RL_DEC_W{i}, RL_DEC_B{i}, {out_buf}, {outd}, {0 if is_last else 1});")
        src, dst = dst, ("buf_b" if dst == "buf_a" else "buf_a")
    lines.append("}")
    lines.append("")

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def export_all(ckpt_path: str, out_dir: str, recovery_ckpt: str | None = None) -> dict[str, str]:
    os.makedirs(out_dir, exist_ok=True)
    pi, robot_cfg, ck = load_policy_bundle(ckpt_path, device="cpu")
    meta = dict(ck.get("policy_meta") or {})
    q_default_leg = list(meta.get("q_default_leg", [0.0] * (pi.act_dim - 2)))
    outputs: dict[str, str] = {}

    payload = {
        "iteration": ck.get("iteration", -1),
        "robot_cfg": robot_cfg.to_dict(),
        "task_cfg": ck.get("task_cfg", {}),
        "policy_meta": meta,
        "pi_ema": pi.state_dict(),
    }
    if recovery_ckpt:
        rec_pi, _, rec_ck = load_policy_bundle(recovery_ckpt, device="cpu")
        payload["recovery_bundle"] = {
            "policy_meta": dict(rec_ck.get("policy_meta") or {}),
            "pi_ema": rec_pi.state_dict(),
        }

    pt_path = os.path.join(out_dir, "policy_infer.pt")
    torch.save(payload, pt_path)
    outputs["pt"] = pt_path

    c_path = os.path.join(out_dir, "policy_weights.h")
    export_c_header(pi, q_default_leg, c_path)
    outputs["c_header"] = c_path

    try:
        import onnx  # noqa: F401

        onnx_path = os.path.join(out_dir, "policy.onnx")
        wrapper = _FlatPolicyWrapper(pi).eval()
        dummy_in = (torch.zeros(1, pi.hist * pi.obs_dim), torch.zeros(1, pi.goal_dim))
        export_kwargs = dict(input_names=["obs_hist_flat", "goal"], output_names=["action"], opset_version=17)
        try:
            torch.onnx.export(wrapper, dummy_in, onnx_path, dynamo=False, **export_kwargs)
        except TypeError:
            torch.onnx.export(wrapper, dummy_in, onnx_path, **export_kwargs)
        outputs["onnx"] = onnx_path
    except Exception as exc:
        outputs["onnx_skipped"] = str(exc)

    return outputs


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Export trained rapidwm_wheelleg policy to .pt / .onnx / C99 header")
    p.add_argument("--ckpt", type=str, required=True)
    p.add_argument("--out_dir", type=str, default="exported")
    p.add_argument("--recovery-ckpt", type=str, default=None, help="Optional decoupled self-righting ckpt to bundle into policy_infer.pt")
    args = p.parse_args(argv)
    for k, v in export_all(args.ckpt, args.out_dir, recovery_ckpt=args.recovery_ckpt).items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
