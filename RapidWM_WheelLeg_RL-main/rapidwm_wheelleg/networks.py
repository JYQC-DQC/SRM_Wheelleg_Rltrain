"""半隐式世界模型 WorldModel、可部署策略网络 Policy（standard/large/stm32）、Critic、BPTT 目标与 GAE。"""

from __future__ import annotations

import torch
import torch.nn as nn

from .mdp import invariant_features
from .rotations import mm3, mv3, so3_exp, so3_log, yaw_mat


def build_mlp(
    in_dim: int,
    hidden: tuple[int, ...] | list[int],
    out_dim: int,
    act=nn.ELU,
    layer_norm: bool = False,
) -> nn.Sequential:
    layers: list[nn.Module] = []
    d = in_dim
    for h in hidden:
        layers.append(nn.Linear(d, h))
        if layer_norm:
            layers.append(nn.LayerNorm(h))
        layers.append(act())
        d = h
    layers.append(nn.Linear(d, out_dim))
    return nn.Sequential(*layers)


class RunningNorm(nn.Module):
    """在线 Welford 均值/方差归一化器，统计量保存在 state_dict 中以保证导出确定性。"""

    def __init__(self, dim: int, max_count: float = 2e8, eps: float = 1e-2):
        super().__init__()
        self.register_buffer("mean", torch.zeros(dim))
        self.register_buffer("var", torch.ones(dim))
        self.register_buffer("count", torch.zeros(()))
        self.max_count = float(max_count)
        self.eps = float(eps)

    @torch.no_grad()
    def update(self, x: torch.Tensor) -> None:
        x = x.reshape(-1, x.shape[-1]).float()
        if x.numel() == 0:
            return
        n = float(x.shape[0])
        m = x.mean(0)
        v = x.var(0, unbiased=False)
        tot = self.count + n
        delta = m - self.mean
        new_mean = self.mean + delta * (n / tot)
        new_var = (self.var * self.count + v * n + (delta * delta) * (self.count * n / tot)) / tot
        live = (self.count < self.max_count) & torch.isfinite(m).all() & torch.isfinite(v).all()
        self.mean.copy_(torch.where(live, new_mean, self.mean))
        self.var.copy_(torch.where(live, new_var.clamp(min=1e-12), self.var))
        self.count.copy_(torch.where(live, tot, self.count))

    def std(self) -> torch.Tensor:
        return torch.sqrt(self.var + self.eps * self.eps)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return (x - self.mean) / self.std()


class WorldModel(nn.Module):
    """半隐式带延迟马尔可夫动力学模型：s_{t+1} = f(s_t, a_t, a_{t-1}, xi_n)。"""

    DRIFT_W = 0.625

    def __init__(
        self,
        nj: int,
        na: int,
        xi_dim: int,
        hidden: tuple[int, ...] = (1024, 1024, 1024),
        dt: float = 0.02,
        pos_mask: torch.Tensor | None = None,
        terrain_feat_dim: int = 0,
    ):
        super().__init__()
        self.nj = int(nj)
        self.na = int(na)
        self.dt = float(dt)
        self.terrain_feat_dim = int(terrain_feat_dim)
        self.in_dim = (13 + self.terrain_feat_dim + 2 * nj) + 2 * na + xi_dim
        self.out_dim = 12 + 2 * nj
        self.net = build_mlp(self.in_dim, hidden, self.out_dim, act=nn.SiLU, layer_norm=True)
        nn.init.zeros_(self.net[-1].weight)
        nn.init.zeros_(self.net[-1].bias)
        self.in_norm = RunningNorm(self.in_dim)
        self.out_norm = RunningNorm(self.out_dim, eps=1e-4)
        self.inc_norm = RunningNorm(self.out_dim, eps=1e-4)
        if pos_mask is not None:
            self.register_buffer("pos_mask", pos_mask.float().clone())
        else:
            self.register_buffer("pos_mask", torch.ones(nj))

    def inputs(self, S, a: torch.Tensor, a_prev: torch.Tensor, xi_n: torch.Tensor, terrain=None) -> torch.Tensor:
        return torch.cat((invariant_features(S, terrain), a, a_prev, xi_n), dim=-1)

    def _drift(self, S, v1: torch.Tensor, w1: torch.Tensor, qd1: torch.Tensor):
        _, R, v, w, _, qd = S
        a_w = self.dt * (1.0 - self.DRIFT_W)
        b_w = self.dt * self.DRIFT_W
        gp = mv3(yaw_mat(R).transpose(-1, -2), a_w * v + b_w * v1)
        gth = mv3(R.transpose(-1, -2), a_w * w + b_w * w1)
        gq = (a_w * qd + b_w * qd1) * self.pos_mask
        return gp, gth, gq

    @staticmethod
    def increments(S, S1) -> torch.Tensor:
        p, R, v, w, q, qd = S
        p1, R1, v1, w1, q1, qd1 = S1
        Rt = R.transpose(-1, -2)
        return torch.cat(
            (
                mv3(yaw_mat(R).transpose(-1, -2), p1 - p),
                so3_log(mm3(Rt, R1)),
                mv3(Rt, v1 - v),
                mv3(Rt, w1 - w),
                q1 - q,
                qd1 - qd,
            ),
            dim=-1,
        )

    def targets(self, S, S1) -> torch.Tensor:
        dp, dth, dv, dw, dq, dqd = self.increments(S, S1).split((3, 3, 3, 3, self.nj, self.nj), dim=-1)
        gp, gth, gq = self._drift(S, S1[2], S1[3], S1[5])
        dq_res = (dq - gq) * self.pos_mask
        return torch.cat((dp - gp, dth - gth, dv, dw, dq_res, dqd), dim=-1)

    @staticmethod
    def state_error(S_hat, S) -> torch.Tensor:
        return WorldModel.increments(S, S_hat)

    def integrate(self, S, d: torch.Tensor):
        p, R, v, w, q, qd = S
        dp, dth, dv, dw, dq, dqd = d.split((3, 3, 3, 3, self.nj, self.nj), dim=-1)
        v1 = v + mv3(R, dv)
        w1 = w + mv3(R, dw)
        qd1 = qd + dqd
        gp, gth, gq = self._drift(S, v1, w1, qd1)
        p1 = p + mv3(yaw_mat(R), dp + gp)
        R1 = mm3(R, so3_exp(dth + gth))
        q1 = (q + (dq + gq) * self.pos_mask) * self.pos_mask
        return (p1, R1, v1, w1, q1, qd1)

    def step(
        self,
        S,
        a: torch.Tensor,
        a_prev: torch.Tensor,
        xi_n: torch.Tensor,
        amp_dtype: torch.dtype | None = None,
        terrain=None,
    ):
        x = self.in_norm(self.inputs(S, a, a_prev, xi_n, terrain=terrain))
        if amp_dtype is not None and x.is_cuda:
            with torch.autocast("cuda", dtype=amp_dtype):
                pred = self.net(x).float()
        else:
            pred = self.net(x)
        d = pred * self.out_norm.std() + self.out_norm.mean
        return self.integrate(S, d)


POLICY_ARCHS: dict[str, dict] = {
    "standard": {"enc_hidden": (256, 128), "dec_hidden": (512, 256, 128), "z_dim": 32},
    "large": {"enc_hidden": (512, 256), "dec_hidden": (1024, 512, 256), "z_dim": 32},
    "stm32": {"enc_hidden": (64,), "dec_hidden": (128, 64), "z_dim": 16},
}


class Policy(nn.Module):
    """可部署的本体感觉策略网络：(obs_hist, goal) -> 归一化动作。"""

    def __init__(
        self,
        obs_dim: int,
        goal_dim: int,
        act_dim: int,
        hist: int = 8,
        z_dim: int = 32,
        enc_hidden: tuple[int, ...] = (256, 128),
        dec_hidden: tuple[int, ...] = (512, 256, 128),
    ):
        super().__init__()
        self.obs_dim = int(obs_dim)
        self.goal_dim = int(goal_dim)
        self.act_dim = int(act_dim)
        self.hist = int(hist)
        self.z_dim = int(z_dim)
        self.enc = build_mlp(goal_dim, enc_hidden, z_dim, act=nn.ELU)
        self.dec = build_mlp(z_dim + obs_dim * hist, dec_hidden, act_dim, act=nn.ELU)
        with torch.no_grad():
            self.dec[-1].weight.mul_(0.01)
            self.dec[-1].bias.zero_()
        self.obs_norm = RunningNorm(obs_dim)
        self.goal_norm = RunningNorm(goal_dim)
        self.symmetric = False

    def set_symmetric(self, mirror) -> "Policy":
        """启用严格矢状面左右镜像等变性：pi(M o, M g) = M pi(o, g)。"""
        self.symmetric = mirror is not None
        if self.symmetric:
            dev = self.dec[-1].weight.device
            m = mirror.to(dev)
            for name in ("obs_perm", "obs_sign", "goal_perm", "goal_sign", "act_perm", "act_sign"):
                self.register_buffer("m_" + name, getattr(m, name), persistent=True)
        return self

    def _load_from_state_dict(self, state_dict, prefix, *args, **kwargs) -> None:
        if (prefix + "m_obs_perm") in state_dict and not hasattr(self, "m_obs_perm"):
            for name in ("obs_perm", "obs_sign", "goal_perm", "goal_sign", "act_perm", "act_sign"):
                t = state_dict[prefix + "m_" + name]
                self.register_buffer("m_" + name, torch.zeros_like(t), persistent=True)
            self.symmetric = True
        super()._load_from_state_dict(state_dict, prefix, *args, **kwargs)

    def encode(self, goal: torch.Tensor) -> torch.Tensor:
        return torch.tanh(self.enc(self.goal_norm(goal)))

    def _forward_single(self, obs_hist: torch.Tensor, goal: torch.Tensor, amp_dtype: torch.dtype | None = None) -> torch.Tensor:
        o_flat = self.obs_norm(obs_hist).reshape(obs_hist.shape[0], self.hist * self.obs_dim)
        if amp_dtype is not None and o_flat.is_cuda:
            with torch.autocast("cuda", dtype=amp_dtype):
                z = self.encode(goal)
                return self.dec(torch.cat((z, o_flat), dim=-1)).float()
        z = self.encode(goal)
        return self.dec(torch.cat((z, o_flat), dim=-1))

    def forward(self, obs_hist: torch.Tensor, goal: torch.Tensor, amp_dtype: torch.dtype | None = None) -> torch.Tensor:
        if obs_hist.dim() == 2:
            obs_hist = obs_hist.view(obs_hist.shape[0], self.hist, self.obs_dim)
        if self.symmetric:
            n = obs_hist.shape[0]
            o2 = torch.cat((obs_hist, obs_hist[..., self.m_obs_perm] * self.m_obs_sign), dim=0)
            g2 = torch.cat((goal, goal[..., self.m_goal_perm] * self.m_goal_sign), dim=0)
            a2 = self._forward_single(o2, g2, amp_dtype=amp_dtype)
            return 0.5 * (a2[:n] + a2[n:][..., self.m_act_perm] * self.m_act_sign)
        return self._forward_single(obs_hist, goal, amp_dtype=amp_dtype)


def expand_policy_obs_state_dict(
    sd: dict[str, torch.Tensor],
    old_obs_dim: int,
    new_obs_dim: int,
    hist: int,
    z_dim: int,
) -> dict[str, torch.Tensor]:
    """新增观测通道时，对 Policy 的 state_dict 执行零初始化维度扩展。"""
    if old_obs_dim == new_obs_dim:
        return sd
    if new_obs_dim < old_obs_dim:
        raise ValueError(f"Cannot shrink policy obs_dim from {old_obs_dim} to {new_obs_dim}")
    out = {k: v.clone() for k, v in sd.items()}
    dev, dt = out["obs_norm.mean"].device, out["obs_norm.mean"].dtype
    pad = new_obs_dim - old_obs_dim
    out["obs_norm.mean"] = torch.cat((out["obs_norm.mean"], torch.full((pad,), 0.5, device=dev, dtype=dt)))
    out["obs_norm.var"] = torch.cat((out["obs_norm.var"], torch.full((pad,), 0.25, device=dev, dtype=dt)))

    w_old = out["dec.0.weight"]
    w_new = torch.zeros((w_old.shape[0], z_dim + hist * new_obs_dim), device=w_old.device, dtype=w_old.dtype)
    w_new[:, :z_dim] = w_old[:, :z_dim]
    for h in range(hist):
        o0 = z_dim + h * old_obs_dim
        n0 = z_dim + h * new_obs_dim
        w_new[:, n0 : n0 + old_obs_dim] = w_old[:, o0 : o0 + old_obs_dim]
    out["dec.0.weight"] = w_new
    return out


class Critic(nn.Module):
    """特权状态价值网络 Critic。"""

    def __init__(self, in_dim: int, hidden: tuple[int, ...] = (256, 256, 128)):
        super().__init__()
        self.net = build_mlp(in_dim, hidden, 1, act=nn.ELU)
        self.norm = RunningNorm(in_dim)

    def forward(self, x: torch.Tensor, amp_dtype: torch.dtype | None = None) -> torch.Tensor:
        xn = self.norm(x)
        if amp_dtype is not None and xn.is_cuda:
            with torch.autocast("cuda", dtype=amp_dtype):
                return self.net(xn).float().squeeze(-1)
        return self.net(xn).squeeze(-1)

    def actor_value(self, x: torch.Tensor, amp_dtype: torch.dtype | None = None) -> torch.Tensor:
        return self.forward(x, amp_dtype=amp_dtype)

    def loss(self, x: torch.Tensor, y: torch.Tensor, amp_dtype: torch.dtype | None = None) -> torch.Tensor:
        return (self.forward(x, amp_dtype=amp_dtype) - y).pow(2).mean()


class TwinCritic(nn.Module):
    """双头价值网络 TwinCritic：Actor BPTT 取 min(V1, V2)，自举目标取 mean(V1, V2)，并附带输入梯度平滑正则。"""

    def __init__(self, in_dim: int, hidden: tuple[int, ...] = (256, 256, 128), smoothness: float = 1e-3):
        super().__init__()
        self.net = build_mlp(in_dim, hidden, 1, act=nn.ELU)
        self.net2 = build_mlp(in_dim, hidden, 1, act=nn.ELU)
        self.norm = RunningNorm(in_dim)
        self.smoothness = float(smoothness)

    def heads(self, x: torch.Tensor, amp_dtype: torch.dtype | None = None) -> tuple[torch.Tensor, torch.Tensor]:
        xn = self.norm(x)
        if amp_dtype is not None and xn.is_cuda:
            with torch.autocast("cuda", dtype=amp_dtype):
                return self.net(xn).float().squeeze(-1), self.net2(xn).float().squeeze(-1)
        return self.net(xn).squeeze(-1), self.net2(xn).squeeze(-1)

    def forward(self, x: torch.Tensor, amp_dtype: torch.dtype | None = None) -> torch.Tensor:
        v1, v2 = self.heads(x, amp_dtype=amp_dtype)
        return 0.5 * (v1 + v2)

    def actor_value(self, x: torch.Tensor, amp_dtype: torch.dtype | None = None) -> torch.Tensor:
        v1, v2 = self.heads(x, amp_dtype=amp_dtype)
        return torch.minimum(v1, v2)

    def _gradient_penalty(self, x: torch.Tensor, amp_dtype: torch.dtype | None = None) -> torch.Tensor:
        xn = self.norm(x).detach().requires_grad_(True)
        total = torch.zeros((), device=x.device, dtype=torch.float32)
        for head in (self.net, self.net2):
            if amp_dtype is not None and xn.is_cuda:
                with torch.autocast("cuda", dtype=amp_dtype):
                    out = head(xn).float()
            else:
                out = head(xn)
            (g,) = torch.autograd.grad(out.sum(), xn, create_graph=True)
            total = total + g.pow(2).sum(dim=-1).mean()
        return self.smoothness * total

    def loss(self, x: torch.Tensor, y: torch.Tensor, amp_dtype: torch.dtype | None = None) -> torch.Tensor:
        v1, v2 = self.heads(x, amp_dtype=amp_dtype)
        mse = (v1 - y).pow(2).mean() + (v2 - y).pow(2).mean()
        if self.smoothness > 0.0:
            return mse + self._gradient_penalty(x, amp_dtype=amp_dtype)
        return mse


def actor_objective(
    r: torch.Tensor,
    d: torch.Tensor,
    v_boot: torch.Tensor | None,
    gamma: float,
    boot_coef: float = 1.0,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    H, B = r.shape
    acc = torch.ones_like(d[0])
    alive_list = []
    for t in range(H):
        acc = acc * (1.0 - d[t])
        alive_list.append(acc)
    alive = torch.stack(alive_list, dim=0)
    c_t = torch.cat((torch.ones(1, B, device=r.device, dtype=r.dtype), alive[:-1]), dim=0)
    gammas = (gamma ** torch.arange(H, device=r.device, dtype=r.dtype)).unsqueeze(-1)
    J = (gammas * c_t * r).sum(dim=0)
    c_end = alive[-1]
    if v_boot is not None:
        J = J + boot_coef * (gamma ** H) * c_end * v_boot
    return J, c_t, c_end


@torch.no_grad()
def gae_targets(V: torch.Tensor, rews: torch.Tensor, dones: torch.Tensor, gamma: float, lam: float) -> torch.Tensor:
    H = rews.shape[0]
    R = V[-1]
    targets = []
    for t in range(H - 1, -1, -1):
        R = rews[t] + gamma * (1.0 - dones[t]) * ((1.0 - lam) * V[t + 1] + lam * R)
        targets.append(R)
    return torch.stack(targets[::-1], dim=0)
