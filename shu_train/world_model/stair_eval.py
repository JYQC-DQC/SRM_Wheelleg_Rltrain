"""J001 stair traversal from rest. Zero jump commands by default, one online press with --button."""

import argparse
import json
import math
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import mujoco
import numpy as np
import torch

from . import j001, reference, stairs

STEPS = 500
TICKS_PER_S = 500
PRESS = 55
CONTACTS = ("guide", "mount", "gimbal")
FORCE_N = j001.asset.GIMBAL["training"]["termination"]["contact_force_n"]


def _cases(holdout: bool, button: bool, up_speed: float | None = None) -> list[dict]:
    approach, speed = (1.05, 1.5) if holdout else (1.3, 1.8)
    if up_speed is not None and not 1.0 <= up_speed <= 2.0:
        raise ValueError("Use an ascent speed within the 1.0 to 2.0 m/s training range")
    cases = []
    for mode in ("up",) if button else ("up", "down", "reverse"):
        vx = -speed if mode == "reverse" else speed
        if mode == "up" and up_speed is not None:
            vx = up_speed
        for i, course in enumerate(stairs.COURSES):
            up = mode == "up"
            yaw = math.pi if mode == "down" else 0.0
            if holdout:
                yaw += math.radians(7 if i % 2 else -7)
            first = -0.1 if course.lip else 0.0
            cases.append(
                dict(
                    course=course.name,
                    direction=mode,
                    count=course.count,
                    rise_m=course.rise,
                    tread_m=course.tread,
                    lip=course.lip,
                    spawn=(first - approach if up else course.end + approach, course.y, yaw),
                    exit_x_m=course.end if up else first,
                    vx_m_s=vx,
                    height_m=0.30 if up else 0.24,
                )
            )
    return cases


def _approaches() -> list[dict]:
    # Disjoint from teacher data, standard screening, and the +/-7 degree holdout.
    cases = []
    for base in _cases(False, True):
        edge = -0.1 if base["lip"] else 0.0
        for distance, vx, height, yaw in ((0.95, 1.4, 0.29, 5), (1.45, 1.7, 0.305, -5), (1.75, 2.0, 0.3, 0)):
            spawn = (edge - distance, base["spawn"][1], math.radians(yaw))
            cases.append(dict(base, spawn=spawn, vx_m_s=vx, height_m=height))
    return cases


def _ascent_sweep(mode: str) -> list[dict]:
    high = [r for r in _cases(False, True) if r["rise_m"] >= 0.18]
    if mode == "speed":
        return [dict(r, vx_m_s=v / 10) for r in high for v in range(10, 21)]
    if mode != "entry":
        raise ValueError("Expected a speed or entry sweep")
    cases = []
    for row in high:
        if row["rise_m"] < 0.20:
            continue
        edge = -0.10 if row["lip"] else 0.0
        for vx in (1.0, 1.2, 1.8):
            for distance in (1.05, 1.30, 1.55):
                for yaw in (-5, 0, 5):
                    spawn = (edge - distance, row["spawn"][1], math.radians(yaw))
                    cases.append(dict(row, spawn=spawn, vx_m_s=vx))
    return cases


def _commands(cases: list[dict], frames: int, jump: dict, button: bool, steps: int = STEPS) -> j001.OnlineCommands:
    clips = torch.zeros(len(cases), steps + frames + 1, 5)
    for case, clip in zip(cases, clips, strict=True):
        clip[:, 0] = case["vx_m_s"]
        clip[:, 3] = case["height_m"]
    if button:
        pulse = torch.zeros(60, 5)
        n = reference.command.inject_jump_pulse(
            pulse, 0, 0.30, 0.71, h_crouch=jump["h_crouch"], h_land=jump["h_land"], air_steps=jump["air_steps"]
        )
        # Goal at frame f starts with f+1, matching the 100 Hz online controller.
        clips[:, PRESS + 1 : PRESS + 1 + 2 * n, 3:] = pulse[:n, 3:].repeat_interleave(2, dim=0)
    return j001.OnlineCommands(clips.flatten(0, 1), [clips.shape[1]] * len(cases))


class StairCPU(j001.J001CPU):
    sample_steps = STEPS

    def _init_per_env_models(self) -> None:
        super()._init_per_env_models()
        self.tick = 0
        self.samples = np.empty((self.N, self.sample_steps * self.decim, 8))
        self.contacts = np.zeros((*self.samples.shape[:2], len(CONTACTS)), dtype=bool)
        self.wheels = set(self.topo.wheel_body_ids)
        guides = {self.base_m.body(name).id for name in j001.asset.GIMBAL["asset"]["guide_body_names"]}
        self.part = {}
        for gid, body in enumerate(self.base_m.geom_bodyid):
            name = self.base_m.geom(gid).name
            if body in guides:
                self.part[gid] = CONTACTS.index("guide")
            elif name.endswith("_roller_mount"):
                self.part[gid] = CONTACTS.index("mount")
            elif name and name.startswith("gimbal_envelope"):
                self.part[gid] = CONTACTS.index("gimbal")
        self.force = np.empty(6)

    def _step_physics_substep(self, policy_ctrl, spring_ctrl) -> None:
        super()._step_physics_substep(policy_ctrl, spring_ctrl)
        root = self.topo.root_body_id
        left, right = self.topo.wheel_body_ids
        bodies = self.base_m.geom_bodyid
        for i, d in enumerate(self.datas):
            # MuJoCo contact and geometry buffers describe the start of this 2 ms tick.
            ground = set()
            for k, contact in enumerate(d.contact):
                a, b = bodies[contact.geom]
                if a and b:
                    continue
                if contact.dist <= 0:
                    ground.add(a + b)
                part = self.part.get(contact.geom[1] if a == 0 else contact.geom[0])
                if part is not None:
                    # Attribute individual point forces to geoms even when the gimbal and
                    # roller mounts share the root body. Count each part at most once per tick.
                    mujoco.mj_contactForce(self.models[i], d, k, self.force)
                    if np.linalg.norm(self.force[:3]) > FORCE_N:
                        self.contacts[i, self.tick, part] = True
            self.samples[i, self.tick] = (
                d.xpos[left, 0],
                d.xpos[right, 0],
                d.xpos[left, 1],
                d.xpos[right, 1],
                d.xmat[root, 6],
                d.xmat[root, 8],
                d.qvel[2],
                ground == self.wheels,
            )
        self.tick += 1


def _score(case: dict, trace: np.ndarray, fell: bool, radius: float) -> dict:
    sign = 1 if case["direction"] == "up" else -1
    # Use the trailing wheel in the direction of progress, including negative body vx on descent.
    rear = (sign * trace[:, :2]).min(axis=1) - radius
    side = abs(trace[:, 2:4] - case["spawn"][1]).max(axis=1)
    invalid = (side > 1.8) | ~np.isfinite(trace).all(axis=1)
    valid = ~np.maximum.accumulate(invalid)
    end = sign * case["exit_x_m"]
    edges = end - np.arange(case["count"]) * case["tread_m"]
    crossed = int((edges < rear[valid].max(initial=-np.inf)).sum())
    stable = valid & (rear > end) & (trace[:, 5] >= math.cos(math.radians(15)))
    stable &= (abs(trace[:, 6]) < 0.25) & (trace[:, 7] == 1)
    hold = round(0.15 * TICKS_PER_S)
    periods = np.flatnonzero(np.convolve(stable, np.ones(hold), "full") >= hold)
    settled = (int(periods[0]) + 1) / TICKS_PER_S if len(periods) else None
    left_lane = bool(invalid.any())
    passed = settled is not None and not (fell or left_lane) and rear[-1] > end
    stalled = not (fell or left_lane or passed) and rear[-1] <= end and rear[-1] - rear[-TICKS_PER_S] < 0.05
    peak = np.degrees(np.arcsin(np.clip(abs(trace[valid, 4]).max(initial=0), 0, 1)))
    tilt = np.degrees(np.arccos(np.clip(trace[valid, 5].min(initial=1), -1, 1)))
    return dict(
        **case,
        steps_crossed=crossed,
        progress=crossed / case["count"],
        peak_pitch_deg=float(peak),
        peak_tilt_deg=float(tilt),
        fell=fell,
        off_lane=left_lane,
        stalled=bool(stalled),
        settled_s=settled,
        passed=bool(passed),
    )


def _trial_score(case: dict, samples: np.ndarray, end_tick: int, radius: float) -> dict:
    # Never include motion after the first terminal tick. A later failure, departure or retreat
    # must not change the verdict on the exact same trace at an earlier deadline.
    trace = samples if end_tick < 0 else samples[:end_tick]
    row = _score(case, trace, end_tick >= 0, radius)
    for deadline in (5, 8):
        limit = deadline * TICKS_PER_S
        if limit < len(samples):
            fell = 0 <= end_tick <= limit
            row[f"passed_{deadline}s"] = _score(case, trace[:limit], fell, radius)["passed"]
    return row


def _summary(rows: list[dict]) -> dict:
    result = {}
    for part in (*CONTACTS, "non_exempt"):
        key = f"{part}_contact_s"
        if key in rows[0]:
            result[f"{part}_contact_cases"] = sum(1 for r in rows if r[key] > 0)
            result[f"passed_{part}_contact_cases"] = sum(1 for r in rows if r[key] > 0 and r["passed"])
    for mode in ("", "up", "down", "reverse"):
        sub = [r for r in rows if not mode or r["direction"] == mode]
        prefix = mode + "_" if mode else ""
        result[prefix + "cases"] = len(sub)
        for key, name in (("passed", "passed"), ("fell", "falls"), ("stalled", "stalls"), ("off_lane", "off_lane")):
            result[prefix + name] = sum(r[key] for r in sub)
        for key in ("passed_5s", "passed_8s"):
            if key in rows[0]:
                result[prefix + key] = sum(r[key] for r in sub)
        result[prefix + "progress" if mode else "progress_mean"] = (
            sum(r["progress"] for r in sub) / len(sub) if sub else None
        )
    return result


def _duration_steps(approaches: bool, extended: bool, seconds: int | None) -> int:
    if seconds is None:
        return 800 if extended else 700 if approaches else STEPS
    if extended or type(seconds) is not int or seconds not in range(5, 11):
        raise ValueError("Use --extended or --seconds 5 through 10")
    return seconds * 100


class _OnnxPolicy:
    def __init__(self, path: Path) -> None:
        import onnxruntime as ort

        from .play import policy_frames

        options = ort.SessionOptions()
        options.intra_op_num_threads = options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
        self.hist, self.frames = policy_frames(self.session)

    def __call__(self, obs: torch.Tensor, goal: torch.Tensor) -> torch.Tensor:
        # The deployed ONNX has a fixed batch of one. Keep each route's observation history separate.
        inputs = zip(obs.flatten(1).numpy(), goal.numpy(), strict=True)
        actions = [self.session.run(None, {"obs_hist_flat": o[None], "goal": g[None]})[0] for o, g in inputs]
        return torch.from_numpy(np.concatenate(actions))


@torch.inference_mode()
def evaluate(
    ckpt: Path | None,
    holdout: bool = False,
    button: bool = False,
    physical: bool = False,
    *,
    stair_contact: bool = False,
    teacher: Path | None = None,
    approaches: bool = False,
    extended: bool = False,
    seconds: int | None = None,
    up_speed: float | None = None,
    sweep: str | None = None,
) -> dict:
    if physical and stair_contact:
        raise ValueError("Use one stair termination rule at a time")
    if (ckpt is None) == (teacher is None) or (teacher is not None and button):
        raise ValueError("Use one controller. P1 teachers support unassisted ascent only")
    ev = import_module(f"{reference.PACKAGE}.eval")
    ev.POLICY_ARCHS["h7"] = reference.SETTINGS["h7"]
    j001.cpu.prepare_mj_model = j001.prepare
    ev.robot_config_from_dict = j001.asset.checkpoint_robot
    if approaches and sweep is not None:
        raise ValueError("Select either --approaches or --sweep")
    if (approaches or sweep is not None) and (button or holdout or up_speed is not None):
        raise ValueError("Approach tests and sweeps require unassisted ascents and their own spawns and speeds")
    if sweep is not None:
        cases = _ascent_sweep(sweep)
    else:
        cases = _approaches() if approaches else _cases(holdout, button, up_speed)
    duration = _duration_steps(approaches, extended, seconds)
    if teacher is not None:
        from .demonstrations import Teacher

        cases = [c for c in cases if c["direction"] == "up"]
        pi = Teacher(teacher, len(cases))
        cfg = j001.asset.load_robot("shu_j001_1129")
        frames, iteration = 5, None
    elif ckpt.suffix.lower() == ".onnx":
        pi = _OnnxPolicy(ckpt)
        cfg = j001.asset.load_robot("shu_j001_1129")
        frames, iteration = pi.frames, None
    else:
        pi, cfg, saved = ev.load_policy_bundle(str(ckpt))
        frames, iteration = saved["policy_meta"]["goal_frames"], saved["iteration"]
    if cfg.id != "shu_j001_1129" or cfg.sim.control_dt != 0.01 or cfg.sim.decimation != 5:
        raise ValueError("Expected 1129 fixed-gimbal J001 checkpoint at 500/100 Hz")
    flat = mujoco.MjModel.from_xml_path(ev.compile_robot_xml(cfg))
    topo = ev.RobotTopology.from_mj_model(flat, cfg)
    table = j001.asset.make_reset_table(flat, cfg, topo)
    terrain, path = stairs.arena(cfg, topo, table, device="cpu")
    cmd = _commands(cases, frames, cfg.resolved_jump(table.z_stand, topo.chassis_bottom_offset), button, duration)
    fk = ev.DiffFK.from_mj_model(flat, topo, device="cpu")
    task = reference.reference_task("all_in_one_blind")
    mdp = ev.UniversalMDP(cfg, task, topo, fk, cmd, table.q_default_leg, table.z_stand, terrain=terrain)

    class EvalCPU(StairCPU):
        pass

    EvalCPU.stair_contact = stair_contact
    EvalCPU.sample_steps = duration
    with TemporaryDirectory() as temp:
        # Avoid copying ~350 MB of visual meshes per case. Retain all contact geometry and body inertias.
        tree = ET.parse(path)
        tree.find("compiler").set("discardvisual", "true")
        xml = Path(temp) / "stairs.xml"
        tree.write(xml, encoding="utf-8")
        env = EvalCPU(
            len(cases),
            cfg,
            str(xml),
            topo,
            table,
            cmd,
            mdp,
            eval_mode=True,
            randomize=False,
            terrain=terrain,
            eval_spawns=[c["spawn"] for c in cases],
        )
    if teacher is None:
        history = env.observe().unsqueeze(1).repeat(1, pi.hist, 1)
    if stair_contact:
        forces = np.empty((env.N, duration))
        counters = np.empty_like(forces)
    end = np.full(len(cases), -1, dtype=np.int64)
    for t in range(duration):
        obs = env.observe()
        if teacher is None:
            history = torch.cat((history[:, 1:], obs.unsqueeze(1)), 1)
            obs = history
        a = pi(obs, cmd.goal(env.f, frames))
        # No auto-reset or credit after a failure. Close each trace at its first terminal tick.
        out = env.step_core(a.nan_to_num())
        if stair_contact:
            forces[:, t] = env.stair_force.numpy()
            counters[:, t] = env.stair_counter.numpy()
        finite = torch.isfinite(out["s1"]).all(1) & torch.isfinite(a).all(1)
        stop = out["term"]
        if physical:
            # Independent check without relative height or chassis clearance predictors.
            p, rotation, v, *_ = env.state()
            stop = out["contact_hit"] | (p[:, 2] < -0.20) | (rotation[:, 2, 2] < mdp.term_tilt_cos)
            stop |= v.norm(dim=1) > mdp.term_speed
        for i in np.flatnonzero((end < 0) & (stop | ~finite).numpy()):
            end[i] = env.tick
            cases[i]["failure_s"] = env.tick / TICKS_PER_S
            cases[i]["failure_x_m"] = float(out["s1"][i, 0]) if finite[i] else None
            if not finite[i]:
                cases[i]["failure_type"] = "nonfinite"
            elif stair_contact:
                cases[i]["failure_type"] = "sustained_contact_or_tilt" if env.stair_failed[i] else "state_limit"
            else:
                cases[i]["failure_type"] = "chassis_contact" if out["contact_hit"][i] else "state_limit"
    rows = []
    for i, case in enumerate(cases):
        tick = env.tick if end[i] < 0 else end[i]
        row = _trial_score(case, env.samples[i], int(end[i]), cfg.wheel_radius)
        for j, part in enumerate(CONTACTS):
            row[f"{part}_contact_s"] = int(np.count_nonzero(env.contacts[i, :tick, j])) / TICKS_PER_S
        if stair_contact:
            steps = tick // env.decim
            row.update(
                peak_counter_s=float(counters[i, :steps].max()) * cfg.sim.control_dt,
                peak_non_exempt_force_n=float(forces[i, :steps].max()),
                non_exempt_contact_s=int(np.count_nonzero(forces[i, :steps] > FORCE_N)) * cfg.sim.control_dt,
            )
        rows.append(row)
    return dict(
        ckpt=str(teacher if teacher is not None else ckpt),
        teacher=teacher is not None,
        iteration=iteration,
        robot=cfg.id,
        holdout=holdout,
        physical=physical,
        stair_contact=stair_contact,
        contact_notes=f"Guide/mount/gimbal times use individual points above {FORCE_N:g} N at 500 Hz. "
        "Non-exempt time counts 100 Hz intervals with any substep above threshold by body resultant. "
        "Peak counter includes tilt and decay. Measurements end at first failure.",
        approaches=approaches,
        sweep=sweep,
        up_speed_m_s=None if approaches or sweep is not None else cases[0]["vx_m_s"],
        duration_s=duration / 100,
        press_s=PRESS / 100 if button else None,
        jump_target_m=0.71 if button else None,
        rule="Both wheels beyond exit, wheels-only contact, tilt <=15 deg and |vz| <0.25 m/s for 0.15 s. "
        "No termination, retreat behind exit at finish, or wheel centers outside lane over the trial.",
        summary=_summary(rows),
        scenarios=rows,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    controller = parser.add_mutually_exclusive_group(required=True)
    controller.add_argument("--ckpt", type=Path, help="1129 RapidWM checkpoint or exported policy.onnx")
    controller.add_argument("--teacher", type=Path, help="Replay an archived P1 teacher on the 10 ascents")
    parser.add_argument("--out_json", type=Path, required=True)
    parser.add_argument(
        "--approaches", action="store_true", help="30 further ascents without jump requests (default 7 s)"
    )
    timing = parser.add_mutually_exclusive_group()
    timing.add_argument("--extended", action="store_true", help="Retest the selected routes for 8 s")
    timing.add_argument(
        "--seconds", type=int, choices=range(5, 11), help="Trial duration, including approach and landing"
    )
    parser.add_argument("--holdout", action="store_true", help="1.05 m approach, +/-7 degrees, 1.5 m/s")
    parser.add_argument("--up_speed", type=float, help="Override ascent only, in m/s (1.0 to 2.0)")
    parser.add_argument("--sweep", choices=("speed", "entry"), help="44 speed or 81 entry tests on high stairs")
    parser.add_argument("--button", action="store_true", help="Ascent only, one 0.71 m jump request at 0.55 s")
    rules = parser.add_mutually_exclusive_group()
    rules.add_argument("--physical", action="store_true", help="Ignore predictive height and clearance stops only")
    rules.add_argument("--stair_contact", action="store_true", help="Use the stair contact and tilt counter")
    args = parser.parse_args()
    if args.teacher and args.button:
        parser.error("--teacher does not support --button")
    torch.set_num_threads(1)
    result = evaluate(
        args.ckpt,
        args.holdout,
        args.button,
        args.physical,
        stair_contact=args.stair_contact,
        teacher=args.teacher,
        approaches=args.approaches,
        extended=args.extended,
        seconds=args.seconds,
        up_speed=args.up_speed,
        sweep=args.sweep,
    )
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(result, allow_nan=False, indent=2), encoding="utf-8")
    print(json.dumps(result["summary"]))


if __name__ == "__main__":
    main()
