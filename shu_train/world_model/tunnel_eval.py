"""Sweep the F then J timing for the fixed-gimbal J001 on the 30 cm Sim2Sim tunnel."""

import argparse
import json
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import numpy as np
import torch

from . import j001, reference


def _scene(source: str, destination: Path) -> None:
    # Translate play_map.PlayMap's physical geometry by (-127,+53,0). The remote host needs no atlas assets.
    tree = ET.parse(source)
    world = tree.find("worldbody")
    world.find("geom[@name='floor']").attrib.update(type="box", pos="2 53 -0.05", size="22 59 0.05")
    surface = dict(type="box", contype="1", conaffinity="3", friction="1.15 0.02 0.001")
    ET.SubElement(world, "geom", name="tunnel_beam", pos="0.175 0 0.29", size="0.175 0.48 0.01", **surface)
    for side in (-1, 1):
        y = side * 0.44
        for name, z, size in (("curb", 0.08, "1.525 0.04 0.08"), ("post", 0.21, "0.175 0.04 0.05")):
            ET.SubElement(world, "geom", name=f"tunnel_{name}_{side}", pos=f"0.175 {y} {z}", size=size, **surface)
    tree.write(destination, encoding="utf-8")


class TunnelCPU(j001.J001CPU):
    def _init_per_env_models(self) -> None:
        super()._init_per_env_models()
        m = self.base_m
        self.floor = m.geom("floor").id
        self.beam = m.geom("tunnel_beam").id
        self.wheels = set(self.topo.wheel_body_ids)
        self.root = self.topo.root_body_id
        self.ids = np.flatnonzero((m.geom_bodyid != 0) & ((m.geom_contype | m.geom_conaffinity) != 0))
        self.bounds = m.geom_aabb[self.ids]
        self.stable = np.zeros(self.N, dtype=int)
        self.supported = np.zeros(self.N, dtype=bool)
        self.records = [
            dict(
                takeoff_s=None,
                peak_m=None,
                over_beam=False,
                first_touch=None,
                beam_hit=False,
                rail_hit=False,
                first_obstacle_s=None,
                settled_s=None,
                fell=False,
            )
            for _ in self.datas
        ]

    def _min_axis(self, d, axis: int) -> float:
        # Conservative whole-robot bound, including the gimbal. Transform each collision geom's local box.
        axes = d.geom_xmat[self.ids, 3 * axis : 3 * axis + 3]
        center = d.geom_xpos[self.ids, axis] + (axes * self.bounds[:, :3]).sum(1)
        return float((center - (abs(axes) * self.bounds[:, 3:]).sum(1)).min())

    def _step_physics_substep(self, policy_ctrl, spring_ctrl) -> None:
        super()._step_physics_substep(policy_ctrl, spring_ctrl)
        m = self.base_m
        for i, (d, row) in enumerate(zip(self.datas, self.records, strict=True)):
            if row["fell"]:
                continue
            # mj_step leaves contact geometry at the beginning of this physics tick.
            t = round(d.time - m.opt.timestep, 6)
            x, y, z = map(float, d.xpos[self.root])
            ground = set()
            obstacle = False
            for c in d.contact:
                if c.dist > 0:
                    continue
                a, b = map(int, c.geom)
                if m.geom_bodyid[a]:
                    a, b = b, a
                if m.geom_bodyid[a]:
                    continue
                if a == self.floor:
                    ground.add(int(m.geom_bodyid[b]))
                else:
                    obstacle = True
                    row["beam_hit" if a == self.beam else "rail_hit"] = True
                    if row["first_obstacle_s"] is None:
                        row["first_obstacle_s"] = t
            if ground & self.wheels:
                self.supported[i] = True
            if t < row["press_s"]:
                continue
            if row["peak_m"] is None:
                row["distance_at_press_m"] = -x
            if row["first_touch"] is None:
                row["peak_m"] = max(row["peak_m"] or z, z)
            if row["takeoff_s"] is None and self.supported[i] and not ground and not obstacle:
                wheel_z = d.xpos[list(self.wheels), 2].min()
                if d.qvel[2] > 0 and wheel_z - self.robot_cfg.wheel_radius > 0.01:
                    row["takeoff_s"] = t
            if row["takeoff_s"] is None:
                continue
            if row["first_touch"] is None:
                if not ground and not obstacle:
                    if 0 < x < 0.35 and abs(y) < 0.4 and self._min_axis(d, 2) > 0.30:
                        row["over_beam"] = True
                    continue
                row["first_touch"] = dict(
                    time_s=t,
                    root_x_m=x,
                    rear_x_m=self._min_axis(d, 0),
                    wheels_only=bool(ground and ground <= self.wheels and not obstacle),
                )
            stable = (
                ground == self.wheels
                and not obstacle
                and d.xmat[self.root, 8] >= np.cos(np.deg2rad(15))
                and abs(d.qvel[2]) < 0.25
                and self._min_axis(d, 0) > 0.35
            )
            self.stable[i] = self.stable[i] + 1 if stable else 0
            if row["settled_s"] is None and self.stable[i] * m.opt.timestep >= 0.15:
                row["settled_s"] = t


@torch.inference_mode()
def evaluate(ckpt: Path, vx: float = 1.8) -> dict:
    ev = import_module(f"{reference.PACKAGE}.eval")
    ev.POLICY_ARCHS["h7"] = reference.SETTINGS["h7"]
    j001.install(import_module(f"{reference.PACKAGE}.train"), ev)
    pi, cfg, saved = ev.load_policy_bundle(str(ckpt))
    if cfg.id != "shu_j001_1129" or cfg.sim.control_dt != 0.01 or cfg.sim.decimation != 5:
        raise ValueError("Expected 1129 fixed-gimbal J001 checkpoint at 500/100 Hz")
    frames = saved["policy_meta"]["goal_frames"]
    if not 0 < vx <= cfg.commands.vx_range[1]:
        raise ValueError("Tunnel approach speed must lie inside the positive training range")
    presses = range(90 if vx <= 1.8 else 45, 211 if vx <= 1.8 else 166, 5)
    steps = 400
    with TemporaryDirectory() as td:
        path = Path(td) / "tunnel.xml"
        _scene(ev.compile_robot_xml(cfg), path)
        model = mujoco.MjModel.from_xml_path(str(path))
        topo = ev.RobotTopology.from_mj_model(model, cfg)
        table = ev.calibrate_reset_table(model, cfg, topo)
        jump = cfg.resolved_jump(table.z_stand, topo.chassis_bottom_offset)
        pulse = torch.zeros(60, 5)
        n = reference.command.inject_jump_pulse(
            pulse, 0, table.z_stand, 0.71, h_crouch=jump["h_crouch"], h_land=jump["h_land"], air_steps=jump["air_steps"]
        )
        clips = torch.zeros(len(presses), steps + frames + 1, 5)
        clips[:, :, 0] = vx
        clips[:, :, 3] = table.z_stand
        for i, press in enumerate(presses):
            clips[i, press + 1 : press + 1 + n * 2, 3:] = pulse[:n, 3:].repeat_interleave(2, dim=0)
        cmd = j001.OnlineCommands(clips.flatten(0, 1), [clips.shape[1]] * len(presses))
        task = reference.reference_task("all_in_one_blind")
        fk = ev.DiffFK.from_mj_model(model, topo, device="cpu")
        mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand)
        env = TunnelCPU(
            len(presses),
            cfg,
            str(path),
            topo,
            table,
            cmd,
            mdp,
            eval_mode=True,
            randomize=False,
            eval_spawns=[(-3.0, 0.0, 0.0)],
        )
    for row, press in zip(env.records, presses, strict=True):
        row["press_s"] = press / 100
    history = env.observe().unsqueeze(1).repeat(1, pi.hist, 1)
    for _ in range(steps):
        history = torch.cat((history[:, 1:], env.observe().unsqueeze(1)), dim=1)
        action = pi(history, cmd.goal(env.f, frames))
        out = env.step(action)
        failed = out["term"] | ~torch.isfinite(out["s1"]).all(1) | ~torch.isfinite(action).all(1)
        for i in failed.nonzero().flatten().tolist():
            env.records[i]["fell"] = True
    for row in env.records:
        first = row["first_touch"]
        row["passed"] = bool(
            row["over_beam"]
            and first
            and first["wheels_only"]
            and first["rear_x_m"] > 0.35
            and row["settled_s"] is not None
            and not (row["beam_hit"] or row["rail_hit"] or row["fell"])
        )
    return dict(
        ckpt=str(ckpt),
        iteration=saved["iteration"],
        robot=cfg.id,
        start_x_m=-3,
        vx_cmd_m_s=vx,
        duration_s=4,
        jump_target_m=0.71,
        beam_top_m=0.30,
        beam_bottom_m=0.28,
        lane_width_m=0.8,
        settled_rule="After first wheel-only landing beyond x=0.35: both wheels only, tilt <=15 deg, "
        "|vz| <0.25 m/s, whole collision envelope behind beam for 0.15 s, no termination within 4 s",
        passed_press_s=[r["press_s"] for r in env.records if r["passed"]],
        scenarios=env.records,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--vx", type=float, default=1.8)
    parser.add_argument("--out_json", type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    result = evaluate(args.ckpt, args.vx)
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(result, allow_nan=False, indent=2), encoding="utf-8")
    print("passed_press_s", result["passed_press_s"])


if __name__ == "__main__":
    main()
