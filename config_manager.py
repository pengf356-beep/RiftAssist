"""External config.json manager (hot-reload), preflight checks, and game.cfg restore."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
import json
import os
import shutil
import sys
from typing import Any, Optional

from local_files import atomic_write_text


def get_app_dir() -> str:
    """Return persistent writable directory next to EXE (frozen) or script."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))

from input_driver import Rect, is_admin
from lcu import LcuClient
from vision import capture_window


@dataclass
class BotConfig:
    difficulty: str = "intro"  # intro | beginner | intermediate
    lane: str = "bot"  # bot | top | mid
    preferred_champions: list[int] = field(
        default_factory=lambda: [18, 51, 21, 22, 222, 115, 110, 99, 25, 63, 1, 17]
    )
    max_games: int = 0  # 0 = unlimited
    target_pass_level: int = 0  # 0 = disabled
    auto_shutdown_on_done: bool = False
    retreat_hp_ratio: float = 0.38
    potion_hp_ratio: float = 0.65
    proactive_buy_gold: int = 1400
    auto_buy: bool = True
    auto_skill: bool = True
    auto_summoners: bool = True
    auto_runes: bool = True
    auto_potion: bool = True
    auto_optimize_game_cfg: bool = True
    ranged_priority: bool = True
    ranged_kiting: bool = True
    enable_human_rest: bool = False
    enable_monitor: bool = True
    client_oom_limit_mb: int = 1500
    client_launch_path: str = ""
    push_channel: str = ""  # pushplus | feishu | wecom | dingtalk
    push_target: str = ""
    web_console_port: int = 8080


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def get_system_free_ram_mb() -> int:
    stat = _MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        return int(stat.ullAvailPhys // (1024 * 1024))
    return -1


def public_config(cfg: BotConfig) -> dict[str, Any]:
    return asdict(cfg)


def merge_config(current: BotConfig, updates: dict[str, Any]) -> BotConfig:
    """Validate a partial update before making any changes to disk or live state."""
    if not isinstance(updates, dict):
        raise ValueError("配置必须是 JSON 对象")
    values = asdict(current)
    defaults = asdict(BotConfig())
    for key, value in updates.items():
        if key not in defaults:
            raise ValueError(f"未知配置字段 {key}")
        default = defaults[key]
        if isinstance(default, float):
            if type(value) not in (int, float) or not 0 <= value <= 1:
                raise ValueError(f"{key} 必须是 0 到 1 之间的数值")
            value = float(value)
        elif type(value) is not type(default):
            raise ValueError(f"{key} 的类型不正确")
        elif type(value) is int and value < 0:
            raise ValueError(f"{key} 不能为负数")
        elif isinstance(value, list):
            if not value or any(type(cid) is not int or cid <= 0 for cid in value):
                raise ValueError(f"{key} 必须是非空的正整数列表")
            value = list(value)
        elif isinstance(value, str) and ("\x00" in value or len(value) > 8192):
            raise ValueError(f"{key} 包含非法字符或过长")
        values[key] = value

    if values["difficulty"] not in ("intro", "beginner", "intermediate"):
        raise ValueError("difficulty 必须为 intro、beginner 或 intermediate")
    if values["lane"] not in ("bot", "mid", "top"):
        raise ValueError("lane 必须为 bot、mid 或 top")
    if not 1 <= values["web_console_port"] <= 65535:
        raise ValueError("web_console_port 必须在 1 到 65535 之间")
    return BotConfig(**values)


def load_config(path: Optional[str] = None) -> BotConfig:
    path = path or os.path.join(get_app_dir(), "config.json")
    if not os.path.isfile(path):
        cfg = BotConfig()
        save_config(cfg, path)
        return cfg
    # A malformed file must not silently enable automatic actions with defaults.
    with open(path, "r", encoding="utf-8-sig") as f:
        raw = json.load(f)
    return merge_config(BotConfig(), raw)


def save_config(cfg: BotConfig, path: Optional[str] = None) -> None:
    path = path or os.path.join(get_app_dir(), "config.json")
    valid = merge_config(BotConfig(), asdict(cfg))
    atomic_write_text(path, json.dumps(asdict(valid), ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def run_preflight_checks(lcu: LcuClient) -> tuple[bool, list[str]]:
    msgs: list[str] = []
    ok = True

    if is_admin():
        msgs.append("[通过] 管理员权限已获取")
    else:
        ok = False
        msgs.append("[失败] 未以管理员身份运行，DirectX 游戏可能拦截键鼠输入")

    free_mb = get_system_free_ram_mb()
    if free_mb >= 1200:
        msgs.append(f"[通过] 虚拟机剩余物理内存充足 ({free_mb} MB)")
    elif free_mb > 0:
        msgs.append(f"[警告] 剩余物理内存偏低 ({free_mb} MB)，建议关闭虚拟机内无关程序")

    frame = capture_window(Rect(0, 0, 640, 360))
    if frame is not None:
        msgs.append("[通过] 屏幕捕获正常（非黑屏，虚拟显示器保活生效）")
    else:
        ok = False
        msgs.append("[失败] 截屏返回黑屏/空帧，请检查虚拟显示器（VDD）或取消最小化")

    ep = lcu.connect()
    if ep:
        msgs.append(f"[通过] LCU 已连接 (PID={ep.pid}, Port={ep.port})")
    else:
        msgs.append("[提示] 暂未检测到 LeagueClientUx.exe，启动后将自动等待登录")

    return ok, msgs


def find_game_cfg_path(client_dir: Optional[str] = None, extra_hint: str = "") -> Optional[str]:
    """Locate LoL Game/Config/game.cfg via LCU client_dir, user hint, or common CN install paths."""
    candidates: list[str] = []
    if client_dir:
        root = os.path.dirname(client_dir.rstrip("\\/"))
        candidates.append(os.path.join(root, "Game", "Config", "game.cfg"))
        candidates.append(os.path.join(client_dir, "Config", "game.cfg"))
    if extra_hint:
        hint_dir = os.path.dirname(extra_hint) if os.path.isfile(extra_hint) else extra_hint
        for base in (hint_dir, os.path.dirname(hint_dir.rstrip("\\/"))):
            if base:
                candidates.append(os.path.join(base, "Game", "Config", "game.cfg"))
                candidates.append(os.path.join(base, "Config", "game.cfg"))
    for drive in ("C:", "D:", "E:", "F:"):
        for rel in (
            r"WeGameApps\英雄联盟\Game\Config\game.cfg",
            r"Program Files\腾讯游戏\英雄联盟\Game\Config\game.cfg",
            r"Program Files (x86)\腾讯游戏\英雄联盟\Game\Config\game.cfg",
            r"英雄联盟\Game\Config\game.cfg",
            r"Riot Games\League of Legends\Config\game.cfg",
        ):
            candidates.append(os.path.join(drive + os.sep, rel))
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


def restore_game_cfg(client_dir: Optional[str], extra_hint: str = "") -> bool:
    cfg_path = find_game_cfg_path(client_dir, extra_hint)
    if not cfg_path:
        return False
    bak_path = cfg_path + ".bot_bak"
    if os.path.isfile(bak_path):
        try:
            shutil.copy2(bak_path, cfg_path)
            return True
        except OSError:
            return False
    return False
