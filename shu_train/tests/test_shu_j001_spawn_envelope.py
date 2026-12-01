"""Reproduce the J001 working-envelope and spawn experiments with pytest -s."""

import itertools
import json
import os
from pathlib import Path

import numpy as np
import pytest
import torch
import yaml

from shu_train.wheelleg.direct_spawn import DIRECT_JOINT_NAMES, SIDES, direct_coordinates
from shu_train.wheelleg.shu_air_clearance import AirBirthClearance, retry_air_births
from shu_train.wheelleg.shu_spawn import (
    AIR,
    ORDINARY,
    RECOVERY,
    AssetSpawnState,
    DirectSpawnConfig,
    sample_direct_spawn,
)

CONFIG = Path(__file__).resolve().parents[1] / "config"
ROBOT = yaml.safe_load((CONFIG / "robot.yaml").read_text(encoding="utf-8"))
TRAINING = ROBOT["training"]
ACTIVE = [DIRECT_JOINT_NAMES.index(n) for n in ROBOT["asset"]["active_joint_names"]]


def spawn_config():
    fields = TRAINING["shu_spawn"].copy()
    del fields["ik_branch"]
    return DirectSpawnConfig(
        **fields, **{k: TRAINING[k] for k in ("hip_pivot_positions_b_m", "wheel_radius_m", "spawn_clearance_m")}
    )


def test_hip_target_intervals_cover_all_births():
    cfg = spawn_config()
    lo, hi = (np.array([TRAINING[k][i] for i in (0, 1, 3, 4)]) for k in ("joint_lower_rad", "joint_upper_rad"))
    assert all(TRAINING[k][i] is None for k in ("joint_lower_rad", "joint_upper_rad") for i in (2, 5))
    for kind, bounds in ((ORDINARY, cfg.ordinary_length_m), (AIR, cfg.air_length_m), (RECOVERY, cfg.recovery_length_m)):
        length = torch.linspace(*bounds, 513, dtype=torch.float64)[:, None].expand(-1, 2)
        if kind == RECOVERY:
            angles = [
                sign * (h / length).acos()
                for sign, heights in ((-1, cfg.recovery_forward_leg_height_m), (1, cfg.recovery_rear_leg_height_m))
                for h in heights
            ]
        else:
            interval = cfg.ordinary_angle_rad if kind == ORDINARY else (-np.pi / 4, np.pi / 4)
            angles = [torch.full_like(length, a) for a in interval]
        for angle in angles:
            q = direct_coordinates(length, angle)[0][:, [ACTIVE[i] for i in (0, 1, 3, 4)]].numpy()
            margin = TRAINING["joint_target_margin_rad"]
            assert np.all((q >= lo + margin) & (q <= hi - margin))


@pytest.fixture(scope="module", params=["j001", "1129"])
def audit_model(request):
    mj = pytest.importorskip("mujoco")
    from shu_train.tools.direct_spawn_lookup import MODEL_PATH

    if request.param == "j001":
        path = Path(os.environ.get("SHU_DIRECT_SPAWN_XML", MODEL_PATH))
    else:
        other = os.environ.get("SHU_1129_SPAWN_XML")
        if not other:
            pytest.skip("set SHU_1129_SPAWN_XML to the fixed-gimbal XML")
        path = Path(other)
    if not path.is_file():
        pytest.skip(f"external MuJoCo model required: {path}")
    spec = mj.MjSpec.from_file(str(path))
    for geom in spec.geoms:
        if geom.contype == 1:
            geom.conaffinity |= 1
    spec.option.disableflags |= mj.mjtDisableBit.mjDSBL_FILTERPARENT
    spec.option.jacobian = mj.mjtJacobian.mjJAC_DENSE
    model = spec.compile()
    is_1129 = request.param == "1129"
    assert (model.neq, model.nv - 6) == ((10, 42) if is_1129 else (6, 38))
    return model, is_1129


def inspect_states(model, is_1129, q, qd, root):
    import mujoco as mj

    data = mj.MjData(model)
    ids = [model.joint(n).id for n in DIRECT_JOINT_NAMES]
    columns = list(range(len(ids)))
    # 1129 drives four 1:1 sprockets in addition to the four linked hip/crank hinges.
    if is_1129:
        for side in SIDES:
            for sprocket, link in (("front", "hip"), ("rear", "crank")):
                ids.append(model.joint(f"{side}_{sprocket}_sprocket_joint").id)
                columns.append(DIRECT_JOINT_NAMES.index(f"{side}_{link}_joint"))
    limited = np.flatnonzero(model.jnt_limited)
    geoms = np.flatnonzero(model.geom_contype == 1)
    floor = model.geom("ground").id
    allowed = {
        frozenset((f"{side}_crank_contact", f"{side}_{partner}_contact"))
        for side in SIDES
        for partner in ("hip", "front_link")
    }
    interactions = set()
    gimbal_overlap = {}
    minimum_gap = np.empty(len(q))
    max_pin = max_rate = 0.0
    for row in range(len(q)):
        data.qpos[:7] = root[row, :7]
        data.qpos[model.jnt_qposadr[ids]] = q[row, columns]
        data.qvel[:3] = root[row, 7:10]
        rotation = np.empty(9)
        mj.mju_quat2Mat(rotation, root[row, 3:7])
        data.qvel[3:6] = rotation.reshape(3, 3).T @ root[row, 10:]
        data.qvel[model.jnt_dofadr[ids]] = qd[row, columns]
        mj.mj_forward(model, data)
        position = data.qpos[model.jnt_qposadr[limited]]
        assert np.all((position >= model.jnt_range[limited, 0]) & (position <= model.jnt_range[limited, 1]))
        eq = data.efc_type == mj.mjtConstraint.mjCNSTR_EQUALITY
        assert eq.sum() == (22 if is_1129 else 18)
        pin = model.eq_type[data.efc_id[eq]] == mj.mjtEq.mjEQ_CONNECT
        max_pin = max(max_pin, np.linalg.norm(data.efc_pos[eq][pin].reshape(6, 3), axis=1).max())
        if is_1129:
            assert np.abs(data.efc_pos[eq][~pin]).max() < 1e-7
        max_rate = max(max_rate, np.abs(data.efc_J.reshape(-1, model.nv)[eq] @ data.qvel).max())
        for a, b, dist in zip(data.contact.geom1, data.contact.geom2, data.contact.dist, strict=True):
            if a != floor and b != floor and dist < -1e-6:
                pair = frozenset((model.geom(a).name, model.geom(b).name))
                if is_1129 and "gimbal_envelope" in pair:
                    (partner,) = pair - {"gimbal_envelope"}
                    gimbal_overlap[partner] = min(gimbal_overlap.get(partner, 0), float(dist))
                else:
                    assert pair in allowed, (row, pair, dist)
                    interactions.add(pair)
        minimum_gap[row] = min(mj.mj_geomDistance(model, data, floor, g, 2.0, None) for g in geoms)
    assert max_pin < 1e-7 and max_rate < 4e-6
    if is_1129:
        print("1129 gimbal envelope penetration (m)", gimbal_overlap)
        assert gimbal_overlap["right_hip_contact"] < -0.001
    print(f"n={len(q)} pin_m={max_pin:.3g} Jv_inf={max_rate:.3g} known_pairs={len(interactions)}")
    return minimum_gap


def test_mujoco_coupled_workspace(audit_model):
    model, is_1129 = audit_model
    # Opposite legs independently permuted across the same grid.
    cfg = spawn_config()
    cells = np.array(list(itertools.product(np.linspace(*cfg.ordinary_length_m, 65), np.linspace(-2, 2, 81))))
    opposite = cells[np.random.default_rng(1129).permutation(len(cells))]
    length, angle = (torch.from_numpy(np.column_stack((cells[:, i], opposite[:, i]))) for i in (0, 1))
    signs = torch.tensor(list(itertools.product((-1.0, 1.0), repeat=4)), dtype=length.dtype)
    rates = signs[torch.arange(len(cells)) % 16].reshape(-1, 2, 2) * cfg.leg_speed_rad_s[1]
    q, qd = direct_coordinates(length, angle, active_qd=rates)
    for link in ("knee", "spring_barrel"):
        idx = [DIRECT_JOINT_NAMES.index(f"{side}_{link}_joint") for side in SIDES]
        print(
            link, "q min/max, max |qd|", q[:, idx].min().item(), q[:, idx].max().item(), qd[:, idx].abs().max().item()
        )
    root = np.zeros((len(q), 13))
    root[:, 2:4] = 1
    inspect_states(model, is_1129, q.numpy(), qd.numpy(), root)
    print("drive extrema", q[:, ACTIVE].amin(0).tolist(), q[:, ACTIVE].amax(0).tolist())
    if not is_1129:
        legs = ROBOT["leg_indices"]
        drive = q[:, [ACTIVE[i] for i in legs]].numpy()
        for key, extrema in (
            ("joint_lower_rad", np.ceil(drive.min(0) * 100) / 100),
            ("joint_upper_rad", np.floor(drive.max(0) * 100) / 100),
        ):
            np.testing.assert_allclose([TRAINING[key][i] for i in legs], extrema, atol=1e-10, rtol=0)


def clearance_checker(state):
    links = json.loads((CONFIG / TRAINING["shu_air_collision"]).read_text(encoding="utf-8"))
    return AirBirthClearance(
        links,
        base="base_link",
        colliders=ROBOT["asset"]["collision_body_names"],
        body_names=list(links),
        joint_names=DIRECT_JOINT_NAMES,
        like=state.q,
    )


def test_mujoco_runtime_births(audit_model):
    model, is_1129 = audit_model
    cfg = spawn_config()
    n = 1024
    kinds = torch.arange(3).repeat_interleave(n)
    offsets = torch.zeros(len(kinds))
    offsets[kinds == AIR] = torch.linspace(0, 0.45, n)
    limits = torch.tensor([[-torch.inf, torch.inf]] * len(DIRECT_JOINT_NAMES))
    for i, name in enumerate(DIRECT_JOINT_NAMES):
        joint = model.joint(name).id
        if model.jnt_limited[joint]:
            limits[i] = torch.from_numpy(model.jnt_range[joint].copy())
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(1127)
        state = sample_direct_spawn(kinds, offsets, cfg, list(range(len(limits))), limits)
    clearance_checker(state).place_ground(state, kinds != AIR, cfg.spawn_clearance_m)
    recovery = state.angle_rad[kinds == RECOVERY]
    assert len(torch.unique(recovery < 0, dim=0)) == 4
    gap = inspect_states(model, is_1129, state.q.numpy(), state.qd.numpy(), state.root_state.numpy().astype(float))
    for kind in (ORDINARY, RECOVERY, AIR):
        samples = gap[kinds.numpy() == kind]
        print(f"kind={kind} min/max gap_m={samples.min():.7f}/{samples.max():.7f}")
    if not is_1129:
        assert np.allclose(gap[kinds != AIR], cfg.spawn_clearance_m, atol=0.00031)
        assert gap[kinds == AIR].min() > 0


@pytest.mark.parametrize("kind", [ORDINARY, RECOVERY, AIR])
def test_mujoco_birth_corners(audit_model, kind):
    model, is_1129 = audit_model
    cfg = spawn_config()
    if kind == RECOVERY:
        legs = [
            (length, sign * np.arccos(height / length))
            for length in cfg.recovery_length_m
            for sign, heights in ((-1, cfg.recovery_forward_leg_height_m), (1, cfg.recovery_rear_leg_height_m))
            for height in heights
        ]
        tilts = [(0.0, 0.0)]
    elif kind == AIR:
        legs = list(itertools.product(cfg.air_length_m, (-np.pi / 4, np.pi / 4)))
        tilts = list(itertools.product((-0.1, 0.1), (-0.2, 0.2)))
    else:
        legs = list(itertools.product(cfg.ordinary_length_m, cfg.ordinary_angle_rad))
        tilts = list(itertools.product((-cfg.ordinary_tilt_rad, cfg.ordinary_tilt_rad), repeat=2))
    rows = list(itertools.product(legs, legs, tilts))
    length, angle = np.array([[left, right] for left, right, _ in rows]).transpose(2, 0, 1)
    roll, pitch = np.array([tilt for _, _, tilt in rows]).T
    cr, cp, sr, sp = np.cos(roll / 2), np.cos(pitch / 2), np.sin(roll / 2), np.sin(pitch / 2)
    root = np.zeros((len(rows), 13))
    root[:, 3:7] = np.column_stack((cr * cp, sr * cp, cr * sp, -sr * sp))
    if kind == AIR:
        # Zero additional drop is the minimum for a given configuration.
        wheels = np.broadcast_to(cfg.hip_pivot_positions_b_m, (len(rows), 2, 3)).copy()
        wheels[:, :, 0] -= length * np.sin(angle)
        wheels[:, :, 1] = cfg.wheel_center_y_b_m
        wheels[:, :, 2] -= length * np.cos(angle)
        up = np.column_stack((-np.sin(pitch), np.cos(pitch) * np.sin(roll), np.cos(pitch) * np.cos(roll)))
        root[:, 2] = cfg.spawn_clearance_m + cfg.wheel_radius_m - np.einsum("nij,nj->ni", wheels, up).min(axis=1)
    q, qd = direct_coordinates(torch.from_numpy(length), torch.from_numpy(angle))
    state = AssetSpawnState(torch.from_numpy(root), q, qd, torch.from_numpy(angle))
    checker = clearance_checker(state)
    if kind != AIR:
        checker.place_ground(state, torch.arange(len(q)), cfg.spawn_clearance_m)
    gap = inspect_states(model, is_1129, q.numpy(), qd.numpy(), root)
    print(f"corners kind={kind} min/max gap_m={gap.min():.7f}/{gap.max():.7f}")
    if is_1129:
        return
    if kind != AIR:
        assert np.allclose(gap, cfg.spawn_clearance_m, atol=0.00031)
        return
    rejected = checker.minimum_z(state.root_state, state.q) <= 0
    assert np.all(rejected.numpy()[gap <= 0])
    print("zero-drop corners rejected", rejected.sum().item(), "of", len(q))
    # Degenerate diagnostic band keeps the extra drop exactly zero on every redraw.
    limits = torch.tensor([[-torch.inf, torch.inf]] * len(DIRECT_JOINT_NAMES), dtype=q.dtype).expand(len(q), -1, -1)
    with torch.random.fork_rng(devices=[]):
        torch.manual_seed(1127)
        retry_air_births(
            state,
            rows=torch.arange(len(q)),
            band=torch.zeros(len(q), dtype=torch.long),
            edges_m=torch.zeros(2, dtype=q.dtype),
            sample=lambda kinds, offsets, lim: sample_direct_spawn(kinds, offsets, cfg, list(range(q.shape[1])), lim),
            limits=limits,
            clearance=checker,
        )
    repaired = inspect_states(model, False, state.q.numpy(), state.qd.numpy(), state.root_state.numpy())
    print("accepted zero-drop minimum_m", repaired.min())
    assert repaired.min() > 0
    np.testing.assert_allclose(repaired[~rejected], gap[~rejected])
