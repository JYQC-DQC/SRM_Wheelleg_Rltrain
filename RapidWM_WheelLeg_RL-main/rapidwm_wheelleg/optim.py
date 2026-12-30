"""MuonAdam 优化器（支持回退至 AdamW）、ActionLayout 分组梯度裁剪钩子与 BoostCosineSchedule 学习率调度器。"""

from __future__ import annotations

import math
from dataclasses import dataclass

import torch
import torch.nn as nn


@dataclass(frozen=True)
class ActionLayout:
    """将策略输出按物理量纲划分为位置组（腿部关节）与速度组（车轮驱动）。"""

    pos_idx: tuple[int, ...]
    vel_idx: tuple[int, ...]
    cap_pos: float = 1.0
    cap_vel: float = 1.0
    outlier_sigma: float = 3.0


def _clip_group_grad(g: torch.Tensor, cap: torch.Tensor | float, outlier_sigma: float, eps: float = 1e-8) -> torch.Tensor:
    # 1) 基于批中位数行范数的无分支逐样本离群梯度裁剪（抵御接触导致的极端梯度尖峰）
    row_norm = torch.sqrt(g.pow(2).sum(dim=-1, keepdim=True) + eps)
    batch_med_norm = row_norm.median() + eps
    g1 = g * torch.clamp((outlier_sigma * batch_med_norm) / row_norm, max=1.0)
    # 2) 逐组 RMS 信赖域上限裁剪（低于上限时保留 BPTT 时间衰减结构）
    grp_rms = torch.sqrt(g1.pow(2).mean() + eps)
    return g1 * torch.clamp(cap / grp_rms, max=1.0)


class _ClipAdjoint(torch.autograd.Function):
    """在世界模型推演步边界按批中位数相对阈值执行逐样本伴随梯度裁剪。"""

    @staticmethod
    def forward(ctx, k: float, *xs: torch.Tensor):
        ctx.k = float(k)
        return tuple(x.view_as(x) for x in xs)

    @staticmethod
    def backward(ctx, *grads: torch.Tensor | None):
        first = next((g for g in grads if g is not None), None)
        if first is None:
            return (None, *grads)
        bsz = first.shape[0]
        sq = sum(g.reshape(bsz, -1).pow(2).sum(dim=-1) for g in grads if g is not None)
        norm = sq.sqrt()
        limit = ctx.k * norm.median()
        scale = torch.where(norm > limit, limit / norm.clamp_min(1e-30), torch.ones_like(norm))
        out = tuple(
            None if g is None else g * scale.view((bsz,) + (1,) * (g.dim() - 1))
            for g in grads
        )
        return (None, *out)


def clip_adjoint(k: float, *xs: torch.Tensor) -> tuple[torch.Tensor, ...]:
    """前向恒等映射；反向按 ``k * batch_median`` 裁剪各样本联合伴随梯度范数（兼容 CUDA Graph）。"""
    return _ClipAdjoint.apply(float(k), *xs)


class GradSpikeGuard:
    """驻留设备端的滑动窗口中位数梯度尖峰抑制器。"""

    def __init__(self, window: int = 32, scale: float = 2.0, device: str | torch.device = "cpu"):
        self.window = max(1, int(window))
        self.scale = float(scale)
        self.device = torch.device(device)
        self.ring = torch.full((self.window,), float("nan"), dtype=torch.float32, device=self.device)
        self.pos = 0

    @torch.no_grad()
    def apply(self, params, grad_norm: torch.Tensor, finite: torch.Tensor) -> torch.Tensor:
        """当 ``grad_norm > scale * nanmedian(ring)`` 时按比例缩放参数梯度，全程无主机同步。"""
        gn = grad_norm.float()
        med = torch.nanmedian(self.ring)
        bound = self.scale * med
        ready = torch.isfinite(bound) & (~torch.isnan(self.ring).any())
        shrink = torch.where(ready & finite & (gn > bound), bound / gn.clamp_min(1e-12), torch.ones_like(gn))
        grads = [p.grad for p in params if p.grad is not None]
        if grads:
            torch._foreach_mul_(grads, shrink)
        self.ring[self.pos] = torch.where(finite, gn, torch.where(torch.isfinite(med), med, gn))
        self.pos = (self.pos + 1) % self.window
        return shrink


def _as_slice_or_tensor(idx: tuple[int, ...], device: torch.device) -> slice | torch.Tensor | None:
    if not idx:
        return None
    if idx == tuple(range(idx[0], idx[0] + len(idx))):
        return slice(idx[0], idx[0] + len(idx))
    return torch.tensor(idx, dtype=torch.long, device=device)


class _GroupedGradClipFn(torch.autograd.Function):
    @staticmethod
    def forward(
        ctx,
        a: torch.Tensor,
        trust_scale: torch.Tensor,
        pos_sel: slice | torch.Tensor | None,
        vel_sel: slice | torch.Tensor | None,
        cap_pos: float,
        cap_vel: float,
        outlier_sigma: float,
    ):
        ctx.pos_is_slice = isinstance(pos_sel, slice) or pos_sel is None
        ctx.vel_is_slice = isinstance(vel_sel, slice) or vel_sel is None
        ctx.pos_slice = pos_sel if ctx.pos_is_slice else None
        ctx.vel_slice = vel_sel if ctx.vel_is_slice else None
        ctx.save_for_backward(
            trust_scale,
            None if ctx.pos_is_slice else pos_sel,
            None if ctx.vel_is_slice else vel_sel,
        )
        ctx.cap_pos = cap_pos
        ctx.cap_vel = cap_vel
        ctx.outlier_sigma = outlier_sigma
        return a

    @staticmethod
    def backward(ctx, grad_out: torch.Tensor):
        trust_scale, pos_t, vel_t = ctx.saved_tensors
        ts = trust_scale.clamp(min=1e-3)
        out = grad_out.clone()
        pos_sel = ctx.pos_slice if ctx.pos_is_slice else pos_t
        vel_sel = ctx.vel_slice if ctx.vel_is_slice else vel_t
        if pos_sel is not None:
            out[..., pos_sel] = _clip_group_grad(grad_out[..., pos_sel], ctx.cap_pos * ts, ctx.outlier_sigma)
        if vel_sel is not None:
            out[..., vel_sel] = _clip_group_grad(grad_out[..., vel_sel], ctx.cap_vel * ts, ctx.outlier_sigma)
        return out, None, None, None, None, None, None


_LAYOUT_SEL_CACHE: dict[tuple[tuple[int, ...], str], slice | torch.Tensor | None] = {}


def apply_grouped_grad_hook(
    a: torch.Tensor,
    layout: ActionLayout,
    trust_scale: torch.Tensor | float = 1.0,
) -> torch.Tensor:
    """前向恒等映射；反向按物理分组独立执行梯度裁剪（兼容 CUDA Graph）。"""
    if not isinstance(trust_scale, torch.Tensor):
        trust_scale = torch.tensor(float(trust_scale), dtype=a.dtype, device=a.device)
    dev_key = str(a.device)
    kp = (layout.pos_idx, dev_key)
    kv = (layout.vel_idx, dev_key)
    if kp not in _LAYOUT_SEL_CACHE:
        _LAYOUT_SEL_CACHE[kp] = _as_slice_or_tensor(layout.pos_idx, a.device)
    if kv not in _LAYOUT_SEL_CACHE:
        _LAYOUT_SEL_CACHE[kv] = _as_slice_or_tensor(layout.vel_idx, a.device)
    return _GroupedGradClipFn.apply(
        a,
        trust_scale,
        _LAYOUT_SEL_CACHE[kp],
        _LAYOUT_SEL_CACHE[kv],
        layout.cap_pos,
        layout.cap_vel,
        layout.outlier_sigma,
    )


@dataclass(frozen=True)
class BoostCosineSchedule:
    """预热 -> 前期加速保持 -> 余弦衰减学习率调度器，同时提供信赖域下限缩放曲线。"""

    base_lr: float
    total_iters: int
    warmup_iters: int = 100
    boost_factor: float = 1.5
    boost_hold: int = 300
    lr_floor: float = 0.05
    trust_step_floor: float = 0.30

    def lr_at(self, it: int) -> float:
        i = max(0, int(it))
        w = max(1, self.warmup_iters)
        if i < w:
            return self.base_lr * self.boost_factor * (i / w)
        hold_end = w + max(0, self.boost_hold)
        if i <= hold_end:
            return self.base_lr * self.boost_factor
        decay_span = max(1, self.total_iters - hold_end)
        frac = min(max((i - hold_end) / decay_span, 0.0), 1.0)
        peak = self.boost_factor
        return self.base_lr * (self.lr_floor + (peak - self.lr_floor) * 0.5 * (1.0 + math.cos(math.pi * frac)))

    def trust_scale(self, it: int) -> float:
        frac = min(max(it / max(self.total_iters, 1), 0.0), 1.0)
        return self.trust_step_floor + (1.0 - self.trust_step_floor) * 0.5 * (1.0 + math.cos(math.pi * frac))


class MuonAdam:
    """隐藏层二维 MLP 矩阵使用 Muon，其余参数使用融合可捕获 Adam，不支持时自动回退至 AdamW。"""

    def __init__(
        self,
        model: nn.Module,
        mlps: list[nn.Module],
        lr: float,
        betas: tuple[float, float] = (0.9, 0.95),
        fused: bool = True,
        capturable: bool = False,
        use_muon: bool = True,
    ):
        hidden_ids = {
            id(layer.weight)
            for mlp in mlps
            for layer in [m for m in mlp.modules() if isinstance(m, nn.Linear)][1:-1]
        }
        muon_params = [p for p in model.parameters() if id(p) in hidden_ids and p.requires_grad and p.ndim == 2]
        adam_params = [p for p in model.parameters() if id(p) not in hidden_ids and p.requires_grad]

        dev = next(model.parameters()).device
        can_fused = bool(fused and dev.type == "cuda")
        self.capturable = bool(capturable and dev.type == "cuda")
        has_muon = bool(use_muon and muon_params and hasattr(torch.optim, "Muon"))
        self.using_muon = has_muon

        lr_val = torch.tensor(float(lr), device=dev) if self.capturable else float(lr)
        if has_muon:
            self.muon = torch.optim.Muon(
                muon_params,
                lr=lr_val.clone() if isinstance(lr_val, torch.Tensor) else lr_val,
                weight_decay=0.0,
                adjust_lr_fn="match_rms_adamw",
            )
            self.adam = torch.optim.Adam(
                adam_params,
                lr=lr_val.clone() if isinstance(lr_val, torch.Tensor) else lr_val,
                betas=betas,
                fused=can_fused,
                capturable=self.capturable,
            )
        else:
            self.muon = None
            all_p = muon_params + adam_params
            self.adam = torch.optim.AdamW(
                all_p,
                lr=lr_val,
                betas=betas,
                weight_decay=1e-4,
                fused=can_fused,
                capturable=self.capturable,
            )

    @property
    def param_groups(self):
        return (self.muon.param_groups if self.muon is not None else []) + self.adam.param_groups

    def zero_grad(self, set_to_none: bool = True) -> None:
        if self.muon is not None:
            self.muon.zero_grad(set_to_none=set_to_none)
        self.adam.zero_grad(set_to_none=set_to_none)

    @torch.no_grad()
    def set_lr(self, lr: float) -> None:
        for g in self.param_groups:
            if isinstance(g["lr"], torch.Tensor):
                g["lr"].fill_(float(lr))
            else:
                g["lr"] = float(lr)

    @torch.no_grad()
    def _muon_step_capturable(self, ok: torch.Tensor | None = None) -> None:
        from torch.optim._muon import _adjust_lr, _zeropower_via_newtonschulz

        assert self.muon is not None
        for g in self.muon.param_groups:
            for p in g["params"]:
                if p.grad is None:
                    continue
                buf = self.muon.state[p].setdefault(
                    "momentum_buffer", torch.zeros_like(p.grad, memory_format=torch.preserve_format)
                )
                if ok is None:
                    buf.lerp_(p.grad, 1.0 - g["momentum"])
                else:
                    buf.copy_(torch.where(ok, buf.lerp(p.grad, 1.0 - g["momentum"]), buf))
                upd = _zeropower_via_newtonschulz(
                    p.grad.lerp(buf, g["momentum"]) if g["nesterov"] else buf,
                    g["ns_coefficients"],
                    g["ns_steps"],
                    g["eps"],
                )
                d = upd.to(p.dtype) * (g["lr"] * -_adjust_lr(1.0, g["adjust_lr_fn"], p.shape))
                p.add_(d if ok is None else torch.where(ok, d, 0.0))

    @torch.no_grad()
    def step(self, ok: torch.Tensor | None = None) -> None:
        if self.muon is not None:
            if self.capturable or ok is not None:
                self._muon_step_capturable(ok)
            else:
                self.muon.step()
        if ok is not None and self.adam.defaults.get("fused", False):
            self.adam.found_inf = (~ok).float()
            try:
                self.adam.step()
            finally:
                self.adam.found_inf = None
        else:
            if ok is None or bool(ok.item()):
                self.adam.step()

    def state_dict(self) -> dict:
        return {
            "using_muon": self.using_muon,
            "muon": self.muon.state_dict() if self.muon is not None else None,
            "adam": self.adam.state_dict(),
        }

    def load_state_dict(self, sd: dict) -> None:
        lrs = [g["lr"] for g in self.param_groups]
        if self.muon is not None and sd.get("muon") is not None:
            self.muon.load_state_dict(sd["muon"])
        self.adam.load_state_dict(sd["adam"])
        if self.capturable:
            for g, lr_t in zip(self.param_groups, lrs):
                lr_t.fill_(float(g["lr"]))
                g["lr"] = lr_t
