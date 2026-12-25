"""Torch-free geometry shared by P1 config checks, simulation and playback."""

from math import floor, isfinite
from typing import NamedTuple


class PyramidLayout(NamedTuple):
    riser_half_widths_m: tuple[float, ...]  # Square main risers, outermost to innermost.
    platform_half_width_m: float
    obstacle_half_width_m: float  # Includes the first lip if it projects onto the outer apron.


def stair_geometry(settings: dict, name: str, row: int) -> dict:
    """Resolve an atlas row. Driving outward from a sunken center is ascent."""
    geometry = settings["profiles"][name]["geometry"]
    if "stair_levels" not in settings:
        return geometry  # Height-only checkpoints use the original packed layout.
    levels = settings["stair_levels"]["up" if name == "pyramid_down" else "down"]
    # The rectangular atlas needs a physical tile even above the last descent level.
    return {**geometry, **levels[min(row, len(levels) - 1)]}


def natural_pyramid_layout(size, geometry, *, down, lip_width_m):
    """Pack whole riser intervals outward from the exact square, clear central platform.

    first_edge_x_m is the minimum flat apron from a tile edge to the first
    obstruction (not the distance from spawn). The short tile axis limits the
    count; all unused width remains outside. Tread is main-riser pitch, so a
    lip takes some of the flat run between risers, but none of the center.
    """
    border, tread, platform = (geometry.get(k) for k in ("first_edge_x_m", "step_width_m", "platform_width_m"))
    if any(type(v) not in (int, float) or not isfinite(v) or v <= 0 for v in (border, tread, platform)):
        raise ValueError("pyramid first_edge_x_m, step_width_m and platform_width_m must be positive and finite")
    if not 0 <= lip_width_m < tread:
        raise ValueError("pyramid stair_lip.width_m must fit within the tread")
    half = platform / 2
    # Up: shift the last main riser outward to leave room for its lip. Down:
    # the lip is on the high side of each riser, including on the outer apron.
    available = min(size) / 2 - border - lip_width_m - half
    # Include an exact fit despite floating-point subtraction at nominal decimal dimensions.
    capacity = floor((available + 1e-9) / tread) + 1
    count = geometry.get("step_count", capacity)
    if type(count) is not int or not 1 <= count <= capacity:
        raise ValueError(
            f"pyramid cannot fit a riser layout with step_count={count}, "
            f"capacity={capacity} after reserving first_edge_x_m={border}, lip and platform"
        )
    inner_riser = half if down else half + lip_width_m
    risers = tuple(inner_riser + i * tread for i in reversed(range(count)))
    return PyramidLayout(risers, half, risers[0] + (lip_width_m if down else 0.0))


def stair_lip_dimensions(settings: dict) -> tuple[float, float]:
    lip = settings.get("stair_lip")
    if lip is None:
        raise ValueError("terrain.stair_lip requires measured height_m and width_m")
    height, width = lip.get("height_m"), lip.get("width_m")
    if any(value is None or not isfinite(value) or value <= 0 for value in (height, width)):
        raise ValueError("terrain.stair_lip.height_m and width_m must be positive and finite")
    return height, width


def stair_obstacle_widths(settings: dict, name: str, lip: bool) -> list[float]:
    """Validate every physical row and return each obstruction's outer half-width in metres."""
    size = settings["tile_size_m"]
    clearance = settings["route"]["clearance_m"]
    lip_height, lip_width = stair_lip_dimensions(settings)
    widths = []
    for row in range(settings["rows"]):
        g = stair_geometry(settings, name, row)
        if "stair_levels" in settings:
            height, probability = g.get("step_height_m"), g.get("lip_probability")
            if type(height) not in (int, float) or not isfinite(height) or height <= lip_height:
                raise ValueError(f"{name} row {row}: step_height_m must exceed the raised edge height")
            if type(probability) not in (int, float) or not 0 <= probability <= 1:
                raise ValueError(f"{name} row {row}: lip_probability must be in [0, 1]")
            if "step_count" not in g:
                raise ValueError(f"{name} row {row}: missing step_count")
        layout = natural_pyramid_layout(size, g, down=name == "pyramid_down", lip_width_m=lip_width if lip else 0.0)
        if layout.platform_half_width_m <= clearance or layout.obstacle_half_width_m + 2 * clearance >= min(size) / 2:
            raise ValueError(f"{name} row {row}: pyramid needs clear central and outer platforms")
        widths.append(layout.obstacle_half_width_m)
    return widths
