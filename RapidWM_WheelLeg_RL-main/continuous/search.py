"""Diverse reproducible warm starts for a single 1129 actor. No eval scores enter the simulator."""

import random
from pathlib import Path

from .bootstrap import ROOT, V5

FAMILIES = ("lip", "spin", "jump", "drive", "hold", "rise", "balance")
MIXED_DEMOS = ROOT / "teacher_lip_v1/mixed.pt"


def hold_recipe(cfg: dict, index: int, teacher: Path) -> None:
    # Keep full-speed driving clips available. Alternate the drift penalty alone with
    # an additional action target from the best static specialist, only on neutral flat states.
    pick = random.Random(321728 + index).choice
    cfg.update(
        drift_weight=pick((0.10, 0.18, 0.26)),
        stop_clips=pick((30, 33, 36)),
        idle_weight=pick((3.0, 3.8, 4.8)),
        lr=pick((0.000010, 0.000016, 0.000022)),
        pi_lr_mult=pick((0.55, 0.75)),
        retain_actor=8.0,
        retain_skills=6.0,
        demo_bc=0.35,
        action_noise=pick((0.02, 0.03)),
        reward=dict(w_height=1.0, w_ang_vel_xy=-0.07, w_action_rate=-0.021, w_track_lin=1.45),
    )
    if index % 8 != 6 and teacher.is_file() and str(teacher) != cfg["resume"]:
        cfg.update(hold_teacher=str(teacher), hold_bc=pick((3.0, 6.0, 10.0)))


def recipe(index: int, parent: Path, family: str) -> dict:
    rng = random.Random(112931 + index)
    pick = rng.choice
    n = pick((720, 900, 1080, 1200))
    recipe = dict(
        seed=rng.randrange(1000000),
        resume=str(parent),
        log_dir=str(ROOT / f"trial_{index:06d}"),
        demo_path=str(V5 / pick(("demo.pt", "high.pt"))),
        iterations=n,
        ckpt_every=n,
        num_envs=pick((1024, 1536, 2048)),
        collect_steps=pick((4, 5, 6)),
        wm_only_iters=pick((32, 48, 64)),
        buffer_steps=900,
        wm_window=pick((5, 6, 7, 8)),
        wm_batches=pick((3, 4, 5)),
        horizon=pick((14, 16, 18)),
        lr=pick((0.000018, 0.000028, 0.00004, 0.000052)),
        pi_lr_mult=pick((0.85, 1.0, 1.2)),
        wm_batch=pick((1024, 1536, 2048)),
        pi_batch=pick((384, 512, 768)),
        gamma=pick((0.994, 0.995, 0.997)),
        critic_epochs=pick((2, 3, 4)),
        pi_ema=pick((0.98, 0.985, 0.99)),
        action_noise=pick((0.035, 0.045, 0.055)),
        wm_body_loss=pick((0.9, 1.0, 1.15)),
        focus=pick((0.13, 0.18, 0.22)),
        drive=True,
        spin_weight=pick((0.35, 0.65, 0.9)),
        drive_weight=pick((0.3, 0.5, 0.75)),
        lip=True,
        lip_share=pick((0.18, 0.25, 0.32)),
        seconds=pick((8, 9, 10)),
        stair_prob=pick((0.24, 0.28, 0.32)),
        stair_profile=pick(("native", "native", "edge")),
        rise_prob=0.09,
        rise_guide=9.0,
        demo_wm=pick((0.0, 0.12, 0.20, 0.25)),
        demo_bc=pick((0.4, 0.65, 0.9)),
        demo_end=pick((0.28, 0.4)),
        retain_actor=pick((4.5, 6.0, 8.0)),
        stop_clips=pick((24, 32)),
        idle_weight=pick((2.4, 3.0, 3.8)),
        jump_vz=pick((6.1, 6.5, 7.0)),
        jump_early=pick((0.6, 1.2)),
        jump_landing=pick((0.4, 0.8)),
        clearance_barrier=pick((0.12, 0.16, 0.19)),
        reward={},
    )
    if family == "lip":
        recipe.update(
            descent=True,
            lip_share=pick((0.34, 0.42, 0.51)),
            stair_prob=pick((0.36, 0.41, 0.45)),
            stair_profile=pick(("native", "edge", "lift")),
            seconds=10,
            demo_path=str(V5 / "high.pt"),
            reward=dict(w_drop_pitch=pick((-3.5, -4.5, -5.5)), w_pitch_exp=1.1, w_stall=-0.72),
        )
    elif family == "spin":
        recipe.update(
            spin_weight=pick((1.0, 1.5, 2.0)),
            reward=dict(w_track_ang=pick((1.5, 1.7, 1.95)), w_track_ang_sq=-0.66, w_wheel_power_norm=-0.05),
        )
    elif family == "jump":
        recipe.update(
            min_crouch=pick((8, 9)),
            jump_vz=pick((6.6, 7.4, 8.2)),
            air_clear=pick((44.0, 48.0, 52.0)),
            jump_early=pick((1.8, 2.8, 3.8)),
            jump_landing=pick((0.8, 1.4, 2.0)),
            reward=dict(w_leg_action_rate=-0.041, w_action_accel=-0.016),
        )
    elif family == "drive":
        recipe.update(
            drive_weight=pick((0.95, 1.2, 1.6)),
            reward=dict(w_track_lin=1.65, w_height=1.25, w_track_lin_sq=-1.0, w_roll_exp=1.0, w_pitch_exp=1.0),
        )
    elif family == "hold":
        recipe.update(
            idle_weight=pick((3.8, 4.8, 6.0)),
            stop_clips=pick((36, 42, 46)),
            reward=dict(w_height=1.3, w_ang_vel_xy=-0.07, w_action_rate=-0.021, w_track_lin=1.6),
        )
    elif family == "rise":
        recipe.update(
            rise_prob=pick((0.11, 0.13, 0.15)),
            rise_guide=pick((8.5, 10.0, 12.0)),
            reward=dict(w_roll_exp=1.0, w_pitch_exp=1.0),
        )
    elif family != "balance":
        raise ValueError(family)
    # Full sweeps often improve drift while losing previously successful stairs. Pair them
    # with smaller actor updates and D2 rehearsal without changing the nine acceptance suites.
    if index >= 31 and index % 4 in (0, 1):
        recipe.update(
            retain_skills=pick((3.0, 6.0, 9.0)),
            lr=pick((0.000012, 0.000018, 0.000024)),
            pi_lr_mult=pick((0.45, 0.65, 0.8)),
            demo_bc=pick((0.25, 0.45)),
            retain_actor=pick((6.0, 8.0)),
            action_noise=pick((0.03, 0.04)),
        )
    if family == "lip" and index >= 46 and index % 2 == 0 and MIXED_DEMOS.is_file():
        # Compare training on mixed ascent/descent examples against the rotating odd-numbered
        # ascent-only cohort. The score never uses the teacher or a different control interface.
        recipe.update(
            demo_path=str(MIXED_DEMOS),
            demo_bc=pick((0.9, 1.5, 2.4)),
            demo_end=pick((0.45, 0.65)),
            demo_wm=pick((0.12, 0.2, 0.3)),
            stair_profile="edge",
            wm_window=pick((6, 8)),
            retain_skills=pick((3.0, 6.0)),
            retain_actor=8.0,
            lr=pick((0.000032, 0.000045)),
            pi_lr_mult=pick((0.8, 1.0)),
        )
    return recipe
