"""Independent 30-second flat holds at three standard heights and six intermediate heights."""

import argparse
import json
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import torch

from shu_train.world_model import j001, reference


@torch.inference_mode()
def evaluate(ckpt: Path) -> dict:
    ev = import_module(f"{reference.PACKAGE}.eval")
    ev.POLICY_ARCHS["h7"] = reference.SETTINGS["h7"]
    j001.cpu.prepare_mj_model = j001.prepare
    ev.robot_config_from_dict = j001.asset.checkpoint_robot
    pi, cfg, saved = ev.load_policy_bundle(str(ckpt))
    if cfg.id != "shu_j001_1129" or cfg.sim.control_dt != 0.01 or cfg.sim.decimation != 5:
        raise ValueError("Expected 1129 at 500/100 Hz")
    frames = saved["policy_meta"]["goal_frames"]
    xml = ev.compile_robot_xml(cfg)
    model = mujoco.MjModel.from_xml_path(xml)
    topo = ev.RobotTopology.from_mj_model(model, cfg)
    table = j001.asset.make_reset_table(model, cfg, topo)
    heights = [0.16, table.z_stand, 0.28, 0.17, 0.19, 0.21, 0.235, 0.25, 0.27]
    n = len(heights)
    steps = 3000
    clips = torch.zeros(n, steps + frames + 1, 5)
    clips[:, :, 3] = torch.tensor(heights)[:, None]
    cmd = j001.OnlineCommands(clips.flatten(0, 1), [clips.shape[1]] * n)
    task = reference.reference_task("all_in_one_blind")
    fk = ev.DiffFK.from_mj_model(model, topo, device="cpu")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand)
    with TemporaryDirectory() as temp:
        tree = ET.parse(xml)
        tree.find("compiler").set("discardvisual", "true")
        path = Path(temp) / "flat.xml"
        tree.write(path, encoding="utf-8")
        env = j001.J001CPU(n, cfg, str(path), topo, table, cmd, mdp, eval_mode=True, randomize=False)
    history = env.observe().unsqueeze(1).repeat(1, pi.hist, 1)
    positions = torch.empty(steps + 1, n, 3)
    positions[0] = env.state()[0]
    failed = torch.zeros(steps, n, dtype=torch.bool)
    for t in range(steps):
        history = torch.cat((history[:, 1:], env.observe().unsqueeze(1)), 1)
        action = pi(history, cmd.goal(env.f, frames))
        step = env.step_core(action.nan_to_num())
        failed[t] = step["term"] | ~torch.isfinite(step["s1"]).all(1) | ~torch.isfinite(action).all(1)
        positions[t + 1] = step["s1"][:, :3]
    rows = []
    for i, h in enumerate(heights):
        row = dict(height_m=h, standard=i < 3)
        for seconds in (15, 30):
            end = seconds * 100
            failed_run = bool(failed[:end, i].any())
            r = {"failed": failed_run}
            if not failed_run:
                pos = positions[: end + 1, i]
                xy = pos[:, :2] - pos[0, :2]
                r.update(
                    peak_m=float(xy.norm(dim=1).max()),
                    net_m=float(xy[-1].norm()),
                    height_error_m=abs(float(pos[-100:, 2].mean()) - h),
                )
            row[str(seconds)] = r
        rows.append(row)
    return dict(ckpt=str(ckpt), scenarios=rows)


if __name__ == "__main__":
    from . import guide

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    guide.install()
    result = evaluate(args.ckpt)
    result.update(guide_rule=guide.RULE, guide_summary=guide.summary())
    tmp = args.out_json.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, allow_nan=False, indent=2))
    tmp.replace(args.out_json)
    print("complete", len(result["scenarios"]))
