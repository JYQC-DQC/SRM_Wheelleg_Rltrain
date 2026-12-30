"""Independent short open-loop check of the identified CPU and Warp plants, on the training host."""

import argparse
import json
from importlib import import_module

import mujoco
import torch

from . import j001, reference
from . import j001_asset as asset


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warp", action="store_true")
    parser.add_argument("--robot", choices=asset.MODELS, default="shu_j001")
    args = parser.parse_args()
    trainer = import_module(f"{reference.PACKAGE}.train")
    evaluation = import_module(f"{reference.PACKAGE}.eval")
    j001.install(trainer, evaluation)
    reference.command._AIO_MODE_FNS = reference.training_modes()
    cfg = asset.load_robot(args.robot)
    task = reference.reference_task("all_in_one_blind")
    mj = mujoco.MjModel.from_xml_path(trainer.compile_robot_xml(cfg))
    topo = trainer.RobotTopology.from_mj_model(mj, cfg)
    reset = asset.make_reset_table(mj, cfg, topo)
    traces = {}
    report = {
        "mass_kg": float(mj.body_mass.sum()),
        "closures": mj.neq,
        "joint_count": topo.nj,
        "actions": [topo.joint_names[k] for k in topo.act_joint_idx],
        "sliders": [topo.joint_names[k] for k in topo.spring_idx],
        "max_reset_error_mm": reset.max_loop_err_mm,
        "z_stand": reset.z_stand,
    }
    for name in ["cpu", "cuda:0"] if args.warp else ["cpu"]:
        dev = torch.device(name)
        cmd, terrain, xml = trainer._build_cmd_and_terrain(cfg, task, topo, reset, dev, 1)
        fk = trainer.DiffFK.from_mj_model(mj, topo, device=dev)
        mdp = trainer.UniversalMDP(cfg, task, topo, fk, cmd, reset.q_default_leg, reset.z_stand, dev, terrain)
        cls = j001.J001CPU if name == "cpu" else j001.J001Warp
        env = cls(
            num_envs=2,
            robot_cfg=cfg,
            xml_path=xml,
            topo=topo,
            reset_table=reset,
            cmd=cmd,
            mdp=mdp,
            device=dev,
            eval_mode=True,
            randomize=False,
            terrain=terrain,
            eval_spawns=[(0.0, 0.0, 0.0)],
        )
        if cmd.cmd[:, 1].count_nonzero() or mdp.obs_dim != 22 or env.decim != 5:
            raise ValueError("Unexpected command, observation or physical time base")
        trajectory = []
        action = torch.zeros(2, 6, device=dev)
        action[1] = action.new_tensor([0.1, -0.1, 0.1, -0.1, 0.5, 0.5])
        for _ in range(10):
            result = env.step(action)
            trajectory.append(result["s1"].cpu())
        trace = torch.stack(trajectory)
        if not torch.isfinite(trace).all():
            raise FloatingPointError(f"Nonfinite {name} trajectory")
        traces[name] = trace
        report[name] = {
            "end_z_m": trace[-1, :, 2].tolist(),
            "final_hip_friction_nm": env.drive.hip_friction.tolist(),
            "cmd_frames": cmd.num_frames,
            "cmd_peak_m": float(cmd.cmd[:, 3].max()),
        }
    if args.warp:
        err = (traces["cpu"] - traces["cuda:0"]).abs()
        report["max_abs_delta_100ms"] = {
            "root_position_m": float(err[:, :, :3].max()),
            "linear_speed_m_s": float(err[:, :, 7:10].max()),
            "hip_q_rad": float(err[:, :, [13 + j for j in topo.act_leg_idx]].max()),
        }
    print(json.dumps(report, allow_nan=False))


if __name__ == "__main__":
    main()
