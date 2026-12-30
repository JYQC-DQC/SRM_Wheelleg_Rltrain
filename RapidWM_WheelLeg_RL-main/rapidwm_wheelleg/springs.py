"""可插拔被动/主动辅助弹簧力模型（如 wheelbipe_v14_2 的线性气弹簧）。"""

from __future__ import annotations

import torch

from .config import SpringConfig


def compute_spring_force(cfg: SpringConfig, q_spring: torch.Tensor, bias: torch.Tensor) -> torch.Tensor:
    """计算广义弹簧执行器力，对应线性气弹簧力学模型。"""
    if cfg.kind == "none" or q_spring.shape[-1] == 0:
        return torch.zeros_like(q_spring)
    if cfg.kind == "linear":
        length = torch.clamp(cfg.offset - q_spring, min=0.0)
        slope = (cfg.force_up - cfg.force_down) / max(cfg.length, 1e-6)
        return cfg.force_down + slope * length + bias
    raise ValueError(f"Unsupported spring kind: {cfg.kind!r}")
