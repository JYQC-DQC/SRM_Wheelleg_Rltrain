"""1129 RapidWM flat command sampling, differentiable costs and causal CPU MuJoCo probes."""

import argparse
import json
import math
from importlib import import_module
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import torch
import yaml

from shu_train.world_model import j001, metrics
from shu_train.world_model import reference as ref

rot = import_module(f"{ref.PACKAGE}.rotations")
POLICIES = j001.asset.ROOT / "config/policies"
P1 = yaml.safe_load((POLICIES / "p1/policy_meta.yaml").read_text(encoding="utf-8"))["training"]["commands"]
P2 = yaml.safe_load((POLICIES / "p2/policy_meta.yaml").read_text(encoding="utf-8"))
SPIN = P2["stages"]["spin"]
VARIABLE = SPIN["variable_spin"]
SPIN_CMDS = P2["training"]["commands"]
TURN_LIMIT = P1["combined_wz_limit_rad_s"]
HZ = 100
STEPS = 600
START, STOP = 50, 550


def _variable(n: int, hz: int, sign: int, g: torch.Generator) -> torch.Tensor:
    period = round(VARIABLE["resample_s"] * hz)
    mag = torch.empty(math.ceil(n / period)).uniform_(*VARIABLE["magnitude_rad_s"], generator=g)
    return sign * mag.repeat_interleave(period)[:n]


def _spin(block: torch.Tensor, t: int, n: int, cfg: dict, g: torch.Generator) -> None:
    # Generate the whole clip once so 0.5 s resampling never drifts at upstream segment boundaries.
    if t:
        return
    hz = round(1 / cfg["dt"])
    sign = 1 if torch.rand((), generator=g) < 0.5 else -1
    if torch.rand((), generator=g) < VARIABLE["episode_probability"]:
        block[:, 2] = _variable(len(block), hz, sign, g)
    else:
        # Oversample the top legal command. A regular clip can stop, but never reverses while spinning.
        top = cfg["wz_hi"]
        rates = torch.tensor(SPIN["spin_rates_rad_s"], dtype=torch.float32)
        probs = torch.tensor(SPIN["spin_probabilities"])
        i = 0
        while i < len(block):
            lo, hi = SPIN_CMDS["segment_duration_s"]
            duration = int(torch.randint(round(lo * hz), round(hi * hz) + 1, (), generator=g))
            rate = abs(float(rates[torch.multinomial(probs, 1, generator=g)]))
            if torch.rand((), generator=g) < 0.45:
                rate = top
            block[i : i + duration, 2] = sign * min(rate, top)
            i += duration
    i = 0
    while i < len(block):
        lo, hi = SPIN_CMDS["height_duration_s"]
        duration = int(torch.randint(round(lo * hz), round(hi * hz) + 1, (), generator=g))
        block[i : i + duration, 3] = torch.empty(()).uniform_(*SPIN_CMDS["height_range_m"], generator=g)
        i += duration


def _agile(block: torch.Tensor, t: int, n: int, cfg: dict, g: torch.Generator) -> None:
    ref.command._aio_mode_agile_flat(block, t, n, cfg, g)
    segment = block[t : t + n]
    segment[:, 2].clamp_(-TURN_LIMIT, TURN_LIMIT)
    if n >= 100 and torch.rand((), generator=g) < 0.5:
        # Straight launch followed by either braking or countersteering at P1's combined limit.
        sign = 1 if torch.rand((), generator=g) < 0.5 else -1
        segment[:, 0] = sign * torch.empty(()).uniform_(1.0, P1["vx_range_m_s"][1], generator=g)
        segment[:, 2] = 0
        if torch.rand((), generator=g) < 0.5:
            segment[n // 2 :, 0] = 0
        else:
            yaw = torch.empty(()).uniform_(-TURN_LIMIT, TURN_LIMIT, generator=g)
            segment[n // 3 : 2 * n // 3, 2] = yaw
            segment[2 * n // 3 :, 2] = -yaw


def _costs(state: tuple, cmd: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    p, rotation, v, omega = state[:4]
    vx = (rot.yaw_mat(rotation)[..., 0] * v).sum(-1)
    wz = (rotation[..., 2] * omega).sum(-1)
    planar = v[..., :2].square().sum(-1)
    turn = ((wz - cmd[..., 2]).square() + 0.25).sqrt() - 0.5
    lean = 1 - rotation[..., 2, 2]
    # Spin damping is in world XY. The actor never sees world position or velocity.
    spin = turn + 2 * ((planar + 0.0025).sqrt() - 0.05) + 3 * lean
    track = ((vx - cmd[..., 0]).square() + 0.04).sqrt() - 0.2
    height = (p[..., 2] - cmd[..., 3]).square()
    drive = 1.5 * track + 0.4 * turn + 0.6 * (-torch.expm1(-height / 0.001)) + 4 * lean
    return spin, drive


def install_now(trainer, spin_weight: float = 1.0, drive_weight: float = 1.0) -> None:
    """Call after J001's task setup, before trainer.train. Only alter flat modes 2 and 4."""
    if not all(math.isfinite(w) and w >= 0 for w in (spin_weight, drive_weight)):
        raise ValueError("Expected finite nonnegative spin_weight and drive_weight")
    modes = list(ref.command._AIO_MODE_FNS)
    modes[2], modes[4] = _spin, _agile
    ref.command._AIO_MODE_FNS = tuple(modes)

    class DriveMDP(trainer.UniversalMDP):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # Some appended stair/stand-up clips have the same index mod 6. Match only native clips.
            self.flat_mode = torch.tensor(
                [i % 6 if name.startswith("aio") else -1 for i, name in enumerate(self.cmd.names)], device=self.dev
            )

        def reward(self, S, f, a, a_prev, terms=False, include_term=True, a_prev2=None):
            out = super().reward(S, f, a, a_prev, terms=terms, include_term=include_term, a_prev2=a_prev2)
            mode = self.flat_mode[self.cmd.clip_id[f]]
            spin, drive = _costs(S, self.cmd.cmd_at(f))
            cost = self.control_dt * ((mode == 2) * spin_weight * spin + (mode == 4) * drive_weight * drive)
            if terms:
                return out[0] - cost, dict(out[1], drive_cost=cost)
            return out - cost

    trainer.UniversalMDP = DriveMDP


def install(trainer, spin_weight: float = 1.0, drive_weight: float = 1.0) -> None:
    """Entry hook for shu_train.world_model.__main__ before its final training_modes assignment."""
    original = trainer.train

    def train(args):
        install_now(trainer, spin_weight, drive_weight)
        args.spin_weight, args.drive_weight = spin_weight, drive_weight
        return original(args)

    trainer.train = train


def _suite(nominal: float) -> dict[str, torch.Tensor]:
    cases = {}

    def add(name, height):
        clip = torch.zeros(STEPS, 5)
        clip[:, 3] = height
        cases[name] = clip
        return clip

    for sign in (-1, 1):
        for height in (0.16, 0.20, 0.26):
            add(f"spin_{sign}_{height}", height)[START:STOP, 2] = sign * 12.0
            g = torch.Generator().manual_seed(112930)
            add(f"variable_{sign}_{height}", height)[START:STOP, 2] = _variable(STOP - START, HZ, sign, g)
        for speed, rate in ((1.0, TURN_LIMIT), (1.8, 3.0), (2.7, 2.0)):
            c = add(f"turn_{speed * sign}", nominal)
            c[START:STOP, 0] = speed * sign
            c[150:300, 2] = rate * sign
            c[300:450, 2] = -rate * sign
        for speed in (1.5, 2.7):
            add(f"accel_{speed * sign}", nominal)[START:300, 0] = speed * sign
    for height in (0.16, 0.29):
        c = add(f"height_{height}", nominal)
        c[START:STOP, 3] = height
    return cases


def _response(mask: torch.Tensor, fell: bool) -> tuple[float, bool]:
    hit = None if fell else metrics._first_hold(mask.numpy(), 20)
    return (len(mask) / HZ, True) if hit is None else ((hit + 1) / HZ, False)


def _report(cases: dict, trace: torch.Tensor, failed: torch.Tensor) -> dict:
    # s1 is the pose after one policy action. Yaw rate is measured on the robot's own z axis.
    rotation = rot.quat_to_mat(trace[..., 3:7])
    vx = (rot.yaw_mat(rotation)[..., 0] * trace[..., 7:10]).sum(-1)
    wz = (rotation[..., 2] * trace[..., 10:13]).sum(-1)
    tilt = torch.rad2deg(torch.acos(rotation[..., 2, 2].clamp(-1, 1)))
    rows = {}
    for i, (name, clip) in enumerate(cases.items()):
        state = trace[:, i]
        fell = bool(failed[:, i].any())
        h_error = (state[:, 2] - clip[:, 3]).abs()
        row = rows[name] = dict(
            fell=fell,
            tilt_p95_deg=90.0 if fell else float(torch.quantile(tilt[:, i], 0.95)),
            height_mae_m=0.20 if fell else float(h_error.mean()),
        )
        family = name.split("_")[0]
        if family in ("spin", "variable"):
            active = slice(START, STOP)
            error = (wz[active, i] - clip[active, 2]).abs()
            # Capture center excursion from spin onset through braking. Never cancel opposite displacements.
            drift = (state[START - 1 :, :2] - state[START - 1, :2]).norm(dim=-1).max()
            row[family + "_mae_rad_s"] = 12.0 if fell else float(error.mean())
            row[family + "_drift_m"] = max(1.0, float(drift)) if fell else float(drift)
            row["commands_rad_s"] = clip[START:STOP:50, 2].tolist()
            if family == "spin":
                directed = wz[START + HZ : STOP, i] * clip[START, 2].sign()
                row["steady_rad_s"] = 0.0 if fell else float(directed.mean())
        elif family == "height":
            row["height_time_s"], row["height_missed"] = _response(h_error[START:STOP] <= 0.015, fell)
        else:
            moving = clip[:, 0] != 0
            err = (vx[:, i] - clip[:, 0]).abs()
            row["drive_mae_m_s"] = 4.0 if fell else float(err[moving].mean())
            if family == "turn":
                turning = clip[:, 2] != 0
                error = (wz[turning, i] - clip[turning, 2]).abs()
                row["turn_mae_rad_s"] = 8.0 if fell else float(error.mean())
            else:
                row["accel_time_s"], row["accel_missed"] = _response(err[START:300] <= clip[START, 0].abs() * 0.1, fell)
                row.update(metrics._brake(state[299:].numpy(), fell))

    summary = dict(
        cases=len(rows),
        falls=sum(r["fell"] for r in rows.values()),
        turn_falls=sum(r["fell"] for n, r in rows.items() if n.startswith("turn_")),
        spin_falls=sum(r["fell"] for n, r in rows.items() if n.startswith(("spin_", "variable_"))),
        spin_min_rad_s=min(r["steady_rad_s"] for r in rows.values() if "steady_rad_s" in r),
    )
    for key in ("accel", "brake", "height"):
        summary[key + "_misses"] = sum(r[key + "_missed"] for r in rows.values() if key + "_missed" in r)
    for key in (
        "accel_time_s",
        "height_time_s",
        "brake_time_s",
        "brake_distance_m",
        "drive_mae_m_s",
        "turn_mae_rad_s",
        "height_mae_m",
        "spin_mae_rad_s",
        "variable_mae_rad_s",
        "spin_drift_m",
        "variable_drift_m",
        "tilt_p95_deg",
    ):
        summary[key] = mean(r[key] for r in rows.values() if key in r)
    return dict(summary=summary, scenarios=rows)


@torch.inference_mode()
def evaluate(ckpt: Path) -> dict:
    ev = import_module(f"{ref.PACKAGE}.eval")
    ev.POLICY_ARCHS["h7"] = ref.SETTINGS["h7"]
    j001.cpu.prepare_mj_model = j001.prepare
    ev.robot_config_from_dict = j001.asset.checkpoint_robot
    pi, cfg, saved = ev.load_policy_bundle(str(ckpt))
    if cfg.id != "shu_j001_1129" or cfg.sim.control_dt != 1 / HZ or cfg.sim.decimation != 5:
        raise ValueError("Expected 1129 fixed-gimbal J001 at 500/100 Hz")
    frames = saved["policy_meta"]["goal_frames"]
    xml = ev.compile_robot_xml(cfg)
    model = mujoco.MjModel.from_xml_path(xml)
    topo = ev.RobotTopology.from_mj_model(model, cfg)
    table = j001.asset.make_reset_table(model, cfg, topo)
    cases = _suite(table.z_stand)
    clips = torch.stack(list(cases.values()))
    # Causal goal(f) begins at f+1, matching the SHU online 100 Hz callback.
    padded = torch.cat((clips[:, :1], clips, clips[:, -1:].expand(-1, frames, -1)), dim=1)
    cmd = j001.OnlineCommands(padded.flatten(0, 1), [padded.shape[1]] * len(cases), names=list(cases))
    fk = ev.DiffFK.from_mj_model(model, topo, device="cpu")
    task = ref.reference_task("all_in_one_blind")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand)
    # Omit the large visual meshes from each per-route model, as in the stair benchmarks.
    with TemporaryDirectory() as temp:
        tree = ET.parse(xml)
        tree.find("compiler").set("discardvisual", "true")
        path = Path(temp) / "drive.xml"
        tree.write(path, encoding="utf-8")
        env = j001.J001CPU(len(cases), cfg, str(path), topo, table, cmd, mdp, eval_mode=True, randomize=False)
    history = env.observe().unsqueeze(1).repeat(1, pi.hist, 1)
    trace = torch.empty(STEPS, len(cases), 13)
    failures = torch.empty(STEPS, len(cases), dtype=torch.bool)
    for t in range(STEPS):
        history = torch.cat((history[:, 1:], env.observe().unsqueeze(1)), 1)
        action = pi(history, cmd.goal(env.f, frames))
        out = env.step_core(action.nan_to_num())
        failures[t] = out["term"] | ~torch.isfinite(action).all(1) | ~torch.isfinite(out["s1"]).all(1)
        trace[t] = out["s1"][:, :13].nan_to_num(posinf=0.0, neginf=0.0)
    return dict(ckpt=str(ckpt), duration_s=STEPS / HZ, **_report(cases, trace, failures))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ckpt", type=Path, required=True)
    parser.add_argument("--out_json", type=Path, required=True)
    args = parser.parse_args()
    torch.set_num_threads(1)
    report = evaluate(args.ckpt)
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps(report["summary"]))


if __name__ == "__main__":
    main()
