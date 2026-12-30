"""Process-local RapidWM experiment. Run from SHU-Train with python -m shu_train.world_model."""

import argparse
import json
import sys
from functools import partial
from importlib import import_module
from pathlib import Path

import torch

from . import reference as ref

trainer = import_module(f"{ref.PACKAGE}.train")
evaluation = import_module(f"{ref.PACKAGE}.eval")

# Same optimization settings as scripts/reproduce_1p6min.sh, with a directly trained H7 network.
DEFAULTS = """
--iterations 1500 --arch h7 --hist 8 --goal_frames 5 --wm_window 8 --horizon 16
--lr 0.0007 --pi_lr_mult 1.35 --boost_factor 1.6 --boost_hold 200 --wm_only_iters 50
--warmup_steps 32 --wm_batches 3 --pi_ema 0.99 --critic_epochs 3 --critic_minibatches 2
--symmetric --twin_critic --critic_smoothness 0.001 --adjoint_clip 3 --spike_scale 2
--wm_body_loss 1 --clearance_barrier 0.4 --no_compile --ckpt_every 150 --save_snapshots
--log_dir runs/shu_train/wm_reference
""".split()


def evaluate(ckpt: str, seconds: float, output: Path, *, j001: bool, causal: bool = False) -> None:
    # Collect peak height using the reward's own reference surface. dz_m measures terrain rise.
    peaks = {}

    class PeakMDP(evaluation.UniversalMDP):
        def reward(self, state, f, *args, terms=False, **kwargs):
            result = super().reward(state, f, *args, terms=terms, **kwargs)
            if terms:
                cmd = self.cmd.cmd_at(f)
                h = cmd[:, 3] + result[1]["e_height"]
                active = cmd[:, 4] > 0
                if not peaks:
                    peaks["target"] = torch.zeros_like(h)
                    peaks["height"] = torch.full_like(h, -torch.inf)
                    peaks["remaining"] = torch.zeros_like(f)
                # The last 19 frames of inject_jump_pulse have jump=0 (landing).
                remaining = torch.where(active, 38 if j001 else 19, peaks["remaining"] - 1)
                peaks["target"] = torch.where(active, torch.maximum(cmd[:, 3], peaks["target"]), peaks["target"])
                peaks["height"] = torch.where(
                    active | (peaks["remaining"] > 0), torch.maximum(h, peaks["height"]), peaks["height"]
                )
                peaks["remaining"] = remaining
            return result

    evaluation.UniversalMDP = PeakMDP
    evaluation.load_task_config = ref.reference_task
    suite = ref.evaluation_suite
    if j001:
        from .j001 import suite
    if causal:
        if not j001:
            raise ValueError("Online controls currently target the 100 Hz J001")
        from .j001 import OnlineCommands

        evaluation.CommandLib = OnlineCommands
    evaluation.build_all_in_one_eval_suite = partial(suite, evaluation.build_all_in_one_eval_suite)
    summary = evaluation.evaluate_policy(ckpt, seconds=seconds)
    summary["command_source"] = "online" if causal else "preview"
    for i, row in enumerate(summary["scenarios"]):
        if peaks["target"][i] > 0:
            row["target_peak_m"] = peaks["target"][i].item()
            row["root_peak_above_ground_m"] = None if row["fell"] else peaks["height"][i].item()
    output.parent.mkdir(exist_ok=True, parents=True)
    output.write_text(json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
    print(f"{summary['num_fell']}/{summary['num_scenarios']} fell, saved {output}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("train", "eval", "export"))
    mode = parser.parse_args(sys.argv[1:2]).mode
    # Register only in this CLI process. The upstream checkout and normal PPO entry points stay unchanged.
    trainer.POLICY_ARCHS["h7"] = ref.SETTINGS["h7"]
    if mode == "train":
        extra = argparse.ArgumentParser(add_help=False)
        extra.add_argument("--idle_weight", type=float, default=0.0)
        extra.add_argument("--stop_clips", type=int, default=0)
        extra.add_argument("--jump_vz", type=float, help="Override RapidWM's jump velocity weight")
        extra.add_argument("--air_clear", type=float, help="Override RapidWM's wheel clearance weight")
        extra.add_argument("--online_goals", action="store_true", help="Hide future joystick and button edges")
        extra.add_argument("--freeze_pi_norm", action="store_true")
        extra.add_argument("--full_flight", action="store_true", help="Prioritize entries and subsequent steps")
        extra.add_argument("--focus", type=float, default=0.0)
        extra.add_argument("--rise_guide", type=float, default=0.0)
        extra.add_argument("--rise_prob", type=float, default=0.0)
        extra.add_argument("--demo_path")
        extra.add_argument("--retain_actor", type=float, default=0.0, help="Match the warm-start policy off stairs")
        extra.add_argument("--demo_wm", type=float, default=0.0, help="Fraction of WM windows from P1")
        extra.add_argument("--demo_bc", type=float, default=0.0, help="Initial action imitation coefficient")
        extra.add_argument("--demo_end", type=float, default=0.2, help="Final fraction of imitation weight")
        extra.add_argument("--demo_batch", type=int, default=512)
        extra.add_argument("--stair_contact", action=argparse.BooleanOptionalAction, default=None)
        extra.add_argument("--stair_prob", type=float, default=0.0)
        extra.add_argument("--stair_profile", choices=("coverage", "native", "edge", "lift"), default="coverage")
        study, rest = extra.parse_known_args(sys.argv[2:])
        args = trainer.parse_args(DEFAULTS + rest)
        vars(args).update(vars(study))
        if args.robot in ("shu_j001", "shu_j001_1129"):
            from . import j001

            j001.install(trainer, evaluation, online_goals=args.online_goals)
            if args.idle_weight or args.stop_clips:
                from .stationary import install

                install(trainer, args.idle_weight, args.stop_clips)
            if "--log_dir" not in sys.argv[2:]:
                args.log_dir = f"runs/shu_train/wm_{args.robot}"
        else:
            if args.online_goals or args.stop_clips or args.idle_weight:
                parser.error("J001 online/stop experiments require --robot shu_j001 or shu_j001_1129")
            trainer.load_robot_config = ref.reference_robot
        overrides = {}
        if args.full_flight and not (args.focus and args.stair_prob):
            parser.error("--full_flight requires --focus and --stair_prob")
        if args.freeze_pi_norm or args.focus:
            if args.robot != "shu_j001_1129" or not args.resume or not 0 <= args.focus <= 0.5:
                parser.error("Focus trials require a 1129 warm start and 0 <= --focus <= 0.5")
            from . import focus

            if args.freeze_pi_norm:
                focus.freeze_norm(trainer)
            if args.focus:
                focus.install(trainer, args.focus, flight=args.full_flight)
        if args.rise_guide and (not args.rise_prob or not args.stair_prob or not 0 < args.rise_guide < float("inf")):
            parser.error("A positive finite rise guide requires --rise_prob and --stair_prob")
        if args.rise_prob:
            if args.robot != "shu_j001_1129" or args.stop_clips < 1 or not 0 < args.rise_prob < 1:
                parser.error("Prone starts need 1129, at least one stop clip and 0 < --rise_prob < 1")
            from . import rise

            j001.DriveSteps.rise_prob = args.rise_prob
        if args.stair_prob or args.stair_profile != "coverage":
            if args.robot != "shu_j001_1129" or not 0 < args.stair_prob < 1 - args.rise_prob:
                parser.error("Stair trials need --robot shu_j001_1129 and 0 < --stair_prob < 1 - rise_prob")
            from . import stairs

            overrides.update(stairs.install(trainer, args.stair_prob / (1 - args.rise_prob), args.stair_profile))
        if args.rise_prob:
            rise.install(trainer, args.rise_guide)
        if args.stair_contact is None:
            args.stair_contact = bool(args.stair_prob)
        if args.stair_contact:
            if not args.stair_prob:
                parser.error("--stair_contact requires --stair_prob")
            from . import stair_contact

            j001.DriveSteps.stair_contact = True
            stair_contact.install(trainer)
        if args.retain_actor and not (
            args.demo_bc and args.resume and args.reset_schedule and 0 < args.retain_actor < float("inf")
        ):
            parser.error("--retain_actor requires imitation and EMA warm start")
        if args.demo_wm or args.demo_bc or args.demo_path:
            if not (
                args.demo_path
                and args.stair_contact
                and args.online_goals
                and args.goal_frames == 5
                and 0 <= args.demo_wm < 1
                and 0 <= args.demo_bc < float("inf")
                and args.demo_batch > 0
                and 0 <= args.demo_end <= 1
                and (args.demo_wm or args.demo_bc)
            ):
                parser.error("Use --demo_path with a positive WM fraction or imitation weight and 5 online stair goals")
            from . import imitation

            imitation.install(trainer, args)
        for name, weight in (("w_jump_vz", args.jump_vz), ("w_air_clear", args.air_clear)):
            if weight is not None:
                if not 0 <= weight < float("inf"):
                    parser.error(f"{name} must be finite and nonnegative")
                overrides[name] = weight
        trainer.load_task_config = lambda name: ref.reference_task(name).with_overrides(overrides)
        ref.command._AIO_MODE_FNS = ref.training_modes()
        trainer.train(args)
        return

    options = argparse.ArgumentParser(prog=f"python -m shu_train.world_model {mode}")
    options.add_argument("--ckpt", required=True)
    if mode == "eval":
        options.add_argument("--seconds", type=float, default=5.0)
        options.add_argument("--causal", action="store_true", help="No advance information about driving or jump onset")
        options.add_argument("--out_json", type=Path)
        args = options.parse_args(sys.argv[2:])
        robot_id = torch.load(args.ckpt, map_location="cpu", weights_only=False)["robot_cfg"]["id"]
        is_j001 = robot_id in ("shu_j001", "shu_j001_1129")
        if is_j001:
            from . import j001

            j001.install(trainer, evaluation)
        filename = "online.json" if args.causal else "evaluation.json"
        evaluate(
            args.ckpt,
            args.seconds,
            args.out_json or Path(args.ckpt).with_name(filename),
            j001=is_j001,
            causal=args.causal,
        )
    else:
        from .c_export import finish_c_header

        options.add_argument("--out_dir")
        args = options.parse_args(sys.argv[2:])
        exporter = import_module(f"{ref.PACKAGE}.export")
        out = exporter.export_all(args.ckpt, args.out_dir or str(Path(args.ckpt).parent / "exported"))
        pi, _, _ = evaluation.load_policy_bundle(args.ckpt)
        finish_c_header(pi, out["c_header"])
        print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
