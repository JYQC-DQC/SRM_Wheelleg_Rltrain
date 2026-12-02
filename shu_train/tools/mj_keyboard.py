"""Local keyboard-operated SHU P1-flat MuJoCo player (no robot/network connection)."""

import argparse
import json
from pathlib import Path
from time import perf_counter, sleep

import glfw
import mujoco as mj
import numpy as np
import torch
import yaml

from shu_train.tools.mj_plant import MJPlant
from shu_train.wheelleg.checkpoints import load_actor
from shu_train.wheelleg.config import load_policy, load_robot
from shu_train.wheelleg.history import HistoryBuffer
from shu_train.wheelleg.tensor_ops import observation_tensor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--xml", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true", help="Exercise the same control loop without a GUI")
    args = parser.parse_args()
    params = args.checkpoint.parent / "params"
    rp, pp = params / "robot.yaml", params / "policy_meta.yaml"
    run = json.loads((params / "run.json").read_text(encoding="utf8"))
    robot, policy = load_robot(rp), load_policy(pp)
    raw = yaml.safe_load(rp.read_text(encoding="utf8"))
    if run["task"] != "p1-flat" or run.get("asset_model_id") != raw["asset"]["model_id"]:
        raise ValueError("Expected matching P1 flat params/run.json and robot.yaml")
    bounds = yaml.safe_load(pp.read_text(encoding="utf8"))["training"]["commands"]
    torch.set_num_threads(1)
    actor = load_actor(args.checkpoint, policy, source_task="p1-flat")
    plant = MJPlant(args.xml, rp, pp)
    hist = HistoryBuffer(1, "cpu")
    previous = torch.zeros((1, 6))
    speed, turn, height = 1.0, 1.5, 0.20
    cmd = torch.zeros(1, 3)
    h = torch.tensor([[height]])
    request = torch.zeros(1, 1)
    stop_latched = False
    paused = False
    window = None
    pressed = set()

    def reset():
        nonlocal paused, stop_latched
        plant.reset()
        hist.reset(torch.tensor([0]))
        previous.zero_()
        cmd.zero_()
        paused = False
        stop_latched = True

    def key(win, k, scan, action, modifiers):
        nonlocal speed, turn, height, paused, stop_latched
        if action == glfw.RELEASE:
            pressed.discard(k)
        elif action == glfw.PRESS:
            pressed.add(k)
            if k == glfw.KEY_ESCAPE:
                glfw.set_window_should_close(win, True)
            elif k == glfw.KEY_R:
                reset()
            elif k == glfw.KEY_SPACE:
                stop_latched = True
            elif k == glfw.KEY_P:
                paused = not paused
                stop_latched = True
            elif k in (glfw.KEY_E, glfw.KEY_Q):
                height = float(np.clip(height + (0.01 if k == glfw.KEY_E else -0.01), *bounds["height_range_m"]))
            elif k in (glfw.KEY_EQUAL, glfw.KEY_MINUS):
                speed = float(
                    np.clip(speed + (0.25 if k == glfw.KEY_EQUAL else -0.25), 0.25, bounds["vx_range_m_s"][1])
                )
            elif k in (glfw.KEY_RIGHT_BRACKET, glfw.KEY_LEFT_BRACKET):
                turn = float(
                    np.clip(turn + (0.5 if k == glfw.KEY_RIGHT_BRACKET else -0.5), 0.5, bounds["wz_range_rad_s"][1])
                )

    move_keys = {
        glfw.KEY_W,
        glfw.KEY_S,
        glfw.KEY_A,
        glfw.KEY_D,
        glfw.KEY_UP,
        glfw.KEY_DOWN,
        glfw.KEY_LEFT,
        glfw.KEY_RIGHT,
    }
    if not args.smoke:
        if not glfw.init():
            raise RuntimeError("Cannot initialize GLFW; a desktop with an OpenGL driver is required")
        window = glfw.create_window(1100, 720, f"SHU MuJoCo | {args.checkpoint.stem}", None, None)
        if not window:
            glfw.terminate()
            raise RuntimeError("Cannot create MuJoCo OpenGL window")
        glfw.make_context_current(window)
        glfw.swap_interval(0)
        glfw.set_key_callback(window, key)

        def on_focus(win, focused):
            nonlocal stop_latched
            if not focused:
                pressed.clear()
                stop_latched = True

        glfw.set_window_focus_callback(window, on_focus)
        cam, opt = mj.MjvCamera(), mj.MjvOption()
        cam.distance, cam.azimuth, cam.elevation = 1.8, 140.0, -19.0
        opt.geomgroup[3:] = 0  # Do not draw collision envelopes over the visible CAD.
        opt.geomgroup[0] = 1
        scene = mj.MjvScene(plant.model, maxgeom=2000)
        ctx = mj.MjrContext(plant.model, mj.mjtFontScale.mjFONTSCALE_150)
    step = 0
    peak_tilt = 0.0
    max_x = 0.0
    screen_time = 0.0
    deadline = perf_counter()
    try:
        with torch.inference_mode():
            while (step < 300) if args.smoke else not glfw.window_should_close(window):
                if window:
                    glfw.poll_events()
                forward = int(bool(pressed & {glfw.KEY_W, glfw.KEY_UP})) - int(
                    bool(pressed & {glfw.KEY_S, glfw.KEY_DOWN})
                )
                left = int(bool(pressed & {glfw.KEY_A, glfw.KEY_LEFT})) - int(
                    bool(pressed & {glfw.KEY_D, glfw.KEY_RIGHT})
                )
                if not (pressed & move_keys) and glfw.KEY_SPACE not in pressed:
                    stop_latched = False
                vx, wz = (0.0, 0.0) if stop_latched else (forward * speed, left * turn)
                if args.smoke:
                    vx, wz = (1.0, 0.0) if 50 <= step < 180 else (0.0, 0.0)
                if not paused:
                    cmd[0, 0], cmd[0, 2], h[0, 0] = vx, wz, height
                    fields = {k: torch.from_numpy(v)[None] for k, v in plant.frame_state().items()}
                    frame = observation_tensor(
                        robot, policy, dict(fields, command=cmd, height=h, previous_action=previous)
                    )
                    hist.update(frame, True)
                    action = actor(torch.cat((frame, request), dim=-1), hist.flat())
                    if not torch.isfinite(action).all():
                        raise RuntimeError("Non-finite policy output")
                    plant.step(action[0].numpy())
                    previous.copy_(action)
                    if not np.isfinite(plant.data.qpos).all() or plant.data.warning.number.any():
                        raise RuntimeError("Invalid simulation state")
                    max_x = max(max_x, abs(float(plant.data.qpos[0])))
                    peak_tilt = max(
                        peak_tilt, np.rad2deg(np.arccos(np.clip(-plant.frame_state()["gravity"][2], -1, 1)))
                    )
                    step += 1
                if window:
                    now = perf_counter()
                    if now >= screen_time:
                        screen_time = now + 1 / 45
                        cam.lookat[:] = plant.data.qpos[:3]
                        viewport = mj.MjrRect(0, 0, *glfw.get_framebuffer_size(window))
                        mj.mjv_updateScene(plant.model, plant.data, opt, None, cam, mj.mjtCatBit.mjCAT_ALL, scene)
                        mj.mjr_render(viewport, scene, ctx)
                        mj.mjr_overlay(
                            mj.mjtFont.mjFONT_NORMAL,
                            mj.mjtGridPos.mjGRID_TOPLEFT,
                            viewport,
                            "W/S: forward/reverse   A/D: left/right   Space: stop\n"
                            "Q/E: height   -/+: speed   [/]: turn   R: reset   P: pause   Esc: exit",
                            "",
                            ctx,
                        )
                        glfw.set_window_title(
                            window,
                            f"SHU 1129 | {args.checkpoint.stem} | {'PAUSED' if paused else 'DRIVE'} | "
                            f"vx {vx:+.2f} / {speed:.2f} m/s | wz {wz:+.2f} / {turn:.2f} rad/s | "
                            f"height {height:.3f} m",
                        )
                        glfw.swap_buffers(window)
                    deadline = max(deadline + plant.step_dt, now)
                    sleep(max(0.0, deadline - perf_counter()))
        if args.smoke:
            assert max_x > 0.25 and peak_tilt < 40, (max_x, peak_tilt)
            print(f"PASS: {step} policy ticks, max |x| {max_x:.3f} m, max tilt {peak_tilt:.2f} deg")
    finally:
        if window:
            ctx.free()
            glfw.destroy_window(window)
            glfw.terminate()


if __name__ == "__main__":
    main()
