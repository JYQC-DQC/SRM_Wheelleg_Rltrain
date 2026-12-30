import shutil
import subprocess
from importlib import import_module
from pathlib import Path

import numpy as np
import pytest

torch = pytest.importorskip("torch")
pytest.importorskip("mujoco")
rapid = "RapidWM_WheelLeg_RL-main.rapidwm_wheelleg"
networks = import_module(rapid + ".networks")
WheelLegMirror = import_module(rapid + ".symmetry").WheelLegMirror
export_c_header = import_module(rapid + ".export").export_c_header
finish_c_header = import_module("shu_train.world_model.c_export").finish_c_header


def test_symmetric_c_header(tmp_path: Path) -> None:
    with torch.random.fork_rng(devices=[]):
        torch.random.default_generator.manual_seed(741)
        pi = networks.Policy(22, 25, 6, hist=8, **networks.POLICY_ARCHS["stm32"])
        pi.obs_norm.update(torch.randn(10, 22))
        pi.goal_norm.update(torch.randn(10, 25))
        obs = torch.randn(8, 8, 22)
        goals = torch.randn(8, 25)
    path = tmp_path / "policy.h"
    export_c_header(pi, [0.0] * 4, str(path))
    raw = path.read_bytes()
    finish_c_header(pi, str(path))
    assert raw == path.read_bytes()
    pi.set_symmetric(
        WheelLegMirror(
            torch.arange(22).reshape(-1, 2).flip(1).flatten(),
            torch.tensor([-1.0, -1.0] + [1.0] * 20),
            torch.arange(25),
            torch.tensor([1.0, -1.0, -1.0, 1.0, 1.0] * 5),
            torch.tensor([2, 3, 0, 1, 5, 4]),
            torch.tensor([-1.0, 1.0, -1.0, 1.0, 1.0, 1.0]),
        )
    )
    finish_c_header(pi, str(path))
    with pytest.raises(ValueError, match="fresh"):
        finish_c_header(pi, str(path))
    gcc = shutil.which("gcc")
    if gcc is None:
        pytest.skip("gcc required for C99 parity")
    source = r"""
#include <stdio.h>
#include "policy.h"
int main(void) {
    float o[RL_HIST * RL_OBS_DIM], g[RL_GOAL_DIM], a[RL_ACT_DIM];
    while (scanf("%f", o) == 1) {
        for (int i = 1; i < RL_HIST * RL_OBS_DIM; ++i) if (scanf("%f", o+i) != 1) return 1;
        for (int i = 0; i < RL_GOAL_DIM; ++i) if (scanf("%f", g+i) != 1) return 1;
        rl_policy_step(o, g, a);
        for (int i = 0; i < RL_ACT_DIM; ++i) printf("%.9g ", a[i]);
    }
    return 0;
}
"""
    exe = tmp_path / "check.exe"
    subprocess.run(
        [gcc, "-std=c99", "-O2", "-x", "c", "-", "-lm", "-o", exe.name],
        input=source,
        cwd=tmp_path,
        text=True,
        check=True,
    )
    inputs = torch.cat((obs.flatten(1), goals), dim=1)
    samples = " ".join(map(str, inputs.flatten().tolist()))
    result = subprocess.run([exe], input=samples, text=True, capture_output=True, check=True)
    actual = np.fromstring(result.stdout, sep=" ").reshape(-1, pi.act_dim)
    with torch.no_grad():
        expected = pi(obs, goals)
        assert (expected - pi._forward_single(obs, goals)).abs().max() > 1e-4
    np.testing.assert_allclose(actual, expected.numpy(), atol=1e-6, rtol=1e-5)
