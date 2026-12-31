"""Launch one cloud-only 1129 RapidWM warm start with a fresh schedule and one deployable actor."""

import argparse
import json
import math
import sys
from dataclasses import fields
from pathlib import Path

import torch

from shu_train.world_model import __main__ as wm

# v5 D2 reference. Keep the robot, deployment contract, online goal timing and contact rule fixed.
FIXED = dict(
    robot="shu_j001_1129", backend="warp", device="cuda:0", online_goals=True, stair_contact=True, reset_schedule=True
)
DEFAULTS = dict(
    iterations=600,
    seed=87,
    num_envs=1024,
    collect_steps=4,
    ckpt_every=200,
    log_every=25,
    gamma=0.995,
    lam=0.95,
    buffer_steps=600,
    horizon=16,
    wm_window=6,
    wm_batches=4,
    wm_batch=1536,
    pi_batch=512,
    wm_body_loss=1.0,
    warmup_steps=32,
    wm_only_iters=40,
    critic_epochs=3,
    critic_minibatches=2,
    lr=8e-5,
    pi_lr_mult=1.2,
    boost_factor=1.0,
    boost_hold=200,
    lr_floor=0.05,
    action_noise=0.055,
    action_noise_share=1.0,
    pi_ema=0.985,
    critic_tau=0.005,
    critic_smoothness=0.001,
    adjoint_clip=3.0,
    spike_scale=2.0,
    fail_penalty=1.5,
    clearance_barrier=0.16,
    clearance_margin=0.05,
    idle_weight=2.2,
    stop_clips=24,
    jump_vz=6.1,
    air_clear=44.0,
    freeze_pi_norm=True,
    full_flight=True,
    focus=0.17,
    rise_guide=9.0,
    rise_prob=0.09,
    stair_prob=0.29,
    stair_profile="native",
    demo_wm=0.25,
    demo_bc=0.9,
    demo_end=0.35,
    demo_batch=512,
    retain_actor=4.5,
)
EXTRAS = dict(
    moving_recovery=0.0,
    rough_share=0.05,
    grid_share=0.10,
    drift_weight=0.0,
    hold_teacher="",
    hold_bc=0.0,
    retain_skills=0.0,
    descent=False,
    min_crouch=10,
    drive=False,
    spin_weight=1.0,
    drive_weight=1.0,
    lip=False,
    lip_share=0.30,
    seconds=9,
    jump_early=0.0,
    jump_landing=0.0,
    reward={},
)


def prepare(recipe: dict) -> tuple[list[str], dict]:
    """Check one JSON recipe before installing process-local CLI extensions."""
    if not isinstance(recipe, dict):
        raise ValueError("Expected a JSON object")
    paths = {"resume", "log_dir", "demo_path"}
    unexpected = recipe.keys() - FIXED.keys() - DEFAULTS.keys() - EXTRAS.keys() - paths
    if unexpected:
        raise ValueError(f"Unknown training options: {sorted(unexpected)}")
    cfg = FIXED | DEFAULTS | EXTRAS | recipe
    for name, value in FIXED.items():
        if cfg[name] != value:
            raise ValueError(f"The 1129 trainer requires {name}={value}")
    for key, default in (FIXED | DEFAULTS | EXTRAS).items():
        v = cfg[key]
        if type(default) is float:
            if type(v) not in (float, int) or not math.isfinite(v) or v < 0:
                raise ValueError(f"Expected a finite nonnegative value for {key}")
        elif type(v) is not type(default):
            raise ValueError(f"Expected {type(default).__name__} for {key}")
        elif type(default) is int and v < (0 if key in ("seed", "wm_only_iters", "boost_hold") else 1):
            raise ValueError(f"Invalid integer for {key}")
    if not 0 < cfg["gamma"] < 1 or not 0 < cfg["lr"] or not cfg["wm_only_iters"] < cfg["iterations"]:
        raise ValueError("Require 0 < gamma < 1, lr > 0 and wm_only_iters < iterations")
    if not (0 < cfg["stair_prob"] < 1 - cfg["rise_prob"]) or not 0 < cfg["rise_prob"]:
        raise ValueError("Reserve resets for stairs, recovery and ordinary commands")
    pool = (1 - cfg["stair_prob"] - cfg["rise_prob"]) * 6 / 7
    if min(cfg["rough_share"], cfg["grid_share"]) <= 0 or cfg["rough_share"] + cfg["grid_share"] >= pool:
        raise ValueError("Reserve resets for both P1 tiles and ordinary flat commands")
    if cfg["wm_window"] > cfg["warmup_steps"] or cfg["buffer_steps"] <= max(8, cfg["wm_window"]):
        raise ValueError("Warmup and replay must cover the WM window and observation history")
    if not 8 <= cfg["min_crouch"] <= 10 or (cfg["descent"] and not cfg["lip"]):
        raise ValueError("Expected 8-10 crouch ticks and the lip terrain for descent drills")
    if cfg["retain_skills"] and not cfg["lip"]:
        raise ValueError("Skill retention requires the 21 cm lip command table")
    if cfg["drift_weight"] and not 13 <= cfg["stop_clips"] <= 50:
        raise ValueError("Steady holds require at least 13 stop clips including the rise reference")
    if cfg["moving_recovery"] and not (cfg["rise_guide"] and cfg["stop_clips"]):
        raise ValueError("Recovery training requires the J001 release library")
    if bool(cfg["hold_bc"]) != bool(cfg["hold_teacher"]) or (
        cfg["hold_bc"] and not (cfg["retain_skills"] and cfg["drift_weight"])
    ):
        raise ValueError("A hold teacher requires a positive hold_bc, drift_weight and retain_skills")
    if cfg["stair_profile"] not in ("coverage", "native", "edge", "lift"):
        raise ValueError("Unknown stair profile")
    if cfg["focus"] == 0:
        cfg["full_flight"] = False
    if cfg["demo_bc"] == 0:
        cfg["retain_actor"] = 0.0
    if not (cfg["demo_bc"] or cfg["demo_wm"]):
        paths.remove("demo_path")
    for name in paths:
        if not isinstance(cfg.get(name), str) or not cfg[name].strip():
            raise ValueError(f"Missing recipe path: {name}")
    tunable = {f.name for f in fields(wm.ref.config.RewardWeights)} - {
        "air_clear_cap",
        "w_leg_center_x",
        "w_jump_vz",
        "w_air_clear",
        "w_contact_hit",
        "w_termination",
    }
    for key, v in cfg["reward"].items():
        if key not in tunable or type(v) not in (float, int) or not math.isfinite(v):
            raise ValueError(f"Invalid reward override: {key}")
        if key.startswith("sigma_") and v <= 0:
            raise ValueError(f"Expected a positive scale for {key}")
    argv = ["shu_train.world_model", "train"]
    for key in (*FIXED, *DEFAULTS, *sorted(paths)):
        value = cfg[key]
        if value is not False:
            argv.append("--" + key)
            if value is not True:
                argv.append(str(value))
    return argv, {key: cfg[key] for key in EXTRAS}


def jump_shaping(cmd, f, state: tuple, early: float, landing: float) -> torch.Tensor:
    """Smooth launch and settling terms using only the latest button press in the current clip."""
    _, rotation, vel, angular = state[:4]
    press = cmd.last_press[f]
    age = (f - press).float()
    valid = press >= cmd.clip_start[cmd.clip_id[f]]
    # At 100 Hz the native press contains 20 crouch, 32 thrust/flight and 38 landing ticks.
    # Give the first extension more weight without rewarding a premature jump before the press.
    launch = torch.exp(-((age - 23.0) / 7.0).square())
    lift = torch.tanh(vel[..., 2] / 2.0)
    settle = torch.sigmoid((age - 58.0) / 4.0) * torch.sigmoid((90.0 - age) / 4.0)
    tilt = 1.0 - rotation[..., 2, 2]
    wobble = angular[..., :2].square().sum(-1)
    impact = 3.0 * tilt + 0.02 * wobble + 0.15 * vel[..., 2].square()
    return valid * (early * launch * lift - landing * settle * torch.tanh(impact))


def install(trainer, options: dict, seed: int) -> None:
    if options["lip"]:
        from . import lip

        lip.install(lip_share=options["lip_share"], seconds=options["seconds"])
    if options["descent"] or options["min_crouch"] < 10:
        from . import adapt

        if options["descent"]:
            # Separate cohorts without changing the live scheduler or any evaluation commands.
            options["descent_edge_band"] = seed % 2 == 0
            adapt.install_descent(edge_band=options["descent_edge_band"])
        if options["min_crouch"] < 10:
            adapt.install_crouch(seed, options["min_crouch"])
    original = trainer.train

    def launch(args):
        # The J001 entry point installs reset, terrain, imitation and task overrides first.
        if options["drive"]:
            from . import drive

            drive.install_now(trainer, spin_weight=options["spin_weight"], drive_weight=options["drive_weight"])
        task = trainer.load_task_config
        trainer.load_task_config = lambda name: task(name).with_overrides(options["reward"])
        if options["jump_early"] or options["jump_landing"]:

            class JumpMDP(trainer.UniversalMDP):
                def reward(self, S, f, a, a_prev, terms=False, include_term=True, a_prev2=None):
                    out = super().reward(S, f, a, a_prev, terms=terms, include_term=include_term, a_prev2=a_prev2)
                    extra = self.control_dt * jump_shaping(
                        self.cmd, f, S, options["jump_early"], options["jump_landing"]
                    )
                    if terms:
                        return out[0] + extra, dict(out[1], jump_shaping=extra)
                    return out + extra

            trainer.UniversalMDP = JumpMDP
        if options["drift_weight"]:
            from . import hold

            hold.install(trainer, args.stop_clips, options["drift_weight"])
            args.hold_sampling = "three_fixed_nine_stratified"
        if options["retain_skills"]:
            from . import retention

            retention.install(trainer, wm.evaluation, args, options)
        if options["moving_recovery"]:
            from . import moving_rise

            moving_rise.install(trainer, wm.evaluation, args, options["moving_recovery"])
        args.continuous = options
        return original(args)

    trainer.train = launch


def main() -> None:
    from . import guide, mixed

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipe", type=Path, required=True)
    args = parser.parse_args()
    recipe = json.loads(args.recipe.read_text(encoding="utf-8-sig"))
    argv, options = prepare(recipe)
    cfg = DEFAULTS | recipe
    guide.install()
    (args.recipe.parent / "guide_rule").write_text(guide.RULE)
    install(wm.trainer, options, cfg["seed"])
    record = mixed.install(
        cfg["seed"], cfg["stair_prob"], cfg["rise_prob"], options["rough_share"], options["grid_share"]
    )
    sys.argv = argv
    wm.main()
    record(cfg["log_dir"])


if __name__ == "__main__":
    main()
