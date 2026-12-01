"""Bind and identify the verified private J001 assets and their reset geometry."""

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

USD_NAME = "SHU_1127_Direct_J001.usd"
USD_SHA256 = "ecda04451a0dd6a8024a49f600c668db2e4e6744aaeac90fb51eba4d08565137"
COLLISION_NAME = "direct_collision_1127.json"
DATA = Path(__file__).resolve().parents[1] / "config"
COLLISION_1129 = "direct_collision_1129.json"
MODEL_1129 = "shu_1129_fixed_gimbal_direct_j001"


@dataclass(frozen=True)
class DirectAsset:
    usd_name: str
    usd_sha256: str
    collision_name: str
    desktop_dir: str
    usd_env: str


DIRECT_ASSETS = {
    "shu_1127_direct_j001": DirectAsset(
        USD_NAME, USD_SHA256, COLLISION_NAME, "SHU_1127_直接驱动对照", "SHU_DIRECT_USD"
    ),
    MODEL_1129: DirectAsset(
        "SHU_1129_FixedGimbal_Direct_J001.usd",
        "8b999985fec1d71ad476b9140226fade8ddf705feccece94c693d8674d211faa",
        COLLISION_1129,
        "SHU_1129_固定云台_直接驱动",
        "SHU_1129_DIRECT_USD",
    ),
}


def bind_direct_files(raw: dict, robot_path: Path) -> None:
    asset = raw["asset"]
    variant = DIRECT_ASSETS.get(asset.get("model_id"))
    if variant is None:
        return
    if asset.get("usd_path") == variant.usd_name:
        explicit = os.environ.get(variant.usd_env)
        local = robot_path.parent / variant.usd_name
        desktop = Path.home() / "Desktop" / variant.desktop_dir / variant.usd_name
        path = (
            Path(explicit).expanduser() if explicit else (local if local.exists() or not desktop.exists() else desktop)
        )
        asset["usd_path"] = str(path.resolve())
    collision = raw["training"].get("shu_air_collision")
    if collision is not None:
        if collision != variant.collision_name:
            raise ValueError(f"robot.training.shu_air_collision: {asset['model_id']} requires {variant.collision_name}")
        raw["training"]["shu_air_collision"] = json.loads((DATA / collision).read_text(encoding="utf-8"))


def verify_direct_usd(path: Path, expected_sha256: str = USD_SHA256) -> None:
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != expected_sha256:
        raise ValueError(f"J001 USD SHA-256 mismatch: {path} ({digest})")


def snapshot_direct_asset(model_id: str, params: Path) -> dict:
    """Record geometry and the USD identity after training readiness has verified it."""
    variant = DIRECT_ASSETS[model_id]
    geometry_sha256 = {}
    # Both variants use the same closed-chain kinematics, but not the same body hull.
    for name in ("direct_spawn_1127.yaml", variant.collision_name):
        shutil.copy2(DATA / name, params / name)
        geometry_sha256[name] = hashlib.sha256((params / name).read_bytes()).hexdigest()
    return {
        "asset_model_id": model_id,
        "usd_name": variant.usd_name,
        "usd_sha256": variant.usd_sha256,
        "geometry_sha256": geometry_sha256,
    }
