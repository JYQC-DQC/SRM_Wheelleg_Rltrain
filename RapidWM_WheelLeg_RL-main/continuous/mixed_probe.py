"""L40-only 1129 collision check on P1 rough fields and grid bars. No policy weights."""

import argparse
import json
from importlib import import_module
from pathlib import Path

import mujoco
import numpy as np
import torch

from shu_train.world_model import j001, reference

from . import guide, mixed


def _poses(atlas, flat, topo, table):
    # Aim one wheel at the field interior and straddle the long axis of a vertical bar.
    data = mujoco.MjData(flat)
    data.qpos[:3] = [0, 0, table.z_stand]
    data.qpos[list(topo.qpos_adr)] = table.q_stand
    mujoco.mj_kinematics(flat, data)
    wheels = data.xpos[list(topo.wheel_body_ids), :2]
    targets, names = [], []
    for i, row in enumerate(atlas.rows):
        x, y = atlas.rough_xy[i]
        targets.append((x + 0.037, y + 0.062))
        names.append(f"p1_rough_{row}")
        bars = (box for box in atlas.grid_boxes if box.name.startswith(f"p1_grid_{row}_"))
        bar = max(bars, key=lambda box: box.half_y)
        targets.append((bar.x_center, bar.y_center))
        names.append(bar.name)
    return [(*xy, 0.0) for xy in np.asarray(targets) - wheels[0]], wheels, names


def _exercise(env, wheels, names):
    pos = env.qpos[:, None, :2] + env.qpos.new_tensor(wheels)
    ground = env.terrain.ground_height(pos[..., 0], pos[..., 1])
    # A small vertical preload gives a positive contact force within one policy tick.
    env.qpos[:, 2] = env._nom_z + ground.amax(1) - 0.001
    env.qvel[:, 2] = -0.1
    m = env.mj_model
    wheel = np.isin(m.geom_bodyid, env.topo.wheel_body_ids)
    surface = [m.geom(name).id for name in names]
    if not np.all(m.geom_type[surface[::2]] == mujoco.mjtGeom.mjGEOM_HFIELD):
        raise AssertionError("Expected a physical height field for every rough row")
    if not np.all(m.geom_type[surface[1::2]] == mujoco.mjtGeom.mjGEOM_BOX):
        raise AssertionError("Expected physical box colliders for grid bars")
    peak = np.zeros(env.N)
    counts = []
    constraints = []
    original = env.measure_contact

    def record():
        original()
        flags = env.wp.to_torch(env.wd.overflow).tolist()
        n = int(env._nacon[0])
        nefc = int(env.wp.to_torch(env.wd.nefc).max())
        if any(flags) or n > len(env._con_ar) or nefc > env.wd.njmax:
            raise AssertionError(f"Warp overflow={flags}, contacts={n}/{len(env._con_ar)}, nefc={nefc}/{env.wd.njmax}")
        counts.append(n)
        constraints.append(nefc)
        forces = env.force_buf[:n, 2].cpu().numpy()
        load = np.zeros(env.N)
        for i, (a, b), fz in zip(env._con_wid[:n].tolist(), env._con_geom[:n].tolist(), forces, strict=True):
            if a == surface[i] and wheel[b]:
                load[i] += fz
            elif b == surface[i] and wheel[a]:
                load[i] -= fz
        np.maximum(peak, load, out=peak)

    env.measure_contact = record
    result = env.step_core(torch.zeros(env.N, env.topo.na, device=env.device))
    if env.stair_active.any() or env.rising.any() or result["term"].any() or not result["s1"].isfinite().all():
        raise AssertionError("Mixed tiles must use normal contact rules and finite upright poses")
    loads = dict(zip(names, peak.round(3).tolist(), strict=True))
    if len(counts) != 5 or not np.all(peak > 2.0):
        raise AssertionError(f"Missing wheel support on the intended collider, world Fz in N: {loads}")
    return dict(
        wheel_peak_fz_n=loads,
        contacts_per_substep=counts,
        max_constraints=max(constraints),
        overflow=0,
        guide_rule=guide.RULE,
    )


@torch.no_grad()
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=112931)
    args = parser.parse_args()
    if not Path("runs/j001_gimbal_v5").is_dir():
        parser.error("Use the existing L40 workspace")
    ev = import_module(f"{reference.PACKAGE}.eval")
    j001.warp.prepare_mj_model = j001.prepare
    j001.DriveSteps.stair_contact = True
    guide.install()
    cfg = j001.asset.load_robot("shu_j001_1129")
    flat = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(flat, cfg)
    table = j001.asset.make_reset_table(flat, cfg, topo)
    dev = torch.device("cuda:0")
    terrain, xml = mixed.arena(cfg, topo, table, device=dev, seed=args.seed, rows=(0, 8, 16))
    spawns, wheels, names = _poses(terrain.atlas, flat, topo, table)
    clip = torch.zeros(100, 5, device=dev)
    clip[:, 3] = table.z_stand
    cmd = j001.OnlineCommands(clip, [len(clip)], device=dev)
    fk = ev.DiffFK.from_mj_model(flat, topo, device=dev)
    task = reference.reference_task("all_in_one_blind")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand, dev, terrain)
    env = j001.J001Warp(
        len(spawns),
        cfg,
        str(xml),
        topo,
        table,
        cmd,
        mdp,
        device=dev,
        eval_mode=True,
        randomize=False,
        terrain=terrain,
        eval_spawns=spawns,
    )
    print(json.dumps(_exercise(env, wheels, names), allow_nan=False), flush=True)


if __name__ == "__main__":
    main()
