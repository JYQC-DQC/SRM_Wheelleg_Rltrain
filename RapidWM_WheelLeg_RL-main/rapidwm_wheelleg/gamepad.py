"""零依赖 Linux /dev/input/js* 手柄驱动与通用遥操作指令映射器。"""

from __future__ import annotations

import array
import errno
import fcntl
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

JS_EVENT_BUTTON = 0x01
JS_EVENT_AXIS = 0x02
JS_EVENT_INIT = 0x80
JS_EVENT_FMT = "IhBB"
JS_EVENT_SIZE = struct.calcsize(JS_EVENT_FMT)

JSIOCGAXES = 0x80016A11
JSIOCGBUTTONS = 0x80016A12
JSIOCGNAME_128 = 0x80806A13
JSIOCGAXMAP = 0x80406A32
JSIOCGBTNMAP = 0x84006A34

ABS_X, ABS_Y, ABS_Z, ABS_RX, ABS_RY, ABS_RZ = 0x00, 0x01, 0x02, 0x03, 0x04, 0x05
ABS_GAS, ABS_BRAKE = 0x09, 0x0A
BTN_SOUTH, BTN_EAST, BTN_NORTH, BTN_WEST, BTN_SELECT, BTN_START = 0x130, 0x131, 0x133, 0x134, 0x13A, 0x13B


@dataclass(frozen=True)
class StickReading:
    lx: float = 0.0
    ly: float = 0.0
    rx: float = 0.0
    ry: float = 0.0
    lt: float = 0.0  # [0.0, 1.0] 左扳机（缩短腿长）
    rt: float = 0.0  # [0.0, 1.0] 右扳机（伸长腿长）


@dataclass(frozen=True)
class TeleopCommand:
    vx: float
    vy: float
    wz: float
    height: float
    jump: float = 0.0


@dataclass(frozen=True)
class TeleopConfig:
    vx_range: tuple[float, float] = (-1.0, 1.0)
    wz_range: tuple[float, float] = (-5.5, 5.5)
    height_range: tuple[float, float] = (0.142, 0.208)
    nominal_height: float = 0.1722
    deadzone: float = 0.12
    expo: float = 1.8
    vx_scale: float = 0.70
    wz_drive_max: float = 3.2
    height_rate: float = 0.08
    vx_slew: float = 2.4
    wz_slew: float = 7.0
    stick_mode: str = "trigger"

    def __post_init__(self) -> None:
        if self.stick_mode not in ("trigger", "robomaster", "fps"):
            raise ValueError(f"Unsupported stick_mode={self.stick_mode!r}")
        if not (0.0 <= self.deadzone < 1.0):
            raise ValueError(f"deadzone must be in [0, 1), got {self.deadzone}")
        if self.expo < 1.0:
            raise ValueError(f"expo must be >= 1.0, got {self.expo}")


def clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def shape_axis(raw: float, deadzone: float, expo: float = 1.0) -> float:
    mag = abs(raw)
    if mag <= deadzone:
        return 0.0
    scaled = min(1.0, (mag - deadzone) / (1.0 - deadzone))
    if expo > 1.0:
        scaled = scaled ** expo
    return scaled if raw > 0.0 else -scaled


def slew_limit(current: float, target: float, max_rate: float, dt: float) -> float:
    if max_rate <= 0.0 or dt <= 0.0:
        return target
    step = max_rate * dt
    return current + clamp(target - current, -step, step)


def resolve_stick_axes(axmap: Sequence[int], n_axes: int) -> tuple[int, int, int, int]:
    code_to_idx = {int(code): idx for idx, code in enumerate(axmap[:n_axes])}
    lx = code_to_idx.get(ABS_X, 0)
    ly = code_to_idx.get(ABS_Y, 1)
    if ABS_RX in code_to_idx and ABS_RY in code_to_idx:
        return (lx, ly, code_to_idx[ABS_RX], code_to_idx[ABS_RY])
    if ABS_Z in code_to_idx and ABS_RZ in code_to_idx:
        return (lx, ly, code_to_idx[ABS_Z], code_to_idx[ABS_RZ])
    return (lx, ly, 3 if n_axes >= 5 else min(2, max(0, n_axes - 1)), 4 if n_axes >= 5 else min(3, max(0, n_axes - 1)))


def resolve_trigger_axes(axmap: Sequence[int], n_axes: int) -> tuple[int | None, int | None]:
    """兼容 HID（ABS_BRAKE/ABS_GAS）与 XInput（ABS_Z/ABS_RZ）手柄，解析左右扳机轴索引 (LT_idx, RT_idx)。"""
    code_to_idx = {int(code): idx for idx, code in enumerate(axmap[:n_axes])}
    if ABS_BRAKE in code_to_idx and ABS_GAS in code_to_idx:
        return (code_to_idx[ABS_BRAKE], code_to_idx[ABS_GAS])
    if ABS_RX in code_to_idx and ABS_RY in code_to_idx and ABS_Z in code_to_idx and ABS_RZ in code_to_idx:
        return (code_to_idx[ABS_Z], code_to_idx[ABS_RZ])
    if n_axes >= 6:
        return (5, 4)
    return (None, None)


def resolve_action_buttons(btnmap: Sequence[int], n_buttons: int) -> dict[str, int]:
    c = {int(code): idx for idx, code in enumerate(btnmap[:n_buttons])}
    return {
        "jump": c.get(BTN_SOUTH, 0),
        "push": c.get(BTN_EAST, 1),
        "reset_h": c.get(BTN_NORTH, 3 if n_buttons > 3 else 2),
        "zero_vel": c.get(BTN_WEST, 2 if n_buttons > 2 else 1),
        "back": c.get(BTN_SELECT, 6 if n_buttons > 6 else max(0, n_buttons - 2)),
        "start": c.get(BTN_START, 7 if n_buttons > 7 else max(0, n_buttons - 1)),
    }


def parse_js_event(raw: bytes) -> tuple[int, int, int, bool, int]:
    t_ms, val, raw_type, num = struct.unpack(JS_EVENT_FMT, raw)
    return t_ms, val, (raw_type & ~JS_EVENT_INIT), bool(raw_type & JS_EVENT_INIT), num


def find_js_device(preferred: Optional[str] = None) -> Optional[Path]:
    if preferred:
        p = Path(preferred)
        return p if p.exists() else None
    dev_dir = Path("/dev/input")
    if not dev_dir.exists():
        return None
    cands = sorted(dev_dir.glob("js*"), key=lambda p: p.name)
    return cands[0] if cands else None


class TeleopMapper:
    """将双摇杆输入与键盘偏置转换为平滑限幅后的通用 RL 控制指令。"""

    def __init__(self, cfg: TeleopConfig | None = None):
        self.cfg = cfg or TeleopConfig()
        self.vx = 0.0
        self.vy = 0.0
        self.wz = 0.0
        self.height = clamp(self.cfg.nominal_height, *self.cfg.height_range)
        self.kb_vx = 0.0
        self.kb_wz = 0.0

    def reset(self) -> None:
        self.vx = self.vy = self.wz = self.kb_vx = self.kb_wz = 0.0
        self.height = clamp(self.cfg.nominal_height, *self.cfg.height_range)

    def zero_velocity(self) -> None:
        self.vx = self.vy = self.wz = self.kb_vx = self.kb_wz = 0.0

    def reset_height(self) -> None:
        self.height = clamp(self.cfg.nominal_height, *self.cfg.height_range)

    def nudge_kb(self, dvx: float = 0.0, dwz: float = 0.0, dheight: float = 0.0) -> None:
        self.kb_vx = clamp(self.kb_vx + dvx, *self.cfg.vx_range)
        self.kb_wz = clamp(self.kb_wz + dwz, *self.cfg.wz_range)
        self.height = clamp(self.height + dheight, *self.cfg.height_range)

    def update(self, sticks: StickReading, dt: float, spin_mode: bool = False) -> TeleopCommand:
        dz = self.cfg.deadzone
        expo = self.cfg.expo
        if self.cfg.stick_mode == "trigger":
            # 左摇杆：平面移动（上下为 vx，自旋平移模式下左右为 vy）；
            # 右摇杆 X：偏航转向；RT：伸腿增高（+height）；LT：缩腿降低（-height）
            vx_ax = -sticks.ly
            vy_ax = -sticks.lx
            wz_ax = -sticks.rx
            h_ax = clamp(sticks.rt, 0.0, 1.0) - clamp(sticks.lt, 0.0, 1.0)
        elif self.cfg.stick_mode == "fps":
            vx_ax, vy_ax, wz_ax, h_ax = -sticks.ly, 0.0, -sticks.rx, -sticks.ry
        else:
            vx_ax, vy_ax, wz_ax, h_ax = -sticks.ry, 0.0, -sticks.rx, -sticks.ly
        vx_s = shape_axis(vx_ax, dz, expo)
        vy_s = shape_axis(vy_ax, dz, expo)
        wz_s = shape_axis(wz_ax, dz, expo)
        h_s = shape_axis(h_ax, dz, 1.0)
        vx_lim = (self.cfg.vx_range[1] if vx_s >= 0.0 else abs(self.cfg.vx_range[0])) * self.cfg.vx_scale
        vy_lim = (self.cfg.vx_range[1] if vy_s >= 0.0 else abs(self.cfg.vx_range[0])) * self.cfg.vx_scale
        wz_raw_lim = self.cfg.wz_range[1] if wz_s >= 0.0 else abs(self.cfg.wz_range[0])
        wz_lim = wz_raw_lim if spin_mode else min(wz_raw_lim, self.cfg.wz_drive_max)
        self.vx = slew_limit(self.vx, clamp(vx_s * vx_lim + self.kb_vx, *self.cfg.vx_range), self.cfg.vx_slew, dt)
        self.vy = slew_limit(self.vy, clamp(vy_s * vy_lim, *self.cfg.vx_range), self.cfg.vx_slew, dt)
        self.wz = slew_limit(self.wz, clamp(wz_s * wz_lim + self.kb_wz, *self.cfg.wz_range), self.cfg.wz_slew, dt)
        self.height = clamp(self.height + h_s * self.cfg.height_rate * dt, *self.cfg.height_range)
        return TeleopCommand(vx=self.vx, vy=self.vy, wz=self.wz, height=self.height)


class LinuxJoystick:
    """支持热插拔自动重连的非阻塞 Linux /dev/input/js* 手柄读取器。"""

    def __init__(self, device: Optional[str] = None, axes_override: Optional[tuple[int, int, int, int]] = None, reconnect_interval: float = 1.0):
        self.preferred_device = device
        self.axes_override = axes_override
        self.reconnect_interval = float(reconnect_interval)
        self.fd: Optional[int] = None
        self.device_path: Optional[Path] = None
        self.name = ""
        self.n_axes = 0
        self.n_buttons = 0
        self.axes_idx = (0, 1, 3, 4)
        self.trigger_idx: tuple[int | None, int | None] = (None, None)
        self.buttons_idx = {"jump": 0, "push": 1, "zero_vel": 2, "reset_h": 3, "back": 6, "start": 7}
        self.axis_values: list[float] = []
        self.button_values: list[int] = []
        self.pressed_buttons: list[int] = []
        self._last_scan = -999.0
        self.last_error = ""
        self.try_connect(force=True)

    @property
    def connected(self) -> bool:
        return self.fd is not None

    def try_connect(self, force: bool = False) -> bool:
        if self.fd is not None:
            return True
        now = time.monotonic()
        if not force and (now - self._last_scan) < self.reconnect_interval:
            return False
        self._last_scan = now
        dev = find_js_device(self.preferred_device)
        if dev is None:
            return False
        try:
            fd = os.open(str(dev), os.O_RDONLY | os.O_NONBLOCK)
            buf_n = array.array("B", [0] * 128)
            fcntl.ioctl(fd, JSIOCGNAME_128, buf_n)
            name = bytes(buf_n).split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip() or str(dev)
            ba, bb = array.array("B", [0]), array.array("B", [0])
            fcntl.ioctl(fd, JSIOCGAXES, ba)
            fcntl.ioctl(fd, JSIOCGBUTTONS, bb)
            n_axes, n_btns = int(ba[0]), int(bb[0])
            axmap = array.array("B", [0] * 64)
            btnmap = array.array("H", [0] * 512)
            try:
                fcntl.ioctl(fd, JSIOCGAXMAP, axmap)
                auto_axes = resolve_stick_axes(axmap, n_axes)
                auto_triggers = resolve_trigger_axes(axmap, n_axes)
            except OSError:
                auto_axes = (0, 1, 3, 4) if n_axes >= 5 else (0, 1, 2, 3)
                auto_triggers = (5, 4) if n_axes >= 6 else (None, None)
            try:
                fcntl.ioctl(fd, JSIOCGBTNMAP, btnmap)
                auto_btns = resolve_action_buttons(btnmap, n_btns)
            except OSError:
                auto_btns = dict(self.buttons_idx)
        except OSError as exc:
            self.last_error = f"无法打开 {dev}: {exc}"
            return False

        self.fd, self.device_path, self.name = fd, dev, name
        self.n_axes, self.n_buttons = n_axes, n_btns
        self.axes_idx = self.axes_override or auto_axes
        self.trigger_idx = auto_triggers
        self.buttons_idx = auto_btns
        self.axis_values = [0.0] * max(n_axes, 6)
        for ti in self.trigger_idx:
            if ti is not None and ti < len(self.axis_values):
                self.axis_values[ti] = -1.0
        self.button_values = [0] * max(n_btns, 16)
        self.last_error = ""
        self.poll(ignore_init_edges=True)
        return True

    def disconnect(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def poll(self, ignore_init_edges: bool = False) -> bool:
        self.pressed_buttons.clear()
        if self.fd is None:
            return self.try_connect(force=False)
        while True:
            try:
                raw = os.read(self.fd, JS_EVENT_SIZE)
            except BlockingIOError:
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                self.last_error = f"手柄已断开: {exc}"
                self.disconnect()
                return False
            if len(raw) < JS_EVENT_SIZE:
                break
            _, val, ev_type, is_init, num = parse_js_event(raw)
            if ev_type == JS_EVENT_AXIS and num < len(self.axis_values):
                self.axis_values[num] = clamp(val / 32767.0, -1.0, 1.0)
            elif ev_type == JS_EVENT_BUTTON and num < len(self.button_values):
                prev = self.button_values[num]
                self.button_values[num] = 1 if val else 0
                if val and not prev and not (ignore_init_edges and is_init):
                    self.pressed_buttons.append(num)
        return True

    def sticks(self) -> StickReading:
        if self.fd is None:
            return StickReading()
        n = len(self.axis_values)
        i0, i1, i2, i3 = self.axes_idx
        i_lt, i_rt = self.trigger_idx
        lt = 0.5 * (self.axis_values[i_lt] + 1.0) if (i_lt is not None and i_lt < n) else 0.0
        rt = 0.5 * (self.axis_values[i_rt] + 1.0) if (i_rt is not None and i_rt < n) else 0.0
        return StickReading(
            lx=self.axis_values[i0] if i0 < n else 0.0,
            ly=self.axis_values[i1] if i1 < n else 0.0,
            rx=self.axis_values[i2] if i2 < n else 0.0,
            ry=self.axis_values[i3] if i3 < n else 0.0,
            lt=clamp(lt, 0.0, 1.0),
            rt=clamp(rt, 0.0, 1.0),
        )

    def pressed_actions(self) -> set[str]:
        if not self.pressed_buttons:
            return set()
        ps = set(self.pressed_buttons)
        return {name for name, idx in self.buttons_idx.items() if idx in ps}

    def close(self) -> None:
        self.disconnect()


def probe_gamepad_cli(device: Optional[str] = None) -> int:
    js = LinuxJoystick(device=device)
    print("等待连接游戏手柄（Ctrl+C 退出）...")
    announced = False
    try:
        while True:
            ok = js.poll()
            if ok and not announced:
                announced = True
                print(f"[已连接] {js.name} ({js.device_path}) axes={js.axes_idx} btns={js.buttons_idx}")
            elif not ok and announced:
                announced = False
                print(f"[断开] {js.last_error}")
            if ok:
                s = js.sticks()
                print(f"\rL=({s.lx:+.2f},{s.ly:+.2f}) R=({s.rx:+.2f},{s.ry:+.2f}) LT={s.lt:.2f} RT={s.rt:.2f}   ", end="", flush=True)
            time.sleep(0.03)
    except KeyboardInterrupt:
        print()
    finally:
        js.close()
    return 0
