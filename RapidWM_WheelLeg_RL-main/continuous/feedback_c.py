"""Export the same observation-only feedback layers as the PyTorch actor to a single C99 header."""

import subprocess
from importlib import import_module
from pathlib import Path

import numpy as np
import torch

from shu_train.world_model import c_export, reference

native = import_module(f"{reference.PACKAGE}.export")


def header(pi, meta, path):
    if not pi.symmetric or not pi.unload or not pi.balanced or pi.hist != 8 or pi.goal_dim != 25:
        raise ValueError("Requires the symmetric J001 v6+ actor")
    native.export_c_header(pi, meta["q_default_leg"], str(path))
    c_export.finish_c_header(pi, str(path))
    base = path.read_text(encoding="utf8")
    entry = "static inline void rl_policy_step("
    if base.count(entry) != 1:
        raise ValueError("Ambiguous C99 entry point")
    parts = [base.replace(entry, "static inline void rw_core(")]
    for key in (
        "support",
        "steady",
        "travel",
        "controls",
        "blend",
        "response",
        "relief",
        "righting",
        "launch",
        "air_control",
    ):
        if key in pi._buffers:
            parts.append(native._format_c_array("RW_" + key.upper(), pi.get_buffer(key).cpu().numpy()))
    for i, layer in enumerate(pi.adapter):
        if isinstance(layer, torch.nn.Linear):
            parts.append(native._format_c_array(f"RW_AD_W{i}", layer.weight.detach().cpu().numpy()))
            parts.append(native._format_c_array(f"RW_AD_B{i}", layer.bias.detach().cpu().numpy()))
    parts.extend(
        [
            f"#define RW_LAND {int(pi.landing)}",
            f"#define RW_FLIGHT {int(pi.flight)}",
            f"#define RW_LEAP {int(pi.leap)}",
            f"#define RW_RECOVER {int(pi.recovery)}",
            Path(__file__).with_name("feedback_step.h").read_text(encoding="utf8"),
        ]
    )
    path.write_text("\n".join(parts), encoding="utf8")


def export(pi, saved, work, x, y):
    header(pi, saved["policy_meta"], work / "policy_weights.h")
    runner = """
#include <stdio.h>
#include "policy_weights.h"
int main(void) {
    float o[176], g[25], a[6];
    while (fread(o, sizeof(float),176,stdin)==176) {
        if(fread(g,sizeof(float),25,stdin)!=25) return 4;
        rl_policy_step(o,g,a);
        if(fwrite(a,sizeof(float),6,stdout)!=6) return 5;
    }
    return 0;
}
"""
    subprocess.run(
        ["gcc", "-std=c99", "-O2", "-Wall", "-Werror", "-x", "c", "-", "-lm", "-o", "parity"],
        input=runner,
        cwd=work,
        text=True,
        check=True,
    )
    proc = subprocess.run(
        ["./parity"], cwd=work, input=torch.cat([x.flatten(1), y], 1).numpy().tobytes(), capture_output=True, check=True
    )
    return np.frombuffer(proc.stdout, dtype=np.float32).reshape(len(x), 6)
