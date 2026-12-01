"""Closed-chain reset coordinates for the direct-drive SHU 1127 articulation."""

from functools import lru_cache
from pathlib import Path

import torch
import yaml

SIDES = ("left", "right")
LINKS = ("hip", "crank", "knee", "rear_link", "front_link", "parallel_link", "spring_rod", "spring_barrel")
DIRECT_JOINT_NAMES = tuple(f"guide_roller_{i:02}_joint" for i in range(1, 21)) + tuple(
    f"{side}_{link}_joint"
    for level in (
        ("crank", "hip"),
        ("knee", "rear_link", "spring_rod"),
        ("drive_wheel", "front_link", "parallel_link", "spring_barrel"),
    )
    for side in SIDES
    for link in level
)
_LINK_IDS = [DIRECT_JOINT_NAMES.index(f"{side}_{link}_joint") for side in SIDES for link in LINKS]
_WHEEL_IDS = [DIRECT_JOINT_NAMES.index(f"{side}_drive_wheel_joint") for side in SIDES]
LOOKUP_PATH = Path(__file__).resolve().parents[1] / "config" / "direct_spawn_1127.yaml"


@lru_cache(maxsize=1)
def _lookup():
    data = yaml.safe_load(LOOKUP_PATH.read_text(encoding="utf-8-sig"))
    if tuple(data["links"]) != LINKS or tuple(data["sides"]) != SIDES:
        raise ValueError("direct spawn lookup joint order mismatch")
    return data


def direct_length_range() -> tuple[float, float]:
    """Calibrated closed interval in metres (sagittal hip-to-wheel distance)."""
    return tuple(_lookup()["length_range_m"])


@lru_cache(maxsize=16)
def _table(device, dtype):
    data = _lookup()
    return tuple(torch.tensor(data[key], device=device, dtype=dtype) for key in ("q", "dq_dlength"))


def direct_coordinates(
    length: torch.Tensor,
    angle: torch.Tensor,
    length_rate: torch.Tensor | None = None,
    angle_rate: torch.Tensor | None = None,
    *,
    active_qd: torch.Tensor | None = None,
    wheel_q: torch.Tensor | None = None,
    wheel_qd: torch.Tensor | None = None,
) -> tuple[torch.Tensor, torch.Tensor]:
    """Return absolute q, qd in DIRECT_JOINT_NAMES order, shape (..., 38).

    All inputs share device/dtype (float32/64) and shape (..., 2) for left/right,
    except active_qd (..., 2, 2) with hip/crank within side. Length is sagittal
    metres, angle radians from body -Z toward -X. Rates are per second. Supply
    either polar rates or active joint rates. Omitted rates, wheel coordinates
    and all 20 guide roller coordinates default to zero. Spring slides use metres.
    """
    if length.ndim < 1 or length.shape[-1] != 2 or length.dtype not in (torch.float32, torch.float64):
        raise ValueError("length must be a float32/64 tensor ending in (left,right)")
    for name, value in (
        ("angle", angle),
        ("length_rate", length_rate),
        ("angle_rate", angle_rate),
        ("active_qd", active_qd),
        ("wheel_q", wheel_q),
        ("wheel_qd", wheel_qd),
    ):
        if value is None:
            continue
        shape = (*length.shape, 2) if name == "active_qd" else length.shape
        if value.shape != shape or value.device != length.device or value.dtype != length.dtype:
            raise ValueError(f"{name} must match length device/dtype and have shape {shape}")
    if active_qd is not None and (length_rate is not None or angle_rate is not None):
        raise ValueError("active_qd and polar rates are mutually exclusive")

    low, high = direct_length_range()
    if not ((length >= low) & (length <= high) & torch.isfinite(angle)).all():
        raise ValueError(f"expected finite angle and sagittal length in [{low}, {high}] m")
    values, slopes = _table(length.device, length.dtype)  # (knot, side, joint)
    step = (high - low) / (len(values) - 1)
    cell = (length - low) / step
    index = cell.long().clamp(max=len(values) - 2)
    t = (cell - index).unsqueeze(-1)
    side = torch.arange(2, device=length.device)
    a, b = values[index, side], values[index + 1, side]
    m, n = slopes[index, side], slopes[index + 1, side]
    # Hermite interpolation with slopes from the closed-chain Jacobian.
    secant = (b - a) / step
    c2, c3 = 3 * secant - 2 * m - n, m + n - 2 * secant
    pose = a + step * t * (m + t * (c2 + t * c3))
    tangent = m + t * (2 * c2 + 3 * t * c3)
    # Hip and crank share a +Y pivot. A common angle rigidly rotates the leg.
    pose[..., :2] += angle.unsqueeze(-1)
    if active_qd is not None:
        hip_rate, crank_rate = active_qd.unbind(-1)
        hip_slope, crank_slope = tangent[..., :2].unbind(-1)
        difference = crank_slope - hip_slope
        if (difference.abs() < 1e-6).any():
            raise ValueError("singular hip/crank rate mapping")
        length_rate = (crank_rate - hip_rate) / difference
        angle_rate = hip_rate - hip_slope * length_rate
    velocity = torch.zeros_like(pose) if length_rate is None else tangent * length_rate.unsqueeze(-1)
    if angle_rate is not None:
        velocity[..., :2] += angle_rate.unsqueeze(-1)

    q = length.new_zeros((*length.shape[:-1], len(DIRECT_JOINT_NAMES)))
    qd = torch.zeros_like(q)
    q[..., _LINK_IDS] = pose.flatten(-2)
    qd[..., _LINK_IDS] = velocity.flatten(-2)
    if wheel_q is not None:
        q[..., _WHEEL_IDS] = wheel_q
    if wheel_qd is not None:
        qd[..., _WHEEL_IDS] = wheel_qd
    if not (torch.isfinite(q) & torch.isfinite(qd)).all():
        raise ValueError("nonfinite direct reset coordinates or rates")
    return q, qd
