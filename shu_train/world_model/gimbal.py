"""Conservative piecewise boxes for the fixed 1129 gimbal, isolated from the shared PPO MJCF."""

from __future__ import annotations

from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree as ET

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "shu_train/assets/mujoco_j001/1129_fixed_gimbal"
PAD = 0.002  # Same margin as the old box at its lower, rear and side extrema, metres.
# Partitions only. The actual exterior limits come from triangle bounds in base_link coordinates.
# Keep the low yaw drive, side extension, rear arm and forward pitch assembly separate.
BANDS = (
    (-np.inf, 0.038, (), ()),
    (0.038, 0.085, (-0.080, 0.090), (-0.1,)),
    (0.085, 0.162, (-0.090, 0.072), ()),
    (0.162, 0.220, (-0.055,), ()),
    (0.220, 0.285, (-0.100, 0.060), ()),
    (0.285, 0.370, (-0.146, 0.062), ()),
    (0.370, 0.413, (0.065,), ()),
    (0.413, np.inf, (0.065,), ()),
)


def triangles() -> np.ndarray:
    tree = ET.parse(SOURCE / "robot_J001.xml")
    meshes = {m.get("name"): m.get("file") for m in tree.findall("./asset/mesh")}
    dtype = np.dtype([("normal", "<f4", 3), ("vertices", "<f4", (3, 3)), ("attribute", "<u2")])
    parts = []
    for geom in tree.findall(".//body[@name='base_link']/geom[@mesh]"):
        key = geom.get("mesh")
        if not key.startswith("gimbal_"):
            continue
        if geom.get("quat") or geom.get("euler") or tree.find(f"./asset/mesh[@name='{key}']").get("scale"):
            raise ValueError("Recheck rigid gimbal mesh transforms")
        path = SOURCE / "meshes" / meshes[key]
        faces = np.fromfile(path, dtype=dtype, offset=84)
        if not len(faces) or path.stat().st_size != 84 + 50 * len(faces):
            raise ValueError(f"Invalid binary STL {path}")
        parts.append(faces["vertices"] + np.fromstring(geom.get("pos", "0 0 0"), sep=" "))
    if len(parts) != 6:
        raise ValueError("Expected the six fixed 1129 gimbal meshes")
    return np.concatenate(parts)


def fit(faces: np.ndarray) -> np.ndarray:
    # Clip each expanded triangle AABB to every intersected cell, then bound those fragments.
    # Even triangles with no vertex in a cell remain covered. Cells have disjoint interiors.
    lo = faces.min(axis=1) - PAD
    hi = faces.max(axis=1) + PAD
    boxes = []
    for z0, z1, xs, ys in BANDS:
        band = (lo[:, 2] < z1) & (hi[:, 2] > z0)
        low, high = lo[band], hi[band]
        for x0, x1 in zip((-np.inf, *xs), (*xs, np.inf), strict=True):
            for y0, y1 in zip((-np.inf, *ys), (*ys, np.inf), strict=True):
                inside = (low[:, 0] < x1) & (high[:, 0] > x0) & (low[:, 1] < y1) & (high[:, 1] > y0)
                if inside.any():
                    start = np.maximum((x0, y0, z0), low[inside].min(axis=0))
                    end = np.minimum((x1, y1, z1), high[inside].max(axis=0))
                    boxes.append((start, end))
    return np.array(boxes)


@lru_cache(maxsize=1)
def fitted_asset() -> Path:
    boxes = fit(triangles())
    version = sha256(boxes.tobytes())
    for file in ("robot_J001.xml", "demo_J001.xml"):
        version.update((SOURCE / file).read_bytes())
    target = ROOT / "runs/shu_train/1129_fixed_gimbal" / version.hexdigest()[:16]
    target.mkdir(parents=True, exist_ok=True)
    for file in ("robot_J001.xml", "demo_J001.xml"):
        output = target / file
        if output.exists():
            continue
        tree = ET.parse(SOURCE / file)
        tree.find("compiler").set("meshdir", str(SOURCE / "meshes"))
        base = tree.find(".//body[@name='base_link']")
        old = base.find("./geom[@name='gimbal_envelope']")
        base.remove(old)
        for i, (lo, hi) in enumerate(boxes):
            geom = ET.SubElement(base, "geom", old.attrib)
            geom.set("name", f"gimbal_envelope_{i:02d}")
            geom.set("pos", " ".join(f"{v:.12g}" for v in (lo + hi) * 0.5))
            geom.set("size", " ".join(f"{v:.12g}" for v in (hi - lo) * 0.5))
        # Parallel workers can compile their own scenes before any other worker finishes.
        with NamedTemporaryFile(dir=target, delete=False) as temp:
            tree.write(temp, encoding="utf-8")
        Path(temp.name).replace(output)
    return target / "robot_J001.xml"
