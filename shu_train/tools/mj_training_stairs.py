"""MuJoCo collision atlas for the four pyramid columns of a saved P1 stairs run."""

import mujoco as mj
import numpy as np

from shu_train.wheelleg.shu_terrain import mixed_columns, natural_pyramid_layout, stair_geometry


class StairCourse:
    def __init__(self, meta):
        terrain = meta["stages"]["stairs"]["terrain"]
        self.size = tuple(terrain["tile_size_m"])
        rows = terrain["rows"]
        self.rows = tuple(range(rows))
        self.profiles = []
        self.tiles = {}
        self.height_ranges = {}
        rng = np.random.default_rng(meta["training"]["seed"])
        difficulties = {}
        for col, (name, lip, pyramid) in enumerate(mixed_columns(terrain, production=True)):
            profile = "slope" if name == "slope_inverted" else name
            label = name + ("_lip" if lip else "")
            if pyramid:
                self.profiles.append(label)
            for row in self.rows:
                key = (profile, row)
                if key not in difficulties:
                    v = (row + rng.uniform()) / rows
                    if pyramid or profile == "slope":
                        v = 0 if row == 0 else 1 if row == rows - 1 else v
                    difficulties[key] = v
                if not pyramid:
                    continue
                g = stair_geometry(terrain, name, row)
                down = name.endswith("_down")
                depth = terrain["stair_lip"]["width_m"] if lip else 0.0
                lift = terrain["stair_lip"]["height_m"] if lip else 0.0
                layout = natural_pyramid_layout(self.size, g, down=down, lip_width_m=depth)
                if "stair_levels" in terrain:
                    height = g["step_height_m"]
                    self.height_ranges[label, row] = g["height_range_m"]
                else:
                    lo, hi = g["step_height_range_m"]
                    height = lo + difficulties[key] * (hi - lo)
                    bounds_key = "up_height_range_m" if down else "down_height_range_m"
                    self.height_ranges[label, row] = terrain["route"][bounds_key]
                # Horizontal top bands of Isaac's _pyramid_mesh; solid boxes retain vertical faces.
                outer, z = self.size[0] / 2, 0.0
                bands = []
                for r in layout.riser_half_widths_m:
                    if down and lip:
                        bands.append((outer, r + depth, z))
                        bands.append((r + depth, r, z + lift))
                    else:
                        bands.append((outer, r, z))
                    z += (-1 if down else 1) * (height - lift)
                    outer = r
                    if not down and lip:
                        bands.append((r, r - depth, z + lift))
                        outer = r - depth
                bands.append((outer, 0.0, z))
                x = (row + 0.5 - rows / 2) * self.size[0]
                y = (col + 0.5 - len(mixed_columns(terrain)) / 2) * self.size[1]
                self.tiles[label, row] = (x, y, z, bands)

    def spawn(self, name, row):
        return self.tiles[name, row][:3]

    def apply(self, spec):
        ground = spec.geom("ground")
        ground.pos[2] = min(b[2] for *_, bands in self.tiles.values() for b in bands) - 0.1
        bottom = ground.pos[2] - 0.05
        for (name, row), (x, y, _, bands) in self.tiles.items():
            for i, (a, b, z) in enumerate(bands):
                if a - b < 1e-8:
                    continue
                rects = [(-a, a, -a, a)] if not b else [(-a, -b, -a, a), (b, a, -a, a), (-b, b, -a, -b), (-b, b, b, a)]
                for j, (left, right, s, t) in enumerate(rects):
                    shade = 0.42 + 0.08 * (i % 2)
                    spec.worldbody.add_geom(
                        name=f"{name}_{row}_{i}_{j}",
                        type=mj.mjtGeom.mjGEOM_BOX,
                        pos=[x + (left + right) / 2, y + (s + t) / 2, (z + bottom) / 2],
                        size=[(right - left) / 2, (t - s) / 2, (z - bottom) / 2],
                        rgba=[shade, shade + 0.06, shade + 0.09, 1],
                        group=0,
                        contype=2,
                        conaffinity=1,
                        friction=ground.friction.copy(),
                    )
