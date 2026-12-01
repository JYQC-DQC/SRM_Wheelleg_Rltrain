"""Generate the direct 1127 reset table with python -m shu_train.tools.direct_spawn_lookup."""

import argparse
import hashlib
import math
from pathlib import Path

import mujoco as mj
import numpy as np
import yaml

from shu_train.wheelleg.direct_spawn import DIRECT_JOINT_NAMES, LINKS, LOOKUP_PATH, SIDES

MODEL_PATH = Path(__file__).resolve().parents[3] / "experiments/shu_1127_simplified/model/simple.xml"


def _length_range(model):
    data = mj.MjData(model)
    ranges = []
    for side in SIDES:
        knee = model.joint(f"{side}_knee_joint")
        lengths = []
        for stop in knee.range:
            data.qpos[knee.qposadr] = stop
            mj.mj_kinematics(model, data)
            vector = data.body(f"{side}_drive_wheel").xpos - data.body(f"{side}_hip").xpos
            lengths.append(np.linalg.norm(vector[[0, 2]]))
        ranges.append(lengths)
    # Round inward to micrometres to keep both bounds representable inside the knee stops.
    low, high = zip(*ranges, strict=True)
    return math.ceil(max(low) * 1e6) / 1e6, math.floor(min(high) * 1e6) / 1e6


def _solve_side(model, side, lengths):
    data = mj.MjData(model)
    joints = [model.joint(f"{side}_{link}_joint").id for link in LINKS]
    pos, vel = model.jnt_qposadr[joints], model.jnt_dofadr[joints]
    hip, wheel = (model.body(f"{side}_{name}").id for name in ("hip", "drive_wheel"))
    loop_ids = [i for i in range(model.neq) if model.equality(i).name.startswith(f"{side}_")]
    if len(loop_ids) != 3:
        raise ValueError(f"expected three pin loops on {side}")
    limited = model.jnt_limited[joints].astype(bool)
    lower, upper = model.jnt_range[joints][limited].T
    wheel_jac = np.empty((3, model.nv))
    positions, slopes = [], []
    # Positive length at angle zero moves the wheel down the chassis Z axis.
    rhs = np.zeros(11)
    rhs[-1] = -1
    for length in lengths:
        for _ in range(12):
            mj.mj_fwdPosition(model, data)
            rows = (data.efc_type == mj.mjtConstraint.mjCNSTR_EQUALITY) & np.isin(data.efc_id, loop_ids)
            relative = data.xpos[wheel] - data.xpos[hip]
            error = np.r_[data.efc_pos[rows], relative[0], relative[2] + length]
            mj.mj_jacBody(model, data, wheel_jac, None, wheel)
            # The hip origin is stationary in the eight unknown joint coordinates.
            jac = np.vstack((data.efc_J.reshape(-1, model.nv)[rows], wheel_jac[[0, 2]]))[:, vel]
            if np.max(np.abs(error)) < 1e-13:
                break
            data.qpos[pos] += np.linalg.lstsq(jac, -error, rcond=None)[0]
        else:
            raise ValueError(f"{side} closure failed at {length} m")
        q = data.qpos[pos].copy()
        if np.any(q[limited] < lower) or np.any(q[limited] > upper):
            raise ValueError(f"{side} reset at {length} m exceeds a knee/slider stop")
        slope, _, rank, _ = np.linalg.lstsq(jac, rhs, rcond=None)
        if rank != len(joints) or np.max(np.abs(jac @ slope - rhs)) > 1e-10:
            raise ValueError(f"{side} singular reset tangent at {length} m")
        positions.append(q)
        slopes.append(slope)
    return positions, slopes


def generate_lookup(xml: Path = MODEL_PATH, knots: int = 65) -> dict:
    if knots < 2:
        raise ValueError("at least two length knots required")
    model = mj.MjModel.from_xml_path(str(xml))
    model.opt.jacobian = mj.mjtJacobian.mjJAC_DENSE
    if {model.joint(i).name for i in range(model.njnt)} != {*DIRECT_JOINT_NAMES, "floating_base"}:
        raise ValueError("expected direct 1127 joint names")
    low, high = _length_range(model)
    lengths = np.linspace(low, high, knots)
    q, slope = zip(*(_solve_side(model, side, lengths) for side in SIDES), strict=True)
    return {
        "source_xml_sha256": hashlib.sha256(xml.read_bytes()).hexdigest(),
        "length_range_m": [low, high],
        "sides": list(SIDES),
        "links": list(LINKS),
        "q": np.stack(q, axis=1).round(12).tolist(),
        "dq_dlength": np.stack(slope, axis=1).round(12).tolist(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xml", type=Path, default=MODEL_PATH)
    parser.add_argument("--output", type=Path, default=LOOKUP_PATH)
    args = parser.parse_args()
    table = generate_lookup(args.xml)
    args.output.write_text(yaml.safe_dump(table, sort_keys=False, default_flow_style=None, width=180), encoding="utf-8")
    print(f"{args.output}: {len(table['q'])} knots per side, {table['length_range_m']} m")


if __name__ == "__main__":
    main()
