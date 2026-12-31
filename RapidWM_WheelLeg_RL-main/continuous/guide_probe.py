"""Cloud-only 1129 contact fixture. Replay 10 ms of real physics per tick, without policy weights."""

import argparse
import json
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import torch

from shu_train.world_model import j001, reference, stairs

from .guide import install

FLAT = (-28.0, 0.0, 0.0)
LANE = next(c for c in stairs.COURSES if c.name == "shu_10")
TREAD = (LANE.tread / 2, LANE.y, 0.0)
WHEELS = (-26.0, 0.0, 0.0)


def _fixture(path, dest, flat, table):
    # A narrow pad under one rear roller leaves its bracket, chassis and wheels clear of the pad.
    tree = ET.parse(path)
    tree.find("compiler").set("discardvisual", "true")
    dx, dy, dz = flat.body("guide_roller_01").pos
    radius = flat.geom("guide_roller_01_contact").size[0]
    for name, (x, y, _), floor in (("flat", FLAT, 0.0), ("tread", TREAD, LANE.rise)):
        top = floor + table.z_stand + dz - radius + 0.002
        ET.SubElement(
            tree.find("worldbody"),
            "geom",
            name="probe_" + name,
            type="box",
            pos=f"{x + dx} {y + dy} {top - 0.01}",
            size="0.015 0.006 0.01",
            contype="1",
            conaffinity="3",
        )
    tree.write(dest, encoding="utf-8")


def _exercise(env):
    mask = torch.ones(env.N, dtype=torch.bool, device=env.device)
    pose = env._sample_reset_batch()[2:]
    pose[2][:, 2] = -0.1  # The negative vertical speed loads both main wheels on the clean control.
    action = torch.zeros(env.N, env.topo.na, device=env.device)
    samples = []
    # Restore only the physics and drive. Exercise the production counters and term/done masks
    # uninterrupted, as an unrestrained robot would roll off this tiny fixture after the first hit.
    plant = super(j001.DriveSteps, env)
    for tick in range(1, 41):
        env.rising[2] = tick == 1  # Isolate the first protected tick, not a full prone recovery.
        if tick == 36:
            pose[0][2] = pose[0][3]  # Five clean ticks should remove one count from row 2.
        plant._apply_masked_reset_to_sim(mask, *pose)
        env.drive.reset(mask, pose[4][:, env.mdp.act_leg_idx])
        out = env.step_core(action)
        samples.append(torch.stack((env.guide_force, env.guide_counter, env.guide_failed, out["term"], out["done"])))
    force, count, failed, term, done = torch.stack(samples, dim=1).cpu()
    if not torch.isfinite(force).all() or not (force[:, :2] > 3).all() or not (force[:35, 2] > 3).all():
        raise AssertionError(f"{env.device}: missing roller load, minimum forces {force[:35].amin(0).tolist()}")
    if force[35:, 2].any() or force[:, 3].any():
        raise AssertionError(f"{env.device}: clean main-wheel contacts counted as roller load")
    expected = torch.zeros_like(count)
    expected[:, 0] = torch.arange(1, 41)
    expected[:35, 2] = torch.arange(35)
    expected[35:, 2] = 34 - 0.2 * torch.arange(1, 6)
    torch.testing.assert_close(count, expected, atol=1e-5, rtol=0)
    for result in (failed, term, done):
        torch.testing.assert_close(result, (expected >= 40).float())
    # Consume the terminal mask using the same partial reset as the training collector.
    env.step_tail_masked(out)
    expected[-1, 0] = 0
    torch.testing.assert_close(env.guide_counter.cpu(), expected[-1], atol=1e-5, rtol=0)
    if env.guide_failed.any() or env.guide_force[0] != 0:
        raise AssertionError(f"{env.device}: stale guide contact after reset")
    return dict(
        flat_min_n=force[:, 0].min().item(),
        stair_min_n=force[:, 1].min().item(),
        rise_first_n=force[0, 2].item(),
        wheels_max_n=force[:, 3].max().item(),
        flat_failure_tick=int(term[:, 0].argmax()) + 1,
        after_reset=env.guide_counter.tolist(),
    )


@torch.no_grad()
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("cpu", "warp", "both"), default="both")
    args = parser.parse_args()
    if not Path("runs/j001_gimbal_v5").is_dir():
        parser.error("Use the existing L40 workspace")
    ev = import_module(f"{reference.PACKAGE}.eval")
    j001.cpu.prepare_mj_model = j001.warp.prepare_mj_model = j001.prepare
    j001.DriveSteps.stair_contact = True
    install()
    cfg = j001.asset.load_robot("shu_j001_1129")
    task = reference.reference_task("all_in_one_blind")
    flat = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(flat, cfg)
    table = j001.asset.make_reset_table(flat, cfg, topo)
    for key, device, cls in (("cpu", "cpu", j001.J001CPU), ("warp", "cuda:0", j001.J001Warp)):
        if args.backend not in ("both", key):
            continue
        dev = torch.device(device)
        terrain, path = stairs.arena(cfg, topo, table, dev)
        clip = torch.zeros(100, 5, device=dev)
        clip[:, 3] = table.z_stand
        cmd = j001.OnlineCommands(clip, [len(clip)], device=dev)
        fk = ev.DiffFK.from_mj_model(flat, topo, device=dev)
        mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand, dev, terrain)
        with TemporaryDirectory() as temp:
            xml = Path(temp) / "roller_fixture.xml"
            _fixture(path, xml, flat, table)
            env = cls(
                4,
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
                eval_spawns=[FLAT, TREAD, FLAT, WHEELS],
            )
        print(json.dumps({key: _exercise(env)}, allow_nan=False), flush=True)


if __name__ == "__main__":
    main()
