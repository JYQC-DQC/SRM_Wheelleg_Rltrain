"""可微批量 SO(3) 旋转矩阵与四元数工具集（采用与 MuJoCo 一致的 wxyz 约定）。"""

from __future__ import annotations

import torch
import torch.nn.functional as F


def mm3(A: torch.Tensor, B: torch.Tensor) -> torch.Tensor:
    return (A.unsqueeze(-1) * B.unsqueeze(-3)).sum(-2)


def mv3(A: torch.Tensor, v: torch.Tensor) -> torch.Tensor:
    return (A * v.unsqueeze(-2)).sum(-1)


def quat_to_mat(q: torch.Tensor) -> torch.Tensor:
    w, x, y, z = F.normalize(q, dim=-1).unbind(-1)
    return torch.stack(
        (
            1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - w * z), 2.0 * (x * z + w * y),
            2.0 * (x * y + w * z), 1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - w * x),
            2.0 * (x * z - w * y), 2.0 * (y * z + w * x), 1.0 - 2.0 * (x * x + y * y),
        ),
        dim=-1,
    ).reshape(*q.shape[:-1], 3, 3)


def mat_to_quat(m: torch.Tensor) -> torch.Tensor:
    m00, m01, m02 = m[..., 0, 0], m[..., 0, 1], m[..., 0, 2]
    m10, m11, m12 = m[..., 1, 0], m[..., 1, 1], m[..., 1, 2]
    m20, m21, m22 = m[..., 2, 0], m[..., 2, 1], m[..., 2, 2]
    qw = torch.sqrt(torch.clamp(1.0 + m00 + m11 + m22, min=1e-10)) * 0.5
    qx = torch.sqrt(torch.clamp(1.0 + m00 - m11 - m22, min=1e-10)) * 0.5
    qy = torch.sqrt(torch.clamp(1.0 - m00 + m11 - m22, min=1e-10)) * 0.5
    qz = torch.sqrt(torch.clamp(1.0 - m00 - m11 + m22, min=1e-10)) * 0.5
    cands = torch.stack(
        (
            torch.stack((qw, (m21 - m12) / (4.0 * qw), (m02 - m20) / (4.0 * qw), (m10 - m01) / (4.0 * qw)), dim=-1),
            torch.stack(((m21 - m12) / (4.0 * qx), qx, (m01 + m10) / (4.0 * qx), (m02 + m20) / (4.0 * qx)), dim=-1),
            torch.stack(((m02 - m20) / (4.0 * qy), (m01 + m10) / (4.0 * qy), qy, (m12 + m21) / (4.0 * qy)), dim=-1),
            torch.stack(((m10 - m01) / (4.0 * qz), (m02 + m20) / (4.0 * qz), (m12 + m21) / (4.0 * qz), qz), dim=-1),
        ),
        dim=-2,
    )
    idx = torch.stack((qw, qx, qy, qz), dim=-1).argmax(dim=-1)
    q = F.normalize(torch.gather(cands, -2, idx[..., None, None].expand(*idx.shape, 1, 4)).squeeze(-2), dim=-1)
    return q * torch.where(q[..., :1] < 0.0, -1.0, 1.0)


def skew(v: torch.Tensor) -> torch.Tensor:
    x, y, z = v.unbind(-1)
    o = torch.zeros_like(x)
    return torch.stack((o, -z, y, z, o, -x, -y, x, o), dim=-1).reshape(*v.shape[:-1], 3, 3)


def axis_angle_to_mat(axis: torch.Tensor, angle: torch.Tensor) -> torch.Tensor:
    x, y, z = axis.unbind(-1)
    c, s = torch.cos(angle), torch.sin(angle)
    omc = 1.0 - c
    return torch.stack(
        (
            c + x * x * omc, x * y * omc - z * s, x * z * omc + y * s,
            y * x * omc + z * s, c + y * y * omc, y * z * omc - x * s,
            z * x * omc - y * s, z * y * omc + x * s, c + z * z * omc,
        ),
        dim=-1,
    ).reshape(*angle.shape, 3, 3)


def so3_exp(v: torch.Tensor) -> torch.Tensor:
    t2 = (v * v).sum(dim=-1, keepdim=True)
    th = torch.sqrt(t2 + 1e-12)
    sm = t2 < 1e-8
    a = torch.where(sm, 1.0 - t2 / 6.0, torch.sin(th) / th)
    b = torch.where(sm, 0.5 - t2 / 24.0, (1.0 - torch.cos(th)) / (t2 + 1e-12))
    K = skew(v)
    eye = torch.eye(3, device=v.device, dtype=v.dtype).expand(K.shape)
    return eye + a[..., None] * K + b[..., None] * mm3(K, K)


def so3_log(R: torch.Tensor) -> torch.Tensor:
    q = mat_to_quat(R)
    q = q * torch.where(q[..., :1] < 0.0, -1.0, 1.0)
    v = q[..., 1:]
    sh = torch.linalg.norm(v, dim=-1, keepdim=True)
    return v * torch.where(
        sh < 1e-6,
        2.0 / torch.clamp(q[..., :1], min=1e-6),
        2.0 * torch.atan2(sh, q[..., :1]) / (sh + 1e-12),
    )


def mat_to_6d(R: torch.Tensor) -> torch.Tensor:
    return R[..., :, :2].reshape(*R.shape[:-2], 6)


def yaw_mat(R: torch.Tensor) -> torch.Tensor:
    yaw = torch.atan2(R[..., 1, 0], R[..., 0, 0])
    c, s = torch.cos(yaw), torch.sin(yaw)
    o, z = torch.ones_like(c), torch.zeros_like(c)
    return torch.stack((c, -s, z, s, c, z, z, z, o), dim=-1).reshape(*yaw.shape, 3, 3)
