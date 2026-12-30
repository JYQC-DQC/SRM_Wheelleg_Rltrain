"""Start the first two warm starts while the full evaluation queue is assembled."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path("RapidWM_WheelLeg_RL-main/outputs/continuous_1129")
V5 = Path("runs/j001_gimbal_v5")
BASE = dict(
    robot="shu_j001_1129",
    backend="warp",
    device="cuda:0",
    num_envs=1024,
    iterations=400,
    collect_steps=4,
    ckpt_every=200,
    gamma=0.995,
    buffer_steps=600,
    log_every=25,
    stop_clips=28,
    idle_weight=3.0,
    jump_vz=6.5,
    rise_prob=0.09,
    rise_guide=9,
    focus=0.17,
    full_flight=True,
    freeze_pi_norm=True,
    wm_window=6,
    wm_batches=4,
    pi_ema=0.985,
    action_noise=0.045,
    pi_lr_mult=1.1,
    stair_contact=True,
    online_goals=True,
    reset_schedule=True,
    lr=0.000045,
    boost_factor=1.0,
    wm_only_iters=36,
    stair_prob=0.29,
    stair_profile="native",
    demo_bc=0.65,
    demo_end=0.35,
    retain_actor=6.0,
    clearance_barrier=0.16,
)


def run(name: str) -> int:
    folder = ROOT / ("boot_" + name)
    folder.mkdir(parents=True, exist_ok=False)
    knobs = dict(seed=1231, demo_wm=0.18, demo_path=str(V5 / "high.pt"))
    if name == "C2":
        knobs.update(
            seed=1232,
            demo_wm=0.0,
            demo_path=str(V5 / "demo.pt"),
            jump_vz=7.2,
            idle_weight=3.8,
            wm_window=8,
            collect_steps=5,
            lr=0.000038,
            stair_prob=0.25,
        )
    args = BASE | knobs
    args.update(log_dir=str(folder), resume=str(V5 / name / "ckpt_iter_600.pt"))
    (folder / "recipe.json").write_text(json.dumps(args, indent=2))
    cmd = [sys.executable, "-B", "-m", "shu_train.world_model", "train"]
    for k, v in args.items():
        cmd.append("--" + k)
        if v is not True:
            cmd.append(str(v))
    with (folder / "train.log").open("w") as out:
        code = subprocess.call(cmd, stdout=out, stderr=subprocess.STDOUT)
    (folder / "returncode").write_text(str(code))
    print(name, code, flush=True)
    return code


if __name__ == "__main__":
    if not os.environ.get("IR") or not V5.is_dir():
        sys.exit("Run only in the cloud workspace after sourcing env.sh")
    with ThreadPoolExecutor(2) as pool:
        sys.exit(int(any(list(pool.map(run, ["D2", "C2"])))))
