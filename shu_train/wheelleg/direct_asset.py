"""Resolve the private J001 USD without recording a workstation path in a training config."""

import hashlib
import json
import os
from pathlib import Path

USD_NAME = "SHU_1127_Direct_J001.usd"
USD_SHA256 = "ecda04451a0dd6a8024a49f600c668db2e4e6744aaeac90fb51eba4d08565137"
COLLISION_NAME = "direct_collision_1127.json"
DATA = Path(__file__).resolve().parents[1] / "config"


def bind_direct_files(raw, robot_path):
    asset = raw["asset"]
    if asset.get("usd_path") == USD_NAME:
        explicit = os.environ.get("SHU_DIRECT_USD")
        local = robot_path.parent / USD_NAME
        desktop = Path.home() / "Desktop/SHU_1127_直接驱动对照" / USD_NAME
        path = (
            Path(explicit).expanduser() if explicit else (local if local.exists() or not desktop.exists() else desktop)
        )
        asset["usd_path"] = str(path.resolve())
    if raw["training"].get("shu_air_collision") == COLLISION_NAME:
        raw["training"]["shu_air_collision"] = json.loads((DATA / COLLISION_NAME).read_text(encoding="utf-8"))


def verify_direct_usd(path):
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != USD_SHA256:
        raise ValueError(f"J001 USD SHA-256 mismatch: {path} ({digest})")
