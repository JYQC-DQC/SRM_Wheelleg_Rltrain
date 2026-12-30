"""通用 4 维平地与 5 维按机器人尺度缩放的跳跃/下台阶指令库，支持自适应分桶采样。"""

from __future__ import annotations

import math

import torch

from .config import RobotConfig

BIN_FRAMES = 50
CMD_DIM = 4
JUMP_CMD_DIM = 5


def inject_jump_pulse(
    block: torch.Tensor,
    t0: int,
    h_base: float,
    h_peak: float,
    h_crouch: float = 0.125,
    h_land: float = 0.145,
    crouch_steps: int = 10,
    air_steps: int = 16,
    land_steps: int = 19,
) -> int:
    """向 block[:, 3:5] 写入平滑的三阶段跳跃脉冲（下蹲 -> 起跳滞空 -> 落地缓冲）。"""
    T = block.shape[0]
    t = t0
    n1 = min(crouch_steps, max(0, T - t))
    if n1 > 0:
        frac = torch.linspace(0.0, 1.0, n1)
        block[t : t + n1, 3] = h_base + (h_crouch - h_base) * frac
        block[t : t + n1, 4] = 0.5
        t += n1
    n2 = min(air_steps, max(0, T - t))
    if n2 > 0:
        s = torch.sin(torch.linspace(0.15 * math.pi, 0.85 * math.pi, n2))
        s = (s - s.min()) / (s.max() - s.min()).clamp(min=1e-6)
        block[t : t + n2, 3] = h_crouch + (h_peak - h_crouch) * (0.35 + 0.65 * s)
        block[t : t + n2, 4] = 1.0
        t += n2
    n3 = min(land_steps, max(0, T - t))
    if n3 > 0:
        frac = torch.linspace(0.0, 1.0, n3)
        block[t : t + n3, 3] = h_land + (h_base - h_land) * frac
        block[t : t + n3, 4] = 0.0
        t += n3
    return t


def inject_spin_translation(
    block: torch.Tensor,
    t0: int,
    n: int,
    vx_world: float,
    vy_world: float,
    wz: float,
    dt: float = 0.02,
    phase0: float = 0.0,
) -> None:
    """写入偏航不变的小陀螺平移指令（在航向坐标系下以 -wz 旋转 vx/vy）。"""
    if n <= 0:
        return
    ang = phase0 - float(wz) * (torch.arange(n, dtype=torch.float32) * float(dt))
    c, s = torch.cos(ang), torch.sin(ang)
    block[t0 : t0 + n, 0] = vx_world * c - vy_world * s
    block[t0 : t0 + n, 1] = vx_world * s + vy_world * c
    block[t0 : t0 + n, 2] = float(wz)


def eval_scenarios_for_robot(
    cfg: RobotConfig,
    z_stand: float,
) -> tuple[list[tuple[float, float, float, float]], list[str]]:
    """按任意机器人指令包络自动缩放的标准 18 场景平地评测集。"""
    vx_max = float(cfg.commands.vx_range[1])
    wz_max = float(cfg.commands.wz_range[1]) * 0.90
    h_lo, h_hi = cfg.commands.height_range
    h_lo_e = h_lo + 0.05 * (h_hi - h_lo)
    h_hi_e = h_hi - 0.05 * (h_hi - h_lo)
    h_nom = float(min(max(z_stand, h_lo), h_hi))
    specs = [
        ("stand_nom", (0.0, 0.0, 0.0, h_nom)),
        ("stand_low", (0.0, 0.0, 0.0, h_lo_e)),
        ("stand_high", (0.0, 0.0, 0.0, h_hi_e)),
        ("fwd_slow", (0.40 * vx_max, 0.0, 0.0, h_nom)),
        ("fwd_mid", (0.70 * vx_max, 0.0, 0.0, h_nom)),
        ("fwd_max", (vx_max, 0.0, 0.0, h_nom)),
        ("bwd_mid", (-0.70 * vx_max, 0.0, 0.0, h_nom)),
        ("bwd_max", (-vx_max, 0.0, 0.0, h_nom)),
        ("spin_ccw_mid", (0.0, 0.0, 0.50 * wz_max, h_nom)),
        ("spin_cw_mid", (0.0, 0.0, -0.50 * wz_max, h_nom)),
        ("spin_ccw_max", (0.0, 0.0, wz_max, h_nom)),
        ("spin_cw_max", (0.0, 0.0, -wz_max, h_nom)),
        ("spin_low_leg", (0.0, 0.0, 0.85 * wz_max, h_lo_e)),
        ("spin_high_leg", (0.0, 0.0, 0.75 * wz_max, h_hi_e)),
        ("turn_fwd_ccw", (0.60 * vx_max, 0.0, 0.40 * wz_max, h_nom)),
        ("turn_fwd_cw", (0.60 * vx_max, 0.0, -0.40 * wz_max, h_nom)),
        ("fwd_low_leg", (0.80 * vx_max, 0.0, 0.0, h_lo_e)),
        ("fwd_high_leg", (0.60 * vx_max, 0.0, 0.0, h_hi_e)),
    ]
    return [c for _, c in specs], [n for n, _ in specs]


def _u_rand(g: torch.Generator, lo: float, hi: float) -> float:
    return float(torch.rand(1, generator=g).item() * (hi - lo) + lo)


def _write_height_wave(
    block: torch.Tensor,
    t: int,
    n: int,
    height: tuple[float, float],
    dt: float,
    g: torch.Generator,
    min_amp_frac: float = 0.45,
) -> None:
    h_lo, h_hi = height
    h_mid = 0.5 * (h_lo + h_hi)
    h_amp = 0.5 * (h_hi - h_lo)
    ts = torch.arange(n, dtype=torch.float32) * dt
    wave = h_mid + _u_rand(g, min_amp_frac, 1.0) * h_amp * torch.sin(
        2.0 * math.pi * ts / _u_rand(g, 1.4, 3.0) + _u_rand(g, 0.0, 6.283)
    )
    block[t : t + n, 3] = wave.clamp(h_lo, h_hi)


def _aio_mode_terrain(block: torch.Tensor, t: int, n: int, cfg: dict, g: torch.Generator) -> None:
    vx_hi, (h_lo, h_hi) = cfg["vx_hi"], cfg["height"]
    h_mid_lo = h_lo + 0.20 * (h_hi - h_lo)
    if cfg.get("drill", False):
        vx = _u_rand(g, max(1.15, 0.40 * vx_hi), min(2.55, 0.88 * vx_hi))
        wz = _u_rand(g, -0.10, 0.10)
        hb = _u_rand(g, h_mid_lo, h_hi)
        block[t : t + n, 0], block[t : t + n, 2], block[t : t + n, 3] = vx, wz, hb
        return
    vx = _u_rand(g, 0.67 * vx_hi, vx_hi) if _u_rand(g, 0.0, 1.0) < 0.40 else _u_rand(g, 0.30 * vx_hi, vx_hi)
    hb = _u_rand(g, h_mid_lo, h_hi)
    block[t : t + n, 0], block[t : t + n, 2], block[t : t + n, 3] = vx, _u_rand(g, -0.45, 0.45), hb
    if n >= 90 and _u_rand(g, 0.0, 1.0) < 0.45:
        jt = t + int(torch.randint(25, n - 55, (1,), generator=g).item())
        inject_jump_pulse(block, jt, hb, _u_rand(g, *cfg["peak"]), h_crouch=cfg["h_crouch"], h_land=cfg["h_land"], air_steps=cfg["air_steps"])


def _aio_mode_spin_trans(block: torch.Tensor, t: int, n: int, cfg: dict, g: torch.Generator) -> None:
    vx_hi, wz_hi = cfg["vx_hi"], cfg["wz_hi"]
    sign = 1.0 if _u_rand(g, 0.0, 1.0) < 0.5 else -1.0
    wz = sign * _u_rand(g, max(3.5, 0.35 * wz_hi), 0.85 * wz_hi)
    v_mag = _u_rand(g, 0.15 * vx_hi, 0.55 * vx_hi)
    dir_ang = _u_rand(g, -math.pi, math.pi)
    inject_spin_translation(
        block, t, n, v_mag * math.cos(dir_ang), v_mag * math.sin(dir_ang), wz, dt=cfg["dt"], phase0=_u_rand(g, 0.0, 6.283)
    )
    block[t : t + n, 3] = _u_rand(g, *cfg["height"])


def _aio_mode_ultra_spin(block: torch.Tensor, t: int, n: int, cfg: dict, g: torch.Generator) -> None:
    wz_hi = cfg["wz_hi"]
    sign = 1.0 if _u_rand(g, 0.0, 1.0) < 0.5 else -1.0
    wz = sign * (_u_rand(g, 0.55 * wz_hi, wz_hi) if _u_rand(g, 0.0, 1.0) < 0.50 else _u_rand(g, 0.15 * wz_hi, 0.55 * wz_hi))
    block[t : t + n, 2] = wz
    if _u_rand(g, 0.0, 1.0) < 0.55:
        _write_height_wave(block, t, n, cfg["height"], cfg["dt"], g, min_amp_frac=0.50)
    else:
        block[t : t + n, 3] = _u_rand(g, *cfg["height"])


def _aio_mode_jump(block: torch.Tensor, t: int, n: int, cfg: dict, g: torch.Generator) -> None:
    vx_hi, (h_lo, h_hi) = cfg["vx_hi"], cfg["height"]
    h_mid_lo = h_lo + 0.20 * (h_hi - h_lo)
    h_mid_hi = h_hi - 0.15 * (h_hi - h_lo)
    running = _u_rand(g, 0.0, 1.0) < 0.55
    vx = _u_rand(g, 0.25 * vx_hi, 0.80 * vx_hi) if running else 0.0
    wz = _u_rand(g, -0.4, 0.4) if running else 0.0
    hb = _u_rand(g, h_mid_lo, h_mid_hi)
    block[t : t + n, 0], block[t : t + n, 2], block[t : t + n, 3] = vx, wz, hb
    if n >= 75:
        jt = t + int(torch.randint(20, min(65, n - 50) + 1, (1,), generator=g).item())
        end1 = inject_jump_pulse(block, jt, hb, _u_rand(g, *cfg["peak"]), h_crouch=cfg["h_crouch"], h_land=cfg["h_land"], air_steps=cfg["air_steps"])
        gap2 = int(torch.randint(0, 17, (1,), generator=g).item())
        if t + n - (end1 + gap2) >= 52 and _u_rand(g, 0.0, 1.0) < 0.65:
            inject_jump_pulse(block, end1 + gap2, hb, _u_rand(g, *cfg["peak"]), h_crouch=cfg["h_crouch"], h_land=cfg["h_land"], air_steps=cfg["air_steps"])


def _aio_mode_agile_flat(block: torch.Tensor, t: int, n: int, cfg: dict, g: torch.Generator) -> None:
    vx_hi, wz_hi = cfg["vx_hi"], cfg["wz_hi"]
    ang_vel_z = cfg["ang_vel_z"]
    r = _u_rand(g, 0.0, 1.0)
    if r < 0.12:
        vx, wz = 0.0, 0.0
    elif r < 0.52:
        sign = 1.0 if _u_rand(g, 0.0, 1.0) < 0.55 else -1.0
        vx = sign * _u_rand(g, 0.67 * vx_hi, vx_hi)
        wz = _u_rand(g, -0.25 * wz_hi, 0.25 * wz_hi)
    else:
        vx = _u_rand(g, *cfg["lin_vel_x"])
        wz_s = max(0.30, 0.85 - 0.50 * abs(vx) / max(vx_hi, 1e-6))
        wz = _u_rand(g, ang_vel_z[0] * wz_s, ang_vel_z[1] * wz_s)
    block[t : t + n, 0], block[t : t + n, 2] = vx, wz
    if _u_rand(g, 0.0, 1.0) < 0.25:
        _write_height_wave(block, t, n, cfg["height"], cfg["dt"], g, min_amp_frac=0.45)
    else:
        block[t : t + n, 3] = _u_rand(g, *cfg["height"])


def _aio_mode_tall_stair(block: torch.Tensor, t: int, n: int, cfg: dict, g: torch.Generator) -> None:
    vx_hi, (h_lo, h_hi) = cfg["vx_hi"], cfg["height"]
    if cfg.get("drill", False):
        vx = _u_rand(g, max(1.10, 0.38 * vx_hi), min(2.20, 0.75 * vx_hi))
        hb = _u_rand(g, 0.45 * (h_lo + h_hi), h_hi)
        block[t : t + n, 0], block[t : t + n, 2], block[t : t + n, 3] = vx, _u_rand(g, -0.10, 0.10), hb
        return
    vx = _u_rand(g, 0.25 * vx_hi, 0.72 * vx_hi)
    hb = _u_rand(g, 0.5 * (h_lo + h_hi), h_hi)
    block[t : t + n, 0], block[t : t + n, 2], block[t : t + n, 3] = vx, _u_rand(g, -0.25, 0.25), hb
    if n >= 80 and _u_rand(g, 0.0, 1.0) < 0.30:
        jt = t + int(torch.randint(15, n - 50, (1,), generator=g).item())
        inject_jump_pulse(block, jt, hb, _u_rand(g, *cfg["peak"]), h_crouch=cfg["h_crouch"], h_land=cfg["h_land"], air_steps=cfg["air_steps"])


_AIO_MODE_FNS = (
    _aio_mode_terrain,
    _aio_mode_spin_trans,
    _aio_mode_ultra_spin,
    _aio_mode_jump,
    _aio_mode_agile_flat,
    _aio_mode_tall_stair,
)


class CommandLib:
    """分段式指令库，内置 1 秒粒度自适应采样分桶（支持 4 维平地与 5 维跳跃指令）。"""

    def __init__(
        self,
        cmd: torch.Tensor,
        clip_lens: list[int],
        device: str | torch.device = "cpu",
        names: list[str] | None = None,
    ):
        if cmd.dim() != 2 or cmd.shape[1] not in (CMD_DIM, JUMP_CMD_DIM):
            raise ValueError(f"Expected cmd shape (T, 4|5), got {tuple(cmd.shape)}")
        self.device = torch.device(device)
        self.cmd_dim = int(cmd.shape[1])
        self.cmd = cmd.to(dtype=torch.float32, device=self.device)
        lens = [int(x) for x in clip_lens]
        self.clip_len = torch.tensor(lens, dtype=torch.long, device=self.device)
        starts = torch.cumsum(torch.tensor([0] + lens[:-1], dtype=torch.long), 0)
        self.clip_start = starts.to(self.device)
        self.clip_end = self.clip_start + self.clip_len - 1
        self.num_frames = int(sum(lens))
        self.clip_id = torch.cat([torch.full((n,), i, dtype=torch.long) for i, n in enumerate(lens)]).to(self.device)
        self.names = names or [f"clip{i:03d}" for i in range(len(lens))]

        bin_clip, bin_start, bin_end = [], [], []
        for c, n in enumerate(lens):
            c0 = int(self.clip_start[c])
            c_end = int(self.clip_end[c]) + 1
            for b in range((n + BIN_FRAMES - 1) // BIN_FRAMES):
                s = c0 + b * BIN_FRAMES
                e = min(s + BIN_FRAMES, c_end)
                bin_clip.append(c)
                bin_start.append(s)
                bin_end.append(e)
        self.bin_clip = torch.tensor(bin_clip, dtype=torch.long, device=self.device)
        self.bin_start = torch.tensor(bin_start, dtype=torch.long, device=self.device)
        self.bin_end = torch.tensor(bin_end, dtype=torch.long, device=self.device)
        self.num_bins = len(bin_start)
        self.frame_bin = torch.zeros(self.num_frames, dtype=torch.long, device=self.device)
        for b in range(self.num_bins):
            self.frame_bin[bin_start[b] : bin_end[b]] = b

    @staticmethod
    def random_flat(
        device: str | torch.device,
        lin_vel_x: tuple[float, float],
        ang_vel_z: tuple[float, float],
        height: tuple[float, float],
        num_clips: int = 256,
        clip_frames: int = 1200,
        seg_frames: tuple[int, int] = (150, 400),
        standing_prob: float = 0.12,
        pure_spin_prob: float = 0.25,
        height_wave_prob: float = 0.20,
        seed: int = 0,
    ) -> "CommandLib":
        g = torch.Generator(device="cpu").manual_seed(seed)

        def u(lo: float, hi: float) -> float:
            return float(torch.rand(1, generator=g).item() * (hi - lo) + lo)

        rows, lens, names = [], [], []
        h_mid = 0.5 * (height[0] + height[1])
        h_amp_max = 0.5 * (height[1] - height[0])
        for c in range(num_clips):
            block = torch.zeros(clip_frames, CMD_DIM)
            t = 0
            while t < clip_frames:
                n = min(int(torch.randint(seg_frames[0], seg_frames[1] + 1, (1,), generator=g).item()), clip_frames - t)
                r = float(torch.rand(1, generator=g).item())
                if r < standing_prob:
                    vx, wz = 0.0, 0.0
                elif r < standing_prob + pure_spin_prob:
                    vx, wz = 0.0, u(*ang_vel_z)
                else:
                    vx = u(*lin_vel_x)
                    vx_frac = abs(vx) / max(abs(lin_vel_x[0]), abs(lin_vel_x[1]), 1e-6)
                    wz_scale = max(0.35, 1.0 - 0.55 * vx_frac)
                    wz = u(ang_vel_z[0] * wz_scale, ang_vel_z[1] * wz_scale)
                block[t : t + n, 0] = vx
                block[t : t + n, 2] = wz
                if float(torch.rand(1, generator=g).item()) < height_wave_prob:
                    ts = torch.arange(n, dtype=torch.float32) * 0.02
                    block[t : t + n, 3] = (
                        h_mid + u(0.35, 1.0) * h_amp_max * torch.sin(2.0 * math.pi * ts / u(1.5, 3.5) + u(0.0, 6.283))
                    ).clamp(height[0], height[1])
                else:
                    block[t : t + n, 3] = u(*height)
                t += n
            rows.append(block)
            lens.append(clip_frames)
            names.append(f"cmd{c:03d}")
        return CommandLib(torch.cat(rows, dim=0), lens, device=device, names=names)

    @staticmethod
    def random_jump_step(
        device: str | torch.device,
        lin_vel_x: tuple[float, float],
        ang_vel_z: tuple[float, float],
        height: tuple[float, float],
        h_crouch: float,
        h_land: float,
        jump_peak_range: tuple[float, float],
        num_clips: int = 256,
        clip_frames: int = 800,
        seed: int = 0,
    ) -> "CommandLib":
        g = torch.Generator(device="cpu").manual_seed(seed)

        def u(lo: float, hi: float) -> float:
            return float(torch.rand(1, generator=g).item() * (hi - lo) + lo)

        rows, lens, names = [], [], []
        h_lo, h_hi = height
        h_mid_lo = h_lo + 0.25 * (h_hi - h_lo)
        h_mid_hi = h_hi - 0.20 * (h_hi - h_lo)
        vx_hi = lin_vel_x[1]

        for c in range(num_clips):
            block = torch.zeros(clip_frames, JUMP_CMD_DIM)
            mode = c % 4
            t = 0
            while t < clip_frames:
                n = min(int(torch.randint(110, 220, (1,), generator=g).item()), clip_frames - t)
                if mode == 0:
                    vx = u(0.35 * vx_hi, 0.92 * vx_hi)
                    wz = u(-0.4, 0.4)
                    hb = u(h_mid_lo, h_mid_hi)
                    block[t : t + n, 0], block[t : t + n, 2], block[t : t + n, 3] = vx, wz, hb
                    if n >= 90 and float(torch.rand(1, generator=g).item()) < 0.30:
                        jt = t + int(torch.randint(25, n - 55, (1,), generator=g).item())
                        inject_jump_pulse(block, jt, hb, u(*jump_peak_range), h_crouch=h_crouch, h_land=h_land)
                elif mode in (1, 2):
                    running = float(torch.rand(1, generator=g).item()) < 0.50
                    vx = u(0.25 * vx_hi, 0.85 * vx_hi) if running else 0.0
                    wz = u(-0.5, 0.5) if running else 0.0
                    hb = u(h_mid_lo, h_mid_hi)
                    block[t : t + n, 0], block[t : t + n, 2], block[t : t + n, 3] = vx, wz, hb
                    if n >= 75:
                        jt = t + int(torch.randint(20, n - 50, (1,), generator=g).item())
                        inject_jump_pulse(block, jt, hb, u(*jump_peak_range), h_crouch=h_crouch, h_land=h_land)
                else:
                    r = float(torch.rand(1, generator=g).item())
                    if r < 0.15:
                        vx, wz = 0.0, 0.0
                    elif r < 0.50:
                        vx, wz = 0.0, u(*ang_vel_z)
                    else:
                        vx, wz = u(*lin_vel_x), u(ang_vel_z[0] * 0.45, ang_vel_z[1] * 0.45)
                    block[t : t + n, 0], block[t : t + n, 2], block[t : t + n, 3] = vx, wz, u(h_lo, h_hi)
                t += n
            rows.append(block)
            lens.append(clip_frames)
            names.append(f"js{c:03d}")
        return CommandLib(torch.cat(rows, dim=0), lens, device=device, names=names)

    @staticmethod
    def random_all_in_one(
        device: str | torch.device,
        lin_vel_x: tuple[float, float],
        ang_vel_z: tuple[float, float],
        height: tuple[float, float],
        h_crouch: float,
        h_land: float,
        jump_peak_range: tuple[float, float],
        control_dt: float = 0.02,
        num_clips: int = 300,
        clip_frames: int = 800,
        seed: int = 0,
        drill_mode: bool = False,
        air_steps: int = 16,
    ) -> "CommandLib":
        """全能力 5 维指令库：覆盖高速冲刺、高速小陀螺、小陀螺平移、高腿上台阶与高跳。"""
        g = torch.Generator(device="cpu").manual_seed(seed)
        cfg = {
            "lin_vel_x": lin_vel_x,
            "ang_vel_z": ang_vel_z,
            "vx_hi": float(lin_vel_x[1]),
            "wz_hi": float(ang_vel_z[1]),
            "height": height,
            "h_crouch": h_crouch,
            "h_land": h_land,
            "peak": jump_peak_range,
            "air_steps": int(air_steps),
            "dt": control_dt,
            "drill": bool(drill_mode),
        }
        rows, lens, names = [], [], []
        for c in range(num_clips):
            block = torch.zeros(clip_frames, JUMP_CMD_DIM)
            fn = _AIO_MODE_FNS[c % len(_AIO_MODE_FNS)]
            t = 0
            while t < clip_frames:
                n = min(int(torch.randint(110, 220, (1,), generator=g).item()), clip_frames - t)
                fn(block, t, n, cfg, g)
                t += n
            rows.append(block)
            lens.append(clip_frames)
            names.append(f"aio{c:03d}")
        return CommandLib(torch.cat(rows, dim=0), lens, device=device, names=names)

    @staticmethod
    def fixed(commands, device: str | torch.device, frames: int = 301, names: list[str] | None = None) -> "CommandLib":
        c = torch.as_tensor(commands, dtype=torch.float32)
        if c.dim() == 1:
            c = c.unsqueeze(0)
        n = c.shape[0]
        cmd = c.repeat_interleave(frames, dim=0)
        names = names or [f"vx{v[0]:+.2f}_wz{v[2]:+.2f}_h{v[3]:.3f}" for v in c.tolist()]
        return CommandLib(cmd, [frames] * n, device=device, names=names)

    def cmd_at(self, f: torch.Tensor) -> torch.Tensor:
        return self.cmd[f.clamp(0, self.num_frames - 1)]

    def future_frames(self, f: torch.Tensor, K: int) -> torch.Tensor:
        f_clamped = f.clamp(0, self.num_frames - 1)
        end = self.clip_end[self.clip_id[f_clamped]]
        fut = f_clamped.unsqueeze(-1) + torch.arange(1, K + 1, device=f.device)
        return torch.minimum(fut, end.unsqueeze(-1))

    def goal(self, f: torch.Tensor, K: int) -> torch.Tensor:
        fut = self.future_frames(f, K)
        return self.cmd[fut].reshape(f.shape[0], -1)
