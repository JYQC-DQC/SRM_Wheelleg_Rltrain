"""零主机同步 GPU 指针环形缓冲区，用于多步 WM 窗口采样及按回合截断的策略起始状态采样。"""

from __future__ import annotations

import torch


class ReplayArchive:
    """基于二进制计数器的对数间隔历史归档（MimicNow），可在指数级时间跨度上保留早期数据块。"""

    _KEYS = ("s", "s1", "a", "a_prev", "done", "f", "xi")

    def __init__(
        self,
        num_envs: int,
        state_dim: int,
        act_dim: int,
        xi_dim: int,
        levels: int = 6,
        chunks: int = 4,
        chunk_steps: int = 16,
        device: str | torch.device = "cpu",
    ):
        self.L = int(levels)
        self.K = int(chunks)
        self.C = int(chunk_steps)
        self.N = int(num_envs)
        self.dev = torch.device(device)
        rows = self.L * self.K * self.C
        self.data = {
            "s": torch.zeros(rows, self.N, state_dim, dtype=torch.float32, device=self.dev),
            "s1": torch.zeros(rows, self.N, state_dim, dtype=torch.float32, device=self.dev),
            "a": torch.zeros(rows, self.N, act_dim, dtype=torch.float32, device=self.dev),
            "a_prev": torch.zeros(rows, self.N, act_dim, dtype=torch.float32, device=self.dev),
            "done": torch.zeros(rows, self.N, dtype=torch.bool, device=self.dev),
            "f": torch.zeros(rows, self.N, dtype=torch.long, device=self.dev),
            "xi": torch.zeros(rows, self.N, xi_dim, dtype=torch.float32, device=self.dev),
        }
        self.head = [0] * self.L
        self.count = [0] * self.L
        self.evicted = [0] * self.L
        self._filled_slots: list[int] = []
        # 固定静态 GPU 张量（零重新分配，完全兼容 CUDA Graph）
        self.slots_buf = torch.zeros(max(1, self.L * self.K), dtype=torch.long, device=self.dev)
        self.num_slots_dev = torch.zeros(1, dtype=torch.long, device=self.dev)
        self.inserted = 0

    @property
    def slots(self) -> torch.Tensor | None:
        return self.slots_buf[: len(self._filled_slots)] if self._filled_slots else None

    def _rows(self, slot: int) -> slice:
        return slice(slot * self.C, (slot + 1) * self.C)

    def _insert(self, level: int, chunk: dict[str, torch.Tensor]) -> None:
        if level >= self.L:
            return
        slot = level * self.K + self.head[level]
        if self.count[level] == self.K:
            carry = self.evicted[level] % 2 == 0
            self.evicted[level] += 1
            if carry:
                self._insert(level + 1, {k: v[self._rows(slot)].clone() for k, v in self.data.items()})
        else:
            self.count[level] += 1
        for k in self._KEYS:
            self.data[k][self._rows(slot)].copy_(chunk[k])
        if slot not in self._filled_slots:
            pos = len(self._filled_slots)
            self._filled_slots.append(slot)
            self.slots_buf[pos] = slot
            self.num_slots_dev.fill_(len(self._filled_slots))
        self.head[level] = (self.head[level] + 1) % self.K

    def receive(self, chunk: dict[str, torch.Tensor]) -> None:
        self._insert(0, chunk)
        self.inserted += 1

    def _pick_slots(self, batch: int) -> torch.Tensor:
        u = torch.clamp(self.num_slots_dev, min=1)
        idx = torch.minimum((torch.rand((batch,), device=self.dev) * u.float()).long(), u - 1)
        return self.slots_buf[idx]

    def sample_windows(self, batch: int, window: int) -> dict[str, torch.Tensor]:
        assert window <= self.C
        pick = self._pick_slots(batch)
        t0 = torch.randint(0, self.C - window + 1, (batch,), device=self.dev)
        rows = (pick * self.C + t0).unsqueeze(-1) + torch.arange(window, device=self.dev).unsqueeze(0)
        env = torch.randint(0, self.N, (batch,), device=self.dev).unsqueeze(-1).expand_as(rows)
        d = self.data["done"][rows, env]
        prev_done = torch.cat((torch.zeros(batch, 1, dtype=torch.bool, device=self.dev), d[:, :-1]), dim=1)
        mask = (prev_done.cumsum(dim=1) == 0).float()
        return {
            "s": self.data["s"][rows, env],
            "s1": self.data["s1"][rows, env],
            "a": self.data["a"][rows, env],
            "a_prev": self.data["a_prev"][rows, env],
            "xi": self.data["xi"][rows, env],
            "mask": mask,
        }

    def sample_starts(self, batch: int, hist: int) -> tuple[dict[str, torch.Tensor], dict[str, torch.Tensor]]:
        pick = self._pick_slots(batch)
        off = torch.randint(0, self.C, (batch,), device=self.dev)
        env = torch.randint(0, self.N, (batch,), device=self.dev)
        row = pick * self.C + off
        back = torch.minimum(torch.arange(hist - 1, -1, -1, device=self.dev).unsqueeze(0), off.unsqueeze(-1))
        t_hist = row.unsqueeze(-1) - back
        e_hist = env.unsqueeze(-1).expand_as(t_hist)
        d_prev = self.data["done"][t_hist, e_hist][:, :-1]
        pos = torch.arange(1, hist, device=self.dev).unsqueeze(0)
        ep_start = torch.where(d_prev, pos, torch.zeros_like(pos)).max(dim=1).values
        slot_idx = torch.arange(hist, device=self.dev).unsqueeze(0).expand(batch, hist)
        t_clean = t_hist.gather(1, torch.maximum(slot_idx, ep_start.unsqueeze(-1)))
        start = {k: self.data[k][row, env] for k in ("s", "a_prev", "f", "xi")}
        history = {k: self.data[k][t_clean, e_hist] for k in ("s", "a_prev", "f", "xi")}
        return start, history


class ReplayBuffer:
    """固定容量 (T, N) 环形回放缓冲区，支持 CUDA Graph 安全写入与可选对数间隔 ReplayArchive。"""

    def __init__(
        self,
        cap: int,
        num_envs: int,
        state_dim: int,
        act_dim: int,
        xi_dim: int,
        device: str | torch.device,
        archive_levels: int = 0,
        archive_chunks: int = 4,
        archive_chunk_steps: int = 16,
        archive_mix: float = 0.0,
    ):
        self.cap = int(cap)
        self.N = int(num_envs)
        self.dev = torch.device(device)
        self.s = torch.zeros(self.cap, self.N, state_dim, dtype=torch.float32, device=self.dev)
        self.s1 = torch.zeros(self.cap, self.N, state_dim, dtype=torch.float32, device=self.dev)
        self.a = torch.zeros(self.cap, self.N, act_dim, dtype=torch.float32, device=self.dev)
        self.a_prev = torch.zeros(self.cap, self.N, act_dim, dtype=torch.float32, device=self.dev)
        self.done = torch.zeros(self.cap, self.N, dtype=torch.bool, device=self.dev)
        self.f = torch.zeros(self.cap, self.N, dtype=torch.long, device=self.dev)
        self.xi = torch.zeros(self.cap, self.N, xi_dim, dtype=torch.float32, device=self.dev)
        self.ptr = 0
        self.size = 0
        self._evict_steps = 0
        self.archive_mix = float(archive_mix) if archive_levels > 0 else 0.0
        self.archive = (
            ReplayArchive(
                num_envs, state_dim, act_dim, xi_dim,
                levels=archive_levels, chunks=archive_chunks, chunk_steps=archive_chunk_steps, device=self.dev,
            )
            if archive_levels > 0
            else None
        )
        # 供 CUDA Graph 捕获使用的静态 GPU 标量索引（图内无主机指针修改）
        self.ptr_dev = torch.zeros(1, dtype=torch.long, device=self.dev)
        self.size_dev = torch.zeros(1, dtype=torch.long, device=self.dev)

    def _archive_about_to_overwrite(self) -> None:
        if self.archive is None or self.size < self.cap:
            return
        if self._evict_steps % self.archive.C == 0:
            c = self.archive.C
            idx = (self.ptr + torch.arange(c, device=self.dev)) % self.cap
            chunk = {
                "s": self.s[idx].clone(),
                "s1": self.s1[idx].clone(),
                "a": self.a[idx].clone(),
                "a_prev": self.a_prev[idx].clone(),
                "done": self.done[idx].clone(),
                "f": self.f[idx].clone(),
                "xi": self.xi[idx].clone(),
            }
            self.archive.receive(chunk)
        self._evict_steps += 1

    def add_device(self, step_out: dict[str, torch.Tensor]) -> None:
        """使用静态 GPU 标量索引执行 CUDA Graph 安全写入（图外需调用 advance_host() 同步主机元数据）。"""
        idx = self.ptr_dev
        self.s.index_copy_(0, idx, step_out["s"].unsqueeze(0))
        self.s1.index_copy_(0, idx, step_out["s1"].unsqueeze(0))
        self.a.index_copy_(0, idx, step_out["a"].unsqueeze(0))
        self.a_prev.index_copy_(0, idx, step_out["a_prev"].unsqueeze(0))
        self.done.index_copy_(0, idx, step_out["done"].unsqueeze(0))
        self.f.index_copy_(0, idx, step_out["f"].unsqueeze(0))
        self.xi.index_copy_(0, idx, step_out["xi"].unsqueeze(0))
        self.ptr_dev.copy_((self.ptr_dev + 1) % self.cap)
        self.size_dev.copy_(torch.clamp(self.size_dev + 1, max=self.cap))

    def advance_host(self) -> None:
        """在 CUDA Graph 外同步一次 add_device() 对应的主机侧指针与计数，并归档即将被覆盖的数据块。"""
        self.ptr = (self.ptr + 1) % self.cap
        if self.size < self.cap:
            self.size += 1
        elif self.archive is not None:
            # 在后续写入覆盖之前，提前归档写指针前方最旧的数据块
            self._archive_about_to_overwrite()

    def add(self, step_out: dict[str, torch.Tensor]) -> None:
        self._archive_about_to_overwrite()
        self.add_device(step_out)
        self.ptr = (self.ptr + 1) % self.cap
        if self.size < self.cap:
            self.size += 1

    def _age_to_ring_dev(self, age: torch.Tensor) -> torch.Tensor:
        base = (self.ptr_dev - self.size_dev) % self.cap
        return (base + age) % self.cap

    def _randint_dev(self, upper: torch.Tensor, batch: int) -> torch.Tensor:
        u = torch.clamp(upper, min=1)
        return torch.minimum((torch.rand((batch,), device=self.dev) * u.float()).long(), u - 1)

    def sample_windows(self, batch: int, window: int) -> dict[str, torch.Tensor]:
        if self.size < window + 1:
            raise RuntimeError(f"ReplayBuffer needs >= {window + 1} steps, has {self.size}")
        n_arc = (
            min(batch - 1, max(1, int(round(batch * self.archive_mix))))
            if (self.archive is not None and self.archive.slots is not None and self.archive_mix > 0.0 and window <= self.archive.C)
            else 0
        )
        n_main = batch - n_arc
        age0 = self._randint_dev(self.size_dev - window, n_main)
        env = torch.randint(0, self.N, (n_main,), device=self.dev)
        t_idx = self._age_to_ring_dev(age0.unsqueeze(-1) + torch.arange(window, device=self.dev).unsqueeze(0))
        e_idx = env.unsqueeze(-1).expand(n_main, window)
        d = self.done[t_idx, e_idx]
        prev_done = torch.cat((torch.zeros(n_main, 1, dtype=torch.bool, device=self.dev), d[:, :-1]), dim=1)
        mask = (prev_done.cumsum(dim=1) == 0).float()
        out = {
            "s": self.s[t_idx, e_idx],
            "s1": self.s1[t_idx, e_idx],
            "a": self.a[t_idx, e_idx],
            "a_prev": self.a_prev[t_idx, e_idx],
            "xi": self.xi[t_idx, e_idx],
            "mask": mask,
        }
        if n_arc > 0 and self.archive is not None:
            arc = self.archive.sample_windows(n_arc, window)
            out = {k: torch.cat((out[k], arc[k]), dim=0) for k in out}
        return out

    def sample_starts(self, batch: int, hist: int) -> tuple[dict[str, torch.Tensor], dict[str, torch.Tensor]]:
        if self.size < hist + 2:
            raise RuntimeError(f"ReplayBuffer needs >= {hist + 2} steps, has {self.size}")
        n_arc = (
            min(batch - 1, max(1, int(round(batch * self.archive_mix))))
            if (self.archive is not None and self.archive.slots is not None and self.archive_mix > 0.0)
            else 0
        )
        n_main = batch - n_arc
        age0 = (hist - 1) + self._randint_dev(self.size_dev - hist, n_main)
        env = torch.randint(0, self.N, (n_main,), device=self.dev)
        back = torch.arange(hist - 1, -1, -1, device=self.dev)
        t_hist = self._age_to_ring_dev(age0.unsqueeze(-1) - back.unsqueeze(0))
        e_hist = env.unsqueeze(-1).expand(n_main, hist)

        d_prev = self.done[t_hist, e_hist][:, :-1]
        pos = torch.arange(1, hist, device=self.dev).unsqueeze(0)
        ep_start_slot = torch.where(d_prev, pos, torch.zeros_like(pos)).max(dim=1).values
        slot_idx = torch.arange(hist, device=self.dev).unsqueeze(0).expand(n_main, hist)
        t_clean = t_hist.gather(1, torch.maximum(slot_idx, ep_start_slot.unsqueeze(-1)))
        t_cur = t_hist[:, -1]

        start = {
            "s": self.s[t_cur, env],
            "a_prev": self.a_prev[t_cur, env],
            "f": self.f[t_cur, env],
            "xi": self.xi[t_cur, env],
        }
        history = {
            "s": self.s[t_clean, e_hist],
            "a_prev": self.a_prev[t_clean, e_hist],
            "f": self.f[t_clean, e_hist],
            "xi": self.xi[t_clean, e_hist],
        }
        if n_arc > 0 and self.archive is not None:
            arc_s, arc_h = self.archive.sample_starts(n_arc, hist)
            start = {k: torch.cat((start[k], arc_s[k]), dim=0) for k in start}
            history = {k: torch.cat((history[k], arc_h[k]), dim=0) for k in history}
        return start, history
