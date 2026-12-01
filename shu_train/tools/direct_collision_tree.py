"""Build the direct-drive J001 spawn collision tree from its simplified URDF and meshes."""

import argparse
import itertools
import json
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
from scipy.spatial import ConvexHull
from scipy.spatial.transform import Rotation


def vector(value):
    return np.fromstring(value, sep=" ")


def origin(element):
    node = element.find("origin")
    xyz = vector(node.get("xyz", "0 0 0")) if node is not None else np.zeros(3)
    rpy = vector(node.get("rpy", "0 0 0")) if node is not None else np.zeros(3)
    return xyz, Rotation.from_euler("xyz", rpy)


def collision_points(link, directory):
    pieces = []
    for collision in link.findall("collision"):
        geom = collision.find("geometry")[0]
        if geom.tag == "box":
            points = np.array(list(itertools.product((-0.5, 0.5), repeat=3))) * vector(geom.attrib["size"])
        elif geom.tag == "cylinder":
            # Circumscribed 32-gon: never underestimate a tilted wheel's radial reach.
            a = np.arange(32) * (2 * np.pi / 32)
            r = float(geom.attrib["radius"]) / np.cos(np.pi / 32)
            h = float(geom.attrib["length"]) / 2
            points = np.vstack([np.column_stack((r * np.cos(a), r * np.sin(a), np.full(32, z))) for z in (-h, h)])
        elif geom.tag == "mesh":
            raw = (directory / geom.attrib["filename"]).read_bytes()
            n = struct.unpack_from("<I", raw, 80)[0]
            triangles = np.ndarray((n, 3, 3), "<f4", raw, 96, (50, 12, 4))
            points = triangles.reshape(-1, 3) * vector(geom.get("scale", "1 1 1"))
        else:
            raise ValueError(geom.tag)
        xyz, rotation = origin(collision)
        pieces.append(rotation.apply(points) + xyz)
    if not pieces:
        return []
    points = np.unique(np.vstack(pieces), axis=0)
    return points[ConvexHull(points).vertices].round(10).tolist()


def generate(urdf):
    root = ET.parse(urdf)
    tree = {}
    for link in root.findall("link"):
        name = link.attrib["name"]
        if link.find("inertial") is None:
            continue
        row = {"vertices_m": collision_points(link, urdf.parent)}
        if name != "base_link":
            joint = next(j for j in root.findall("joint") if j.find("child").attrib["link"] == name)
            xyz, rotation = origin(joint)
            axis = rotation.apply(vector(joint.find("axis").attrib["xyz"]))
            motion = "prismatic" if joint.attrib["type"] == "prismatic" else "revolute"
            row.update(
                parent=joint.find("parent").attrib["link"],
                motion=motion,
                joint=joint.attrib["name"],
                axis_parent=(axis / np.linalg.norm(axis)).tolist(),
                zero_xyz_m=xyz.tolist(),
                zero_quat_wxyz=np.roll(rotation.as_quat(), 1).tolist(),
            )
            if motion == "revolute":
                row["pivot_parent_m"] = xyz.tolist()
            if row["parent"] not in tree:
                raise ValueError("source links not in parent-first order")
        tree[name] = row
    if len(tree) != 39 or sum(bool(x["vertices_m"]) for x in tree.values()) != 35:
        raise ValueError("not the J001 articulation")
    return tree


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urdf", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(generate(args.urdf), separators=(",", ":")) + "\n", encoding="utf-8")
