"""Attach the archived SCUT stairs viewer terrain to a SHU J001 MJCF."""

import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

import mujoco as mj

_ASSETS = Path(__file__).resolve().parents[1] / "assets" / "mujoco_scut"
SCUT_TERRAIN_GROUP = 0
DEFAULT_PROFILE = "up_one"
DEFAULT_ROW = 2


@dataclass(frozen=True)
class ScutTile:
    """Course coordinates in world metres; row uses the old player's one-based UI."""

    profile: str
    row: int
    difficulty: float
    offset_xy_m: tuple[float, float]
    spawn_xyz_m: tuple[float, float, float]


def scut_tiles() -> tuple[ScutTile, ...]:
    tiles = json.loads((_ASSETS / "map.json").read_text(encoding="utf-8"))
    return tuple(
        ScutTile(t["profile"], t["row"] + 1, t["difficulty"], tuple(t["offset"]), tuple(t["spawn"])) for t in tiles
    )


def select_spawn(profile: str = DEFAULT_PROFILE, row: int = DEFAULT_ROW) -> tuple[float, float, float]:
    """Return (world x, world y, terrain z) in metres. Add z to the robot's nominal root height."""
    tiles = scut_tiles()
    for tile in tiles:
        if (tile.profile, tile.row) == (profile, row):
            return tile.spawn_xyz_m
    profiles = ", ".join(sorted({tile.profile for tile in tiles}))
    raise ValueError(f"Unknown SCUT tile profile={profile!r} row={row}; profiles: {profiles}; rows: 1..8")


def apply_scut_map(spec: mj.MjSpec) -> None:
    """Replace J001's infinite flat plane before compilation; leave J001 dynamics intact."""
    terrain = mj.MjSpec.from_file(str(_ASSETS / "terrain.xml"))
    if (ground := spec.geom("ground")) is not None:
        spec.delete(ground)
    # An identity frame attaches the static geometry without adding a body or importing any robot settings.
    spec.attach(terrain, prefix="", frame=spec.worldbody.add_frame(name="scut_terrain"))


def write_scut_scene(xml_path: str | Path, output: str | Path) -> Path:
    """Write a loadable J001 MJCF with the archived map inline and mesh paths bound to the input."""
    source, dest = Path(xml_path).resolve(), Path(output).resolve()
    if source == dest:
        raise ValueError("Write the SCUT scene to a different file than the source robot MJCF")
    tree = ET.parse(source)
    root = tree.getroot()
    compiler, world, assets = (root.find(tag) for tag in ("compiler", "worldbody", "asset"))
    compiler.set("meshdir", (source.parent / compiler.attrib["meshdir"]).resolve().as_posix())
    if (ground := world.find("geom[@name='ground']")) is not None:
        world.remove(ground)
    # Keep the exact archived heightfield samples instead of round-tripping them through the MJCF serializer.
    terrain = ET.parse(_ASSETS / "terrain.xml").getroot()
    assets.extend(terrain.find("asset"))
    world.extend(terrain.find("worldbody"))
    ET.indent(tree)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tree.write(dest, encoding="utf-8", xml_declaration=True)
    return dest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xml", required=True, type=Path, help="input J001 robot or demo MJCF")
    parser.add_argument("--output", required=True, type=Path, help="generated scene MJCF")
    parser.add_argument("--profile", default=DEFAULT_PROFILE, help="terrain profile for reporting its spawn")
    parser.add_argument("--row", type=int, default=DEFAULT_ROW, help="terrain difficulty row (1..8)")
    args = parser.parse_args()
    try:
        spawn = select_spawn(args.profile, args.row)
    except ValueError as exc:
        parser.error(str(exc))
    output = write_scut_scene(args.xml, args.output)
    print(f"scene={output}; {args.profile} row={args.row}: spawn_xyz_m={spawn} (z is a ground offset)")


if __name__ == "__main__":
    main()
