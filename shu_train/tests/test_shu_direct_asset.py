import hashlib
import json
from pathlib import Path

import pytest
import torch
import yaml

from shu_train.wheelleg.direct_asset import (
    COLLISION_1129,
    COLLISION_NAME,
    DATA,
    DIRECT_ASSETS,
    MODEL_1129,
    bind_direct_files,
    snapshot_direct_asset,
)
from shu_train.wheelleg.direct_spawn import DIRECT_JOINT_NAMES, direct_coordinates
from shu_train.wheelleg.shu_air_clearance import AirBirthClearance
from shu_train.wheelleg.training import load_training

MODEL_1127 = "shu_1127_direct_j001"
ROBOT_1129 = DATA / "robot_1129_fixed_gimbal.yaml"
P1 = DATA / "policies/p1/policy_meta.yaml"


@pytest.mark.parametrize(("model_id", "robot"), [(MODEL_1127, DATA / "robot.yaml"), (MODEL_1129, ROBOT_1129)])
def test_explicit_usd_never_falls_back(tmp_path, monkeypatch, model_id, robot):
    variant = DIRECT_ASSETS[model_id]
    path = tmp_path / "different.usd"
    path.write_bytes(b"not J001")
    monkeypatch.setenv(variant.usd_env, str(path))
    cfg = load_training("p1-flat", robot, P1)
    assert cfg.asset["model_id"] == model_id
    assert cfg.asset["usd_path"] == str(path)
    assert cfg.missing() == []
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        cfg.require_ready()


def test_1129_profile_is_p1_flat_only():
    with pytest.raises(ValueError, match="only supported for p1-flat"):
        load_training("p1-landing", ROBOT_1129, P1)


def test_1129_cannot_bind_1127_collision_tree():
    raw = yaml.safe_load(ROBOT_1129.read_text(encoding="utf-8"))
    raw["training"]["shu_air_collision"] = COLLISION_NAME
    with pytest.raises(ValueError, match=COLLISION_1129):
        bind_direct_files(raw, ROBOT_1129)


@pytest.mark.parametrize(
    ("model_id", "robot", "collision", "usd_sha256"),
    [
        (
            MODEL_1127,
            DATA / "robot.yaml",
            COLLISION_NAME,
            "ecda04451a0dd6a8024a49f600c668db2e4e6744aaeac90fb51eba4d08565137",
        ),
        (MODEL_1129, ROBOT_1129, COLLISION_1129, "8b999985fec1d71ad476b9140226fade8ddf705feccece94c693d8674d211faa"),
    ],
)
def test_run_asset_manifest_records_selected_geometry(tmp_path, model_id, robot, collision, usd_sha256):
    cfg = load_training("p1-flat", robot, P1)
    manifest = snapshot_direct_asset(cfg.asset["model_id"], tmp_path)
    assert manifest["asset_model_id"] == model_id
    assert manifest["usd_name"] == DIRECT_ASSETS[model_id].usd_name
    assert manifest["usd_sha256"] == usd_sha256
    expected_files = {"direct_spawn_1127.yaml", collision}
    assert set(manifest["geometry_sha256"]) == {p.name for p in tmp_path.iterdir()} == expected_files
    for name in expected_files:
        payload = (tmp_path / name).read_bytes()
        assert payload == (DATA / name).read_bytes()
        assert manifest["geometry_sha256"][name] == hashlib.sha256(payload).hexdigest()


def test_fixed_gimbal_collision_controls_inverted_spawn_clearance():
    q, _ = direct_coordinates(torch.full((1, 2), 0.25, dtype=torch.float64), torch.zeros(1, 2, dtype=torch.float64))
    root = q.new_zeros(1, 13)
    root[:, 4] = 1.0  # 180-degree roll puts the gimbal underneath the robot.
    configs = [load_training("p1-flat", robot, P1) for robot in (DATA / "robot.yaml", ROBOT_1129)]
    trees = [cfg.shared["shu_air_collision"] for cfg in configs]
    assert len(trees[1]) == 39
    assert [name for name in trees[1] if trees[0][name] != trees[1][name]] == ["base_link"]
    minima = [
        AirBirthClearance(
            tree,
            base="base_link",
            colliders=cfg.asset["collision_body_names"],
            body_names=list(tree),
            joint_names=DIRECT_JOINT_NAMES,
            like=q,
        )
        .minimum_z(root, q)
        .item()
        for cfg, tree in zip(configs, trees, strict=True)
    ]
    assert minima == pytest.approx([-0.2009238854, -0.5371677817], abs=1e-9)


def test_1129_collision_tree_matches_simplified_urdf():
    urdf = Path(__file__).resolve().parents[3] / "experiments/shu_1129_fixed_direct/model/simple.urdf"
    if not urdf.is_file():
        pytest.skip("1129 simplified CAD source is not distributed with the training package")
    pytest.importorskip("scipy")
    from shu_train.tools.direct_collision_tree import generate

    tree = json.loads((DATA / COLLISION_1129).read_text(encoding="utf-8"))
    regenerated = generate(urdf)
    assert list(tree) == list(regenerated)
    for body, row in regenerated.items():
        assert row.keys() == tree[body].keys()
        assert sorted(row.pop("vertices_m")) == sorted(tree[body].pop("vertices_m"))
        assert row == tree[body]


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
