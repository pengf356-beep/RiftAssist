"""Pluggable Windows hardware-scancode input layer (SendInput + window management).

Includes Per-Monitor V2 DPI awareness, accurate virtual-desktop normalization,
smooth 3-step cursor interpolation, and Gaussian jitter/hold timing.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import random
import sys
import time
from dataclasses import dataclass
from typing import Optional

# Enable Per-Monitor V2 DPI awareness so GetClientRect aligns 1:1 with SendInput
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

ULONG_PTR = ctypes.c_uint64 if sys.maxsize > 2**32 else ctypes.c_uint32

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

MAPVK_VK_TO_VSC = 0
SW_RESTORE = 9

VK_MAP: dict[str, int] = {
    **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
    **{str(d): 0x30 + d for d in range(10)},
    "TAB": 0x09,
    "ENTER": 0x0D,
    "RETURN": 0x0D,
    "SHIFT": 0x10,
    "CTRL": 0x11,
    "ESC": 0x1B,
    "SPACE": 0x20,
    "BACKSPACE": 0x08,
    " ": 0x20,
    "F1": 0x70,
    "F2": 0x71,
    "F3": 0x72,
    "F4": 0x73,
    "F5": 0x74,
    "F6": 0x75,
    "F7": 0x76,
    "F8": 0x77,
    "F9": 0x78,
    "F10": 0x79,
}


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUT_UNION),
    ]


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    def rel(self, rx: float, ry: float) -> tuple[int, int]:
        return (
            int(self.left + rx * self.width),
            int(self.top + ry * self.height),
        )


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def is_key_pressed(vk_name: str) -> bool:
    vk = VK_MAP[vk_name.upper()]
    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


def find_game_window() -> Optional[int]:
    """Find the live League of Legends.exe game window HWND."""
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW("RiotWindowClass", None)
    if hwnd and user32.IsWindowVisible(hwnd):
        return int(hwnd)
    hwnd = user32.FindWindowW(None, "League of Legends (TM) Client")
    if hwnd and user32.IsWindowVisible(hwnd):
        return int(hwnd)
    return None


def get_client_rect(hwnd: int) -> Optional[Rect]:
    user32 = ctypes.windll.user32
    rect = wintypes.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    pt = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None
    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w < 300 or h < 200:
        return None
    return Rect(left=pt.x, top=pt.y, width=w, height=h)


def focus_window(hwnd: int) -> None:
    user32 = ctypes.windll.user32
    if user32.GetForegroundWindow() == hwnd:
        return
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)


class InputBackend:
    """Base interface so SendInput can be swapped for CH9329/HID hardware without changing bot logic."""

    def move_to(self, x: int, y: int) -> None:
        raise NotImplementedError

    def click(self, x: int, y: int, button: str = "left", jitter: int = 3) -> None:
        raise NotImplementedError

    def key_down(self, key: str) -> None:
        raise NotImplementedError

    def key_up(self, key: str) -> None:
        raise NotImplementedError

    def tap_key(self, key: str, hold: float = 0.055) -> None:
        raise NotImplementedError

    def combo(self, mod: str, key: str) -> None:
        raise NotImplementedError

    def type_ascii(self, text: str, delay: float = 0.035) -> None:
        raise NotImplementedError

    def attack_move_hold(self, x: int, y: int, jitter: int = 4) -> None:
        raise NotImplementedError


class SendInputBackend(InputBackend):
    """Win32 SendInput with hardware scan codes, smooth interpolation, and Gaussian timing."""

    def __init__(self) -> None:
        self._user32 = ctypes.windll.user32
        self._user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
        self._user32.SendInput.restype = wintypes.UINT
        self._last_pos: Optional[tuple[int, int]] = None

    def _screen_metrics(self) -> tuple[int, int, int, int]:
        sm_x = self._user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
        sm_y = self._user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
        sm_w = self._user32.GetSystemMetrics(78) or self._user32.GetSystemMetrics(0)
        sm_h = self._user32.GetSystemMetrics(79) or self._user32.GetSystemMetrics(1)
        return sm_x, sm_y, max(1, sm_w), max(1, sm_h)

    def _to_abs(self, x: int, y: int) -> tuple[int, int]:
        vx, vy, vw, vh = self._screen_metrics()
        nx = int(round(((x - vx) * 65535.0) / max(1, vw - 1)))
        ny = int(round(((y - vy) * 65535.0) / max(1, vh - 1)))
        return max(0, min(65535, nx)), max(0, min(65535, ny))

    def _send(self, *items: INPUT) -> int:
        arr = (INPUT * len(items))(*items)
        return int(self._user32.SendInput(len(items), arr, ctypes.sizeof(INPUT)))

    def _move_raw(self, x: int, y: int) -> None:
        nx, ny = self._to_abs(x, y)
        inp = INPUT(
            type=INPUT_MOUSE,
            mi=MOUSEINPUT(
                dx=nx,
                dy=ny,
                mouseData=0,
                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                time=0,
                dwExtraInfo=0,
            ),
        )
        self._send(inp)

    def move_to(self, x: int, y: int) -> None:
        if self._last_pos is None:
            self._move_raw(x, y)
            self._last_pos = (x, y)
            return

        sx, sy = self._last_pos
        dist_sq = (x - sx) ** 2 + (y - sy) ** 2
        if dist_sq > 400:
            steps = 3
            for i in range(1, steps):
                t = i / float(steps)
                ix = int(sx + (x - sx) * t + random.randint(-2, 2))
                iy = int(sy + (y - sy) * t + random.randint(-2, 2))
                self._move_raw(ix, iy)
                time.sleep(random.uniform(0.004, 0.007))
        self._move_raw(x, y)
        self._last_pos = (x, y)

    def click(self, x: int, y: int, button: str = "left", jitter: int = 3) -> None:
        if jitter > 0:
            jx = int(x + max(-jitter * 2, min(jitter * 2, random.gauss(0, jitter * 0.5))))
            jy = int(y + max(-jitter * 2, min(jitter * 2, random.gauss(0, jitter * 0.5))))
        else:
            jx, jy = x, y
        self.move_to(jx, jy)
        time.sleep(random.uniform(0.012, 0.028))
        down_flag = MOUSEEVENTF_RIGHTDOWN if button == "right" else MOUSEEVENTF_LEFTDOWN
        up_flag = MOUSEEVENTF_RIGHTUP if button == "right" else MOUSEEVENTF_LEFTUP
        self._send(INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(0, 0, 0, down_flag, 0, 0)))
        time.sleep(max(0.022, min(0.095, random.gauss(0.048, 0.014))))
        self._send(INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(0, 0, 0, up_flag, 0, 0)))

    def _key_event(self, key: str, key_up: bool = False) -> INPUT:
        vk = VK_MAP[key.upper()]
        scan = self._user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)
        flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if key_up else 0)
        return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(0, scan, flags, 0, 0))

    def key_down(self, key: str) -> None:
        self._send(self._key_event(key, False))

    def key_up(self, key: str) -> None:
        self._send(self._key_event(key, True))

    def tap_key(self, key: str, hold: float = 0.055) -> None:
        self._send(self._key_event(key, False))
        dur = max(0.025, min(0.14, random.gauss(hold, 0.015)))
        time.sleep(dur)
        self._send(self._key_event(key, True))

    def combo(self, mod: str, key: str) -> None:
        self._send(self._key_event(mod, False))
        time.sleep(0.04)
        self.tap_key(key, hold=0.05)
        time.sleep(0.03)
        self._send(self._key_event(mod, True))

    def type_ascii(self, text: str, delay: float = 0.035) -> None:
        """Type pure ASCII keywords (e.g. pinyin initials in LoL shop search) via hardware scancodes."""
        for ch in text:
            k = ch.upper()
            if k in VK_MAP:
                self.tap_key(k, hold=0.032)
                time.sleep(delay)

    def attack_move_hold(self, x: int, y: int, jitter: int = 4) -> None:
        """Single clean Attack-Move click (never double-left-clicks minimap to pan camera!)."""
        self.move_to(x, y)
        time.sleep(random.uniform(0.020, 0.038))
        self.key_down("A")
        try:
            time.sleep(random.uniform(0.045, 0.075))
            self.click(x, y, button="left", jitter=jitter)
        finally:
            self.key_up("A")
