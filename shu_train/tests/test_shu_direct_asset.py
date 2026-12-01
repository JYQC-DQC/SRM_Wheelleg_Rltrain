import json

import pytest
import torch
import yaml

from shu_train.wheelleg.direct_asset import COLLISION_NAME, DATA, USD_NAME, bind_direct_files, verify_direct_usd
from shu_train.wheelleg.direct_spawn import DIRECT_JOINT_NAMES, direct_coordinates
from shu_train.wheelleg.shu_air_clearance import AirBirthClearance


def test_explicit_usd_never_falls_back(tmp_path, monkeypatch):
    path = tmp_path / "different.usd"
    path.write_bytes(b"not J001")
    monkeypatch.setenv("SHU_DIRECT_USD", str(path))
    cfg = {"asset": {"usd_path": USD_NAME}, "training": {}}
    bind_direct_files(cfg, DATA / "robot.yaml")
    assert cfg["asset"]["usd_path"] == str(path)
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_direct_usd(path)


def test_direct_collision_and_actuator_sets():
    raw = yaml.safe_load((DATA / "robot.yaml").read_text(encoding="utf8"))
    asset = raw["asset"]
    joints = [j for key in ("active_joint_names", "spring_joint_names", "passive_joint_names") for j in asset[key]]
    assert len(joints) == 38 and set(joints) == set(DIRECT_JOINT_NAMES) == set(asset["initial_joint_positions_rad"])
    assert len(asset["collision_body_names"]) == 35
    assert set(asset["undesired_contact_body_names"]) == set(asset["collision_body_names"]) - set(
        asset["wheel_body_names"]
    )
    assert set(asset["termination_contact_body_names"]) == set(asset["undesired_contact_body_names"])
    tree = json.loads((DATA / COLLISION_NAME).read_text(encoding="utf8"))
    length = torch.tensor([[0.1702, 0.1702], [0.3548, 0.3548]], dtype=torch.float64)
    q, _ = direct_coordinates(length, torch.zeros_like(length))
    runtime = AirBirthClearance(
        tree,
        base="base_link",
        colliders=asset["collision_body_names"],
        body_names=list(tree),
        joint_names=DIRECT_JOINT_NAMES,
        like=q,
    )
    root = q.new_zeros(2, 13)
    root[:, 3] = 1
    # Upright J001: wheel bottom z = hip_z - length - radius. Circumscribed wheel <=0.30 mm larger.
    err = runtime.minimum_z(root, q) - (0.1 - length[:, 0] - 0.06)
    assert ((err <= 1e-7) & (err >= -0.00030)).all()
