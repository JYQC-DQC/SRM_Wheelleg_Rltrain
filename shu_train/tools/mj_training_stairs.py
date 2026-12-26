"""MuJoCo replay of the saved P1 atlas or just the stair tiles used in fixed tests."""

import mujoco as mj
import numpy as np

from shu_train.wheelleg.mixed_geometry import FLAT_REPLAY_Z, grid_bars, row_fraction, slope_vertices
from shu_train.wheelleg.shu_terrain import mixed_columns, natural_pyramid_layout, stair_geometry


def _rough_field(size, cfg, rng):
    """Match Isaac Lab 2.3.2 random_uniform_terrain and height_field_to_mesh in XY order."""
    from scipy.interpolate import RectBivariateSpline

    dx, dz = cfg["horizontal_scale"], cfg["vertical_scale"]
    border = int(cfg["border_width"] / dx) + 1
    shape = tuple(int(side / dx) + 1 for side in size)
    inner = tuple(n - 2 * border for n in shape)
    lengths = tuple(n * dx for n in inner)
    coarse = tuple(int(side / cfg["downsampled_scale"]) for side in lengths)
    lo, hi = (int(v / dz) for v in cfg["noise_range"])
    step = int(cfg["noise_step"] / dz)
    samples = rng.choice(np.arange(lo, hi + step, step), size=coarse)
    x, y = (np.linspace(0, side * dx, n) for side, n in zip(lengths, coarse, strict=True))
    spline = RectBivariateSpline(x, y, samples)
    fine = spline(np.linspace(0, x[-1], inner[0]), np.linspace(0, y[-1], inner[1]))
    heights = np.pad(np.rint(fine).astype(np.int16), border) * dz
    # Isaac shifts vertices for cliffs, which a regular MuJoCo height field cannot represent.
    limit = cfg["slope_threshold"]
    if limit is not None:
        diffs = np.diff(heights, axis=0), np.diff(heights, axis=1), heights[1:, 1:] - heights[:-1, :-1]
        if any(np.abs(a).max() > limit * dx + 1e-9 for a in diffs):
            raise ValueError("rough tile requires displaced cliff vertices; check slope_threshold")
    center = tuple(slice(int((s / 2 - 1) / dx), int((s / 2 + 1) / dx)) for s in size)
    return heights, float(heights[center].max())


def _box(spec, name, center, size, color, collision):
    return spec.worldbody.add_geom(
        name=name, type=mj.mjtGeom.mjGEOM_BOX, pos=center, size=np.asarray(size) / 2, rgba=color, **collision
    )


def _slope(spec, name, center, vertices, thickness, collision):
    # Each trapezoid is a separate convex solid. A single hull would bridge the inverted slope.
    x, y, z = center
    points = np.array(vertices) - [vertices[2][0] / 2, vertices[2][1] / 2, 0]
    width = points[5, 0] - points[4, 0]
    color = [0.38, 0.58, 0.54, 1] if z >= 0 else [0.40, 0.49, 0.67, 1]
    _box(spec, name, (x, y, z - thickness / 2), (width, width, thickness), color, collision)
    for i in range(4):
        j = (i + 1) % 4
        top = points[[i, j, j + 4, i + 4]]
        solid = np.vstack((top, top - [0, 0, thickness]))
        mesh = f"{name}_face_{i}"
        spec.add_mesh(name=mesh, uservert=solid.ravel())
        spec.worldbody.add_geom(
            name=mesh, type=mj.mjtGeom.mjGEOM_MESH, meshname=mesh, pos=(x, y, 0), rgba=color, **collision
        )


class StairCourse:
    def __init__(self, meta, *, mixed: bool = False):
        terrain = meta["stages"]["stairs"]["terrain"]
        self.mixed = mixed
        self.terrain = terrain
        self.size = tuple(terrain["tile_size_m"])
        rows = terrain["rows"]
        self.rows = tuple(range(rows))
        self.profiles = []
        self.tiles = {}
        self.free = {}
        self.height_ranges = {}
        rng = np.random.default_rng(meta["training"]["seed"])
        # Isaac uses the global NumPy stream for rough heights and grid widths, separately
        # from the terrain generator's default_rng. Keep replay local to this instance.
        geometry_rng = np.random.RandomState(meta["training"]["seed"])
        difficulties = {}
        columns = mixed_columns(terrain, production=True)
        self.half_extent = (rows * self.size[0] / 2, len(columns) * self.size[1] / 2)
        for col, (name, lip, pyramid) in enumerate(columns):
            profile = "slope" if name == "slope_inverted" else name
            label = name + ("_lip" if lip else "")
            if pyramid or mixed:
                self.profiles.append(label)
            for row in self.rows:
                x = (row + 0.5) * self.size[0] - self.half_extent[0]
                y = (col + 0.5) * self.size[1] - self.half_extent[1]
                key = (profile, row)
                if key not in difficulties:
                    difficulties[key] = row_fraction(profile, row, rows, rng)
                if not pyramid:
                    if mixed:
                        g = terrain["profiles"][profile]["geometry"]
                        if profile == "flat":
                            shape, z = None, 0.0
                        elif profile == "rough":
                            shape, z = _rough_field(self.size, g, geometry_rng)
                        elif profile == "grid":
                            shape, z = grid_bars(difficulties[key], self.size, g, geometry_rng)
                        else:
                            shape, z = slope_vertices(
                                difficulties[key],
                                self.size,
                                g["slope_angle_range_rad"],
                                g["platform_width_m"],
                                name == "slope_inverted",
                            )
                        self.free[label, row] = shape
                        self.tiles[label, row] = (x, y, z, [])
                        self.height_ranges[label, row] = meta["training"]["commands"]["height_range_m"]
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
                self.tiles[label, row] = (x, y, z, bands)
        if mixed:
            self.profiles.append("flat_replay")
            self.height_ranges["flat_replay", 0] = meta["training"]["commands"]["height_range_m"]

    def valid_rows(self, name: str) -> tuple[int, ...]:
        if name == "flat_replay":
            return (0,)
        profile = "slope" if name == "slope_inverted" else name.removesuffix("_lip")
        lo, hi = self.terrain["profiles"][profile]["row_range"]
        return tuple(range(lo, hi + 1))

    def spawn(self, name, row):
        if self.mixed and (name, row) == ("flat_replay", 0):
            return (0.0, 0.0, FLAT_REPLAY_Z)
        return self.tiles[name, row][:3]

    def _apply_free(self, spec, ground):
        sx, sy = self.size
        # A fixed directional source keeps a shoulder-height tracking camera from hiding the relief.
        spec.visual.headlight.ambient[:] = 0.42
        spec.visual.headlight.specular[:] = 0.12
        spec.worldbody.add_light(
            name="atlas_sun",
            type=mj.mjtLightType.mjLIGHT_DIRECTIONAL,
            dir=[0.42, -0.5, -1],
            diffuse=[0.63, 0.62, 0.60],
            specular=[0.1, 0.1, 0.1],
            castshadow=False,
        )
        # The texture gives the two flat surfaces visual odometry without extra collision edges.
        spec.add_texture(
            name="flat_checks",
            type=mj.mjtTexture.mjTEXTURE_2D,
            builtin=mj.mjtBuiltin.mjBUILTIN_CHECKER,
            rgb1=[0.97, 0.98, 1.0],
            rgb2=[0.86, 0.90, 0.94],
            width=128,
            height=128,
        )
        material = spec.add_material(name="flat_surface", texuniform=True, texrepeat=[0.5, 0.5], specular=0.0)
        material.textures[mj.mjtTextureRole.mjTEXROLE_RGB] = "flat_checks"
        ground.material = "flat_surface"
        ground.rgba = [0.38, 0.46, 0.55, 1]
        collision = dict(group=0, contype=2, conaffinity=1, friction=ground.friction.copy())
        thickness = self.terrain["profiles"]["flat"]["geometry"]["ground_thickness_m"]
        flat = [0.57, 0.63, 0.69, 1]
        for (label, row), shape in self.free.items():
            name = f"course_{label}_{row}"
            x, y, z = self.spawn(label, row)
            if label == "rough":
                # MuJoCo indexes rows along +Y, columns along +X. Preserve negative spline overshoot.
                low = float(shape.min())
                span = float(np.ptp(shape)) or 1.0
                spec.add_hfield(
                    name=name,
                    nrow=shape.shape[1],
                    ncol=shape.shape[0],
                    size=[sx / 2, sy / 2, span, thickness],
                    userdata=((shape.T - low) / span).ravel(),
                )
                spec.worldbody.add_geom(
                    name=name,
                    type=mj.mjtGeom.mjGEOM_HFIELD,
                    hfieldname=name,
                    pos=(x, y, low),
                    rgba=[0.62, 0.57, 0.48, 1],
                    **collision,
                )
            elif label in ("slope", "slope_inverted"):
                _slope(spec, name, (x, y, z), shape, thickness, collision)
            else:
                depth = self.terrain["profiles"][label]["geometry"]["ground_thickness_m"]
                tile = _box(spec, name, (x, y, -depth / 2), (sx, sy, depth), flat, collision)
                tile.material = "flat_surface"
                if label == "grid":
                    for i, (a, b, c, d) in enumerate(shape):
                        pos = (x + (a + b - sx) / 2, y + (c + d - sy) / 2, z / 2)
                        _box(spec, f"{name}_{i}", pos, (b - a, d - c, z), [0.78, 0.52, 0.22, 1], collision)
        hx, hy = self.half_extent
        w = self.terrain["border_width_m"]
        if w > 0:
            for side in (-1, 1):
                for axis, (x, y, dx, dy) in enumerate(
                    (
                        (side * (hx + w / 2), 0, w, 2 * (hy + w)),
                        (0, side * (hy + w / 2), 2 * hx, w),
                    )
                ):
                    _box(spec, f"border_{axis}_{side}", (x, y, -thickness / 2), (dx, dy, thickness), flat, collision)

    def apply(self, spec):
        ground = spec.geom("ground")
        floor = min(b[2] for *_, bands in self.tiles.values() for b in bands) - 0.1
        ground.pos[2] = FLAT_REPLAY_Z if self.mixed else floor
        if self.mixed:
            ground.size[:2] = 0
            self._apply_free(spec, ground)
        bottom = floor - 0.05
        for (name, row), (x, y, _, bands) in self.tiles.items():
            for i, (a, b, z) in enumerate(bands):
                if a - b < 1e-8:
                    continue
                rects = [(-a, a, -a, a)] if not b else [(-a, -b, -a, a), (b, a, -a, a), (-b, b, -a, -b), (-b, b, b, a)]
                shade = 0.42 + 0.08 * (i % 2)
                color = [shade, shade + 0.06, shade + 0.09, 1]
                if self.mixed and name.endswith("_lip") and i % 2:
                    color = [0.9, 0.62, 0.24, 1]
                for j, (left, right, s, t) in enumerate(rects):
                    spec.worldbody.add_geom(
                        name=f"{name}_{row}_{i}_{j}",
                        type=mj.mjtGeom.mjGEOM_BOX,
                        pos=[x + (left + right) / 2, y + (s + t) / 2, (z + bottom) / 2],
                        size=[(right - left) / 2, (t - s) / 2, (z - bottom) / 2],
                        rgba=color,
                        group=0,
                        contype=2,
                        conaffinity=1,
                        friction=ground.friction.copy(),
                    )
