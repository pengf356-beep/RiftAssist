"""Unattended watchdog (hang recovery, 6GB VM client OOM guard, debug snapshots, auto-shutdown)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import subprocess
import time
from typing import Callable, Optional

import cv2
import numpy as np

from lcu import LcuClient

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def get_process_memory_mb(pid: int) -> int:
    """Get process working set memory in MB via Win32 K32GetProcessMemoryInfo."""
    handle = ctypes.windll.kernel32.OpenProcess(0x0400 | 0x0010, False, pid)
    if not handle:
        return 0
    try:
        pmc = _PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        if ctypes.windll.kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
            return int(pmc.WorkingSetSize // (1024 * 1024))
        return 0
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def check_client_oom_and_restart(
    lcu: LcuClient,
    limit_mb: int,
    launch_path: str,
    log_fn: Callable[[str], None],
) -> bool:
    """Restart LeagueClientUx.exe between matches if RAM exceeds limit_mb."""
    ep = lcu.connect()
    if not ep or limit_mb <= 0:
        return False
    mem_mb = get_process_memory_mb(ep.pid)
    if mem_mb < limit_mb:
        return False

    if not launch_path or not os.path.isfile(launch_path):
        log_fn(
            f"[防OOM告警] 客户端内存已达 {mem_mb}MB（上限 {limit_mb}MB），但未配置 client_launch_path，为避免国服掉线已跳过自动强杀"
        )
        return False

    log_fn(f"[防OOM] 客户端内存已达 {mem_mb}MB（上限 {limit_mb}MB），局间重启释放内存...")
    subprocess.run(["taskkill", "/F", "/IM", "LeagueClientUx.exe"], capture_output=True, creationflags=_NO_WINDOW)
    subprocess.run(["taskkill", "/F", "/IM", "LeagueClient.exe"], capture_output=True, creationflags=_NO_WINDOW)
    time.sleep(3.0)
    subprocess.Popen([launch_path], cwd=os.path.dirname(launch_path))
    return True


def schedule_vm_shutdown(delay_sec: int = 60, log_fn: Optional[Callable[[str], None]] = None) -> None:
    if log_fn:
        log_fn(f"[自动省电] 已达成目标，虚拟机将在 {delay_sec} 秒后自动关机（可运行 shutdown /a 取消）")
    subprocess.run(["shutdown", "/s", "/t", str(delay_sec)], capture_output=True, creationflags=_NO_WINDOW)


def save_debug_frame(
    frame_bgr: Optional[np.ndarray], tag: str, out_dir: str = "logs/debug"
) -> Optional[str]:
    """Save a compressed JPG snapshot when an anomaly occurs (max 30 files kept)."""
    if frame_bgr is None:
        return None
    try:
        os.makedirs(out_dir, exist_ok=True)
        files = sorted(
            (os.path.join(out_dir, f) for f in os.listdir(out_dir) if f.endswith(".jpg")),
            key=os.path.getmtime,
        )
        for old in files[:-29]:
            try:
                os.remove(old)
            except OSError:
                pass

        ts = time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(out_dir, f"{ts}_{tag}.jpg")
        cv2.imwrite(path, frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 65])
        return path
    except Exception:
        return None


def kill_game_process() -> bool:
    """Force-terminate League of Legends.exe so the client triggers reconnect."""
    try:
        res = subprocess.run(
            ["taskkill", "/F", "/IM", "League of Legends.exe"],
            capture_output=True,
            timeout=5,
            creationflags=_NO_WINDOW,
        )
        return res.returncode == 0
    except Exception:
        return False


class BotWatchdog:
    """Tracks phase durations and recovers from matchmaking or loading hangs."""

    def __init__(
        self,
        matchmaking_timeout: float = 300.0,
        loading_timeout: float = 240.0,
    ) -> None:
        self.matchmaking_timeout = matchmaking_timeout
        self.loading_timeout = loading_timeout
        self._last_phase = ""
        self._phase_since = time.monotonic()
        self.consecutive_load_kills: int = 0
        self.consecutive_failed_matches: int = 0

    def reset_live_ok(self) -> None:
        """Reset loading-hang circuit breaker counters once real 2999 live telemetry arrives."""
        self.consecutive_load_kills = 0
        self.consecutive_failed_matches = 0

    def should_trip_load_breaker(self) -> Optional[str]:
        """Return a non-empty reason if repeated loading hangs risk LeaverBuster AFK penalties."""
        if self.consecutive_load_kills >= 3:
            return f"单局连续 {self.consecutive_load_kills} 次加载卡死（无 2999 实时数据）"
        if self.consecutive_failed_matches >= 2:
            return f"连续 {self.consecutive_failed_matches} 局未能成功载入对局"
        return None

    def reset_phase(self, phase: str) -> None:
        now = time.monotonic()
        if phase != self._last_phase:
            if (
                self._last_phase == "InProgress"
                and phase != "LiveActive"
                and self.consecutive_load_kills > 0
            ):
                self.consecutive_failed_matches += 1
                self.consecutive_load_kills = 0
            self._last_phase = phase
            self._phase_since = now

    def elapsed(self) -> float:
        return time.monotonic() - self._phase_since

    def check_lobby_hang(
        self,
        phase: str,
        lcu: LcuClient,
        difficulty: str,
        log_fn: Callable[[str], None],
    ) -> bool:
        self.reset_phase(phase)
        dur = self.elapsed()

        if phase == "Matchmaking" and dur > self.matchmaking_timeout:
            self._phase_since = time.monotonic()
            log_fn(f"[看门狗] 匹配排队已超过 {int(dur)}s，取消并重新发起匹配")
            lcu.request("DELETE", "/lol-lobby/v2/lobby/matchmaking/search")
            time.sleep(1.5)
            lcu.start_matchmaking()
            return True

        if phase == "InProgress" and dur > self.loading_timeout:
            self._phase_since = time.monotonic()
            self.consecutive_load_kills += 1
            log_fn(
                f"[看门狗] 对局加载疑似卡死（{int(dur)}s 无实时数据，第 {self.consecutive_load_kills} 次），强杀游戏进程触发重连"
            )
            kill_game_process()
            time.sleep(3.0)
            lcu.request("POST", "/lol-gameflow/v1/reconnect")
            return True

        if phase == "Reconnect" and dur > 12.0:
            self._phase_since = time.monotonic()
            log_fn("[看门狗] 检测到断线重连界面，自动点击重新连接")
            lcu.request("POST", "/lol-gameflow/v1/reconnect")
            return True

        if phase in ("PreEndOfGame", "EndOfGame", "WaitingForStats") and dur > 25.0:
            self._phase_since = time.monotonic()
            ok, qid = lcu.force_recreate_lobby(difficulty)
            log_fn(f"[看门狗] 结算界面超时，强制重建人机房间（ok={ok}, queueId={qid}）")
            return True

        return False
