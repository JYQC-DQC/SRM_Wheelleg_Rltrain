"""Experiment on the copied RapidWM reference chassis. No SHU PPO imports or config edits."""

from __future__ import annotations

import tomllib
from dataclasses import replace
from importlib import import_module
from pathlib import Path

import torch

# Import the workspace copy even when another RapidWM version is installed.
PACKAGE = "RapidWM_WheelLeg_RL-main.rapidwm_wheelleg"
command = import_module(f"{PACKAGE}.command")
config = import_module(f"{PACKAGE}.config")
with Path(__file__).with_name("reference.toml").open("rb") as source:
    SETTINGS = tomllib.load(source)

NAMES = ("turn_countersteer", "brake_reverse", "drive_spin_drive", "spin_run_jump_turn")
FRAMES = 200  # 4 s at 50 Hz, matching command.inject_jump_pulse's native time base


def reference_robot(name: str) -> config.RobotConfig:
    if name != "wheelbipe_v14_2":
        raise ValueError("This experiment uses the 50 Hz wheelbipe_v14_2 reference, not a calibrated J001")
    robot = config.load_robot_config(name)
    peak = tuple(SETTINGS["jump"]["peak_range"])
    if robot.sim.control_dt != 0.02 or not 0 < peak[0] < peak[1]:
        raise ValueError("Check reference control_dt (0.02 s) and jump.peak_range")
    return replace(robot, jump=replace(robot.jump, peak_range=peak))


def reference_task(name: str) -> config.TaskConfig:
    if name != "all_in_one_blind":
        raise ValueError("The four sequences require all_in_one_blind")
    return config.load_task_config(name).with_overrides(
        {"air_clear_cap": SETTINGS["jump"]["air_clear_cap"], "w_leg_center_x": 0.0}
    )


def sequences(
    vx_max: float, wz_max: float, height: tuple[float, float], jump: dict, generator: torch.Generator | None
) -> torch.Tensor:
    """Four continuous segments, each [200, 5] in native vx, vy, wz, ground height, jump order."""
    settings = SETTINGS["sequence"]

    def draw(bounds: tuple[float, float] | list[float]) -> float:
        lo, hi = bounds
        if generator is None:
            return (lo + hi) / 2
        return lo + (hi - lo) * torch.rand((), generator=generator).item()

    turn = draw(settings["turn_rad_s"])
    spin = wz_max * draw(settings["spin_fraction"])
    speed = vx_max * draw(settings["drive_fraction"])
    drive = speed
    if generator is not None:
        drive *= 1 if draw((0, 1)) < 0.5 else -1
        turn *= 1 if draw((0, 1)) < 0.5 else -1
        spin *= 1 if draw((0, 1)) < 0.5 else -1
    h = draw(height)
    blocks = torch.zeros(len(NAMES), FRAMES, 5)
    blocks[..., 3] = h
    corner, brake, rotation, takeoff = blocks
    # Vary the command edge while keeping an actual straight run before it.
    edge = int(draw((40, 76)))
    corner[:, 0] = drive
    corner[edge : edge + 40, 2] = turn
    corner[edge + 40 : edge + 80, 2] = -turn
    brake[:edge, 0] = drive
    brake[edge + 35 :, 0] = -drive
    rotation[:35, 0] = -drive
    rotation[65:125, 2] = spin
    rotation[155:185, 0] = speed
    takeoff[:35, 2] = spin
    takeoff[65:, 0] = speed * 0.75
    # Preserve the native crouch / thrust / landing pulse. Leave time to land before turning.
    peak = jump["peak_range"][1] if generator is None else draw(jump["peak_range"])
    end = command.inject_jump_pulse(
        takeoff, 105, h, peak, h_crouch=jump["h_crouch"], h_land=jump["h_land"], air_steps=jump["air_steps"]
    )
    takeoff[end + 20 :, 2] = turn
    return blocks


def continuous_mode(block: torch.Tensor, t: int, n: int, cfg: dict, g: torch.Generator) -> None:
    # The native generator calls each mode at random segment boundaries. Own the entire former
    # spin-translation clip so a segment boundary cannot truncate a braking or landing sequence.
    if t:
        return
    if len(block) != len(NAMES) * FRAMES or cfg["dt"] != 0.02:
        raise ValueError("Expected native 800-frame clips at 50 Hz")
    jump = dict(peak_range=cfg["peak"], h_crouch=cfg["h_crouch"], h_land=cfg["h_land"], air_steps=cfg["air_steps"])
    block.copy_(sequences(cfg["vx_hi"], cfg["wz_hi"], cfg["height"], jump, g).flatten(0, 1))


def training_modes() -> tuple:
    # Keep all six positions. sim_base.py selects forward terrain clips by index modulo six.
    modes = list(command._AIO_MODE_FNS)
    modes[modes.index(command._aio_mode_spin_trans)] = continuous_mode
    return tuple(modes)


def evaluation_suite(original, robot, z_stand: float, terrain, jcfg: dict, steps: int = 250) -> tuple:
    if steps < FRAMES + 5:
        raise ValueError("Use --seconds >= 4 for the continuous reference scenarios")
    cmd, lengths, names, spawns, kinds = original(robot, z_stand, terrain, jcfg, steps=steps)
    clips = list(cmd.split(lengths))
    index = names.index("spin_trans_fwd")
    for entries in (clips, lengths, names, spawns, kinds):
        entries.pop(index)
    c = robot.commands
    scenarios = sequences(c.vx_range[1], c.wz_range[1], c.height_range, jcfg, None)
    for name, segment in zip(NAMES, scenarios, strict=True):
        clips.append(torch.cat((segment, segment[-1:].expand(steps - FRAMES, -1))))
        lengths.append(steps)
        names.append(name)
        spawns.append((0.0, 0.0, 0.0))
        kinds.append("continuous")
    return torch.cat(clips), lengths, names, spawns, kinds
