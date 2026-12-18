"""Automatic LoL video/performance/UI/keybind optimizer for low-RAM GPU-P VMs."""

from __future__ import annotations

import configparser
import os
import shutil
from typing import Callable, Optional

from config_manager import find_game_cfg_path
from lcu import LcuClient

GAME_CFG_OVERRIDES: dict[str, dict[str, str]] = {
    "General": {
        "Width": "1280",
        "Height": "720",
        "WindowMode": "2",  # 2 = Borderless (prevents GPU-P black screen)
        "UserSetResolution": "1",
        "ColorblindMode": "0",
        "RelativeTeamColors": "1",
        "EnableAudio": "0",
        "CursorScale": "0.5000",  # Smaller cursor for accurate minimap/target clicks
        "SnapCameraOnRespawn": "1",
        "BindSysKeys": "0",
    },
    "Performance": {
        "CharacterQuality": "0",
        "EnvironmentQuality": "0",
        "EffectsQuality": "0",
        "ShadowQuality": "0",
        "EnableFXAA": "0",
        "WaitForVerticalSync": "0",
        "FrameCapType": "5",  # 60 FPS cap
        "EnableGrassSwaying": "0",
        "HideEyeCandy": "1",
        "CharacterInking": "0",
    },
    "HUD": {
        "MinimapScale": "1.5000",  # Larger minimap (150%) for accurate pathing
        "ShopScale": "1.0000",
        "GlobalScale": "1.0000",
        "CameraLockMode": "0",  # Fixed offset keeps own champion centered
        "MinimapMoveSelf": "1",  # Allow right-click move on minimap
    },
}


def _find_game_cfg(client_dir: Optional[str], extra_hint: str = "") -> Optional[str]:
    return find_game_cfg_path(client_dir, extra_hint)


def _patch_local_game_cfg(cfg_path: str) -> bool:
    bak_path = cfg_path + ".bot_bak"
    if not os.path.exists(bak_path):
        try:
            shutil.copy2(cfg_path, bak_path)
        except OSError:
            pass

    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    try:
        cp.read(cfg_path, encoding="utf-8")
    except Exception:
        cp.read(cfg_path, encoding="gbk", errors="ignore")

    for section, kv in GAME_CFG_OVERRIDES.items():
        if not cp.has_section(section):
            cp.add_section(section)
        for k, v in kv.items():
            cp.set(section, k, v)

    try:
        with open(cfg_path, "w", encoding="utf-8") as f:
            cp.write(f, space_around_delimiters=False)
        return True
    except OSError:
        return False


def _patch_lcu_cloud_settings(lcu: LcuClient) -> bool:
    game_settings_payload = {
        "HUD": {
            "MinimapScale": 1.5,
            "ShopScale": 1.0,
            "GlobalScale": 1.0,
            "CameraLockMode": 0,
            "MinimapMoveSelf": True,
        },
        "General": {
            "ColorblindMode": False,
            "RelativeTeamColors": True,
            "CursorScale": 0.5,
            "SnapCameraOnRespawn": True,
        },
    }
    input_settings_payload = {
        "GameEvents": {
            "evtCastSpell1": "[q]",
            "evtCastSpell2": "[w]",
            "evtCastSpell3": "[e]",
            "evtCastSpell4": "[r]",
            "evtPlayerAttackMove": "[a]",
        }
    }
    r1 = lcu.request("PATCH", "/lol-game-settings/v1/game-settings", game_settings_payload)
    r2 = lcu.request("PATCH", "/lol-game-settings/v1/input-settings", input_settings_payload)
    lcu.request("POST", "/lol-game-settings/v1/save")
    return bool((r1 and r1.ok) or (r2 and r2.ok))


def apply_optimal_settings(
    lcu: LcuClient,
    log_fn: Optional[Callable[[str], None]] = None,
    extra_hint: str = "",
) -> bool:
    """Apply 1280x720 borderless low-spec video config + 100% HUD scale + smart cast."""
    ep = lcu.connect()
    cfg_path = _find_game_cfg(lcu.get_client_dir(), extra_hint)
    local_ok = _patch_local_game_cfg(cfg_path) if cfg_path else False
    cloud_ok = _patch_lcu_cloud_settings(lcu) if ep else False

    if log_fn:
        if local_ok or cloud_ok:
            log_fn(
                f"[画质优化] 已应用 1280x720 无边框低配画质与 100% 缩放"
                f"（本地 game.cfg={'成功' if local_ok else '未找到'}，"
                f"LCU 云端UI/快捷施法={'成功' if cloud_ok else '未连接客户端跳过'}）"
            )
        else:
            log_fn("[警告] 未找到 game.cfg 且客户端未连接，请先登录 LOL 或在进阶设置指定客户端路径")
    return local_ok or cloud_ok
