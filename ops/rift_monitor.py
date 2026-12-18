"""Standalone host-side automated monitor daemon & local Web UI server for RiftAssist.

Runs completely independently on the host machine (zero AI tokens, zero game memory injection).
Talks to:
  - VM Web Console HTTP API (http://<vm_ip>:<web_port>/api/*)
  - VM SSH / LCU (read-only health & match history audit)
  - ops/vm_ctl.ps1 (VM & app lifecycle actions)
  - PushPlus / Feishu / WeCom / DingTalk (anomaly & scheduled audit notifications)
"""

from __future__ import annotations

import argparse
import base64
import collections
import datetime as dt
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

OPS_DIR = os.path.dirname(os.path.abspath(__file__))
if OPS_DIR not in sys.path:
    sys.path.insert(0, OPS_DIR)
from xp_tracker import XPTracker  # noqa: E402
PROJECT_DIR = os.path.dirname(OPS_DIR)
VM_CONFIG_PATH = os.path.join(OPS_DIR, "vm_config.json")
VM_CTL_PATH = os.path.join(OPS_DIR, "vm_ctl.ps1")
SETTINGS_PATH = os.path.join(OPS_DIR, "monitor_settings.json")
UI_HTML_PATH = os.path.join(OPS_DIR, "monitor_ui.html")
DATA_ROOT = os.path.join(OPS_DIR, "monitor_data")

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

IN_MATCH_KEYWORDS = (
    "InProgress",
    "ChampSelect",
    "ReadyCheck",
    "GameStart",
    "Reconnect",
    "对局",
    "选人",
    "读条",
)

CHAMPION_NAMES: dict[int, str] = {
    1: "安妮", 4: "卡牌", 7: "妖姬", 8: "吸血鬼", 9: "稻草人", 10: "凯尔",
    13: "瑞兹", 15: "希维尔", 16: "索拉卡", 17: "提莫", 18: "小炮", 21: "女枪",
    22: "寒冰", 25: "莫甘娜", 26: "基兰", 29: "老鼠", 30: "死歌", 34: "冰鸟",
    37: "琴女", 40: "风女", 42: "飞机", 43: "卡尔玛", 45: "小法", 50: "乌鸦",
    51: "皮城女警", 61: "发条", 63: "火男", 67: "薇恩", 69: "蛇女", 74: "大头",
    81: "伊泽瑞尔", 85: "凯南", 90: "蚂蚱", 96: "大嘴", 99: "光辉", 101: "泽拉斯",
    103: "阿狸", 110: "韦鲁斯", 112: "维克托", 115: "炸弹人", 117: "璐璐",
    119: "德莱文", 127: "冰女", 134: "辛德拉", 136: "龙王", 142: "佐伊",
    143: "婕拉", 145: "卡莎", 147: "萨勒芬妮", 161: "大眼", 163: "岩雀",
    202: "烬", 203: "千珏", 221: "泽丽", 222: "金克丝", 235: "赛娜",
    267: "娜美", 268: "沙皇", 360: "莎弥拉", 429: "滑板鞋", 432: "巴德",
    498: "霞", 518: "妮蔻", 523: "厄斐琉斯", 711: "薇古丝", 888: "烈娜塔",
    901: "斯莫德", 902: "米利欧", 910: "彗",
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "poll_interval_sec": 5,
    "auto_archive_logs": True,
    "stop_schedule_enabled": False,
    "stop_time": "17:55",
    "stop_action": "pause_after_game",  # pause_after_game | pause_now | stop_app | stop_vm_after_pause
    "stop_triggered_date": "",
    "max_games_enabled": False,
    "max_games_count": 5,
    "max_games_baseline": 0,
    "max_games_triggered": False,
    "auto_audit_enabled": True,
    "auto_audit_interval_min": 120,
    "auto_audit_push": False,
    "alert_enabled": True,
    "alert_offline_sec": 120,
    "alert_low_ram_mb": 110,
    "alert_stuck_match_min": 40,
    "alert_on_breaker": True,
    "alert_cooldown_min": 15,
    "auto_recover_app": True,
    "watchdog_freeze_min": 15,
    "auto_claim_pass_rewards": True,
    "push_channel": "",
    "push_target": "",
}


def now_dt() -> dt.datetime:
    return dt.datetime.now()


def now_str() -> str:
    return now_dt().strftime("%Y-%m-%d %H:%M:%S")


def load_vm_config() -> dict[str, Any]:
    if os.path.isfile(VM_CONFIG_PATH):
        with open(VM_CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "vm_ip": "192.168.1.7",
        "web_port": 8080,
        "vm_user": "Administrator",
        "ssh_port": 22,
        "key_path": os.path.expanduser("~/.ssh/rift_vm_ed25519"),
    }


def load_settings() -> dict[str, Any]:
    cfg = dict(DEFAULT_SETTINGS)
    if os.path.isfile(SETTINGS_PATH):
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if k in cfg:
                        cfg[k] = v
        except Exception:
            pass
    return cfg


def save_settings(cfg: dict[str, Any]) -> None:
    os.makedirs(OPS_DIR, exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_PATH)


def is_in_match_phase(phase: str) -> bool:
    return any(k in (phase or "") for k in IN_MATCH_KEYWORDS)


def detect_legacy_watchers() -> list[dict[str, Any]]:
    """Detect any legacy session_watch_v2.py processes running on host."""
    try:
        cmd = (
            "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" | "
            "Where-Object { $_.CommandLine -match 'session_watch' } | "
            "Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
        )
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", cmd],
            capture_output=True,
            timeout=6,
            creationflags=_NO_WINDOW,
        )
        raw = res.stdout.decode("utf-8", errors="ignore").strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        out = []
        for item in data:
            cl = str(item.get("CommandLine") or "")
            m_stop = re.search(r"--stop-time\s+\"?([^\"']+)", cl)
            out.append({
                "pid": int(item.get("ProcessId", 0)),
                "stop_time": m_stop.group(1).strip() if m_stop else "",
                "cmd": cl[:240],
            })
        return out
    except Exception:
        return []


def send_push_notification(channel: str, target: str, title: str, md_body: str) -> tuple[bool, str]:
    """Zero-dependency push sender compatible with PushPlus / Feishu / WeCom / DingTalk."""
    ch = (channel or "").strip().lower()
    tg = (target or "").strip()
    if not ch or not tg:
        return False, "未配置推送渠道或 Token/Webhook"

    try:
        if ch == "pushplus":
            url = "https://www.pushplus.plus/send"
            html = (
                "<div style='font-family:-apple-system,Segoe UI,sans-serif;font-size:14px;line-height:1.6'>"
                + "<br>".join(
                    line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                    for line in md_body.splitlines()
                )
                + "</div>"
            )
            payload = {"token": tg, "title": title, "content": html, "template": "html"}
        elif ch == "feishu":
            url = tg
            payload = {"msg_type": "text", "content": {"text": f"{title}\n\n{md_body}"}}
        elif ch == "wecom":
            url = tg
            payload = {"msg_type": "markdown", "markdown": {"content": f"### {title}\n{md_body}"}}
        elif ch == "dingtalk":
            url = tg
            payload = {"msgtype": "markdown", "markdown": {"title": title, "text": f"### {title}\n{md_body}"}}
        else:
            return False, f"不支持的推送渠道: {ch}"

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            try:
                j = json.loads(raw)
                if ch == "pushplus":
                    return j.get("code") == 200, f"code={j.get('code')} msg={j.get('msg', '')}"
                if ch == "feishu":
                    code = j.get("code", j.get("StatusCode", 0))
                    return code == 0, f"code={code} msg={j.get('msg', j.get('StatusMessage', ''))}"
                if ch in ("wecom", "dingtalk"):
                    return j.get("errcode", 0) == 0, f"errcode={j.get('errcode')} errmsg={j.get('errmsg', '')}"
            except Exception:
                pass
            return 200 <= resp.status < 300, f"HTTP {resp.status}"
    except Exception as exc:
        return False, f"推送失败 ({type(exc).__name__})"


class RiftMonitorDaemon:
    """Background monitor, archiver, scheduler, watchdog, and SSH+LCU auditor."""

    def __init__(self) -> None:
        self.vm_cfg = load_vm_config()
        self.settings = load_settings()
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self.started_at = now_str()
        self.online = False
        self.last_poll_at = ""
        self.last_error = ""
        self.status: dict[str, Any] = {}
        self.vm_push_channel = ""
        self.vm_push_target = ""

        self.offline_since: float | None = None
        self.low_ram_streak = 0
        self.in_progress_since: float | None = None
        self.last_phase = ""
        self.last_games_done = -1
        self.last_in_game_info = ""
        self.last_activity_mono: float = time.monotonic()
        self._recover_running = False
        self.pending_report_at: float | None = None
        self.last_report_text = ""

        self.seen_log_tail: collections.deque[str] = collections.deque(maxlen=400)
        self.recent_logs: collections.deque[str] = collections.deque(maxlen=500)
        self.events: collections.deque[dict[str, str]] = collections.deque(maxlen=200)
        self.alerts: list[dict[str, Any]] = []
        self._alert_last_sent: dict[str, float] = {}
        self._recover_timestamps: list[float] = []
        self._post_stop_paused_since: float | None = None
        self._post_stop_pending_action = ""
        self._last_auto_audit_mono = 0.0
        self._last_legacy_check_mono = 0.0
        self.legacy_watchers: list[dict[str, Any]] = []

        self.log_counters: dict[str, int] = {
            "elixir_used": 0,
            "base_defense": 0,
            "shop_buy_ok": 0,
            "shop_full": 0,
            "shop_stuck": 0,
            "watchdog": 0,
            "breaker": 0,
            "warnings": 0,
        }

        self.audit_running = False
        self.last_audit: dict[str, Any] | None = None
        self.vm_cmd_running = False
        self.vm_cmd_history: collections.deque[dict[str, Any]] = collections.deque(maxlen=30)
        self.xp_tracker = XPTracker(
            DATA_ROOT,
            self.vm_cfg,
            CHAMPION_NAMES,
            event_cb=self.add_event,
            auto_claim_cb=lambda: bool(self.settings.get("auto_claim_pass_rewards", True)),
        )

        self._bootstrap_today_counters()

    @property
    def base_url(self) -> str:
        return f"http://{self.vm_cfg.get('vm_ip', '192.168.1.7')}:{self.vm_cfg.get('web_port', 8080)}"

    def _today_dir(self) -> str:
        d = os.path.join(DATA_ROOT, now_dt().strftime("%Y-%m-%d"))
        os.makedirs(os.path.join(d, "match_reports"), exist_ok=True)
        return d

    def _bootstrap_today_counters(self) -> None:
        log_path = os.path.join(self._today_dir(), "engine_logs.txt")
        if os.path.isfile(log_path):
            try:
                tail = collections.deque(maxlen=200)
                with open(log_path, "r", encoding="utf-8", errors="ignore") as stream:
                    for line in stream:
                        self._count_log_line(line)
                        tail.append(line.rstrip("\r\n"))
                self.recent_logs.extend(tail)
            except Exception:
                pass

    def _count_log_line(self, ln: str) -> None:
        if "[自动吃药]" in ln:
            self.log_counters["elixir_used"] += 1
        if "[回防告急]" in ln or "基地受袭" in ln:
            self.log_counters["base_defense"] += 1
        if "[推荐买装] 已购入" in ln:
            self.log_counters["shop_buy_ok"] += 1
        if "[买装毕业]" in ln:
            self.log_counters["shop_full"] += 1
        if "检测到商店面板保持打开" in ln:
            self.log_counters["shop_stuck"] += 1
        if "看门狗" in ln or "僵死" in ln or "加载超时" in ln:
            self.log_counters["watchdog"] += 1
        is_banner = "引擎 v" in ln and "已启动（" in ln
        if not is_banner and ("熔断" in ln or "自动暂停（" in ln):
            self.log_counters["breaker"] += 1
        if not is_banner and any(k in ln for k in ("[警告]", "[异常]", "[防卡死]", "创建人机房间失败", "LCU")):
            self.log_counters["warnings"] += 1

    def add_event(self, level: str, msg: str) -> None:
        ts = now_str()
        with self._lock:
            self.events.append({"ts": ts, "level": level, "msg": msg})
        if self.settings.get("auto_archive_logs", True):
            try:
                ev_path = os.path.join(self._today_dir(), "events.log")
                with open(ev_path, "a", encoding="utf-8") as f:
                    f.write(f"[{ts}] [{level}] {msg}\n")
            except Exception:
                pass

    def _effective_push(self) -> tuple[str, str]:
        ch = str(self.settings.get("push_channel") or "").strip() or self.vm_push_channel
        tg = str(self.settings.get("push_target") or "").strip() or self.vm_push_target
        return ch, tg

    def raise_alert(self, key: str, level: str, title: str, detail: str, push: bool = True) -> None:
        mono = time.monotonic()
        cooldown = max(1, int(self.settings.get("alert_cooldown_min", 15))) * 60
        with self._lock:
            existing = next((a for a in self.alerts if a["key"] == key), None)
            if existing:
                existing["ts"] = now_str()
                existing["level"] = level
                existing["detail"] = detail
            else:
                self.alerts.insert(0, {
                    "key": key,
                    "level": level,
                    "title": title,
                    "detail": detail,
                    "ts": now_str(),
                })
                self.alerts = self.alerts[:20]

            last_sent = self._alert_last_sent.get(key, 0.0)
            should_push = push and bool(self.settings.get("alert_enabled", True)) and (mono - last_sent >= cooldown)
            if should_push:
                self._alert_last_sent[key] = mono

        self.add_event(level, f"{title}: {detail}")
        if should_push:
            ch, tg = self._effective_push()
            if ch and tg:
                threading.Thread(
                    target=self._push_async,
                    args=(ch, tg, f"[Rift监控告警] {title}", f"时间：{now_str()}\n状态：{detail}"),
                    daemon=True,
                ).start()

    def _push_async(self, ch: str, tg: str, title: str, body: str) -> None:
        ok, info = send_push_notification(ch, tg, title, body)
        self.add_event("INFO" if ok else "WARN", f"推送({ch}) {'成功' if ok else '失败'}: {info}")

    def clear_alert(self, key: str = "") -> None:
        with self._lock:
            if not key:
                self.alerts.clear()
            else:
                self.alerts = [a for a in self.alerts if a["key"] != key]

    def vm_get(self, path: str, timeout: float = 4.5) -> bytes | None:
        try:
            req = urllib.request.Request(f"{self.base_url}{path}", method="GET")
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                if resp.status == 200:
                    return resp.read()
        except Exception as exc:
            self.last_error = str(exc)
        return None

    def vm_get_json(self, path: str, timeout: float = 4.5) -> Any:
        raw = self.vm_get(path, timeout=timeout)
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8", errors="ignore"))
        except Exception:
            return None

    def vm_post_json(self, path: str, payload: dict[str, Any], timeout: float = 8.0) -> tuple[bool, Any]:
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                f"{self.base_url}{path}",
                data=data,
                headers={"Content-Type": "application/json; charset=utf-8"},
                method="POST",
            )
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="ignore")
                try:
                    return True, json.loads(raw)
                except Exception:
                    return True, {"raw": raw}
        except Exception as exc:
            return False, {"error": str(exc)}

    def idempotent_control(self, mode: str) -> tuple[bool, str]:
        """Idempotent wrappers around VM /api/control toggles."""
        st = self.vm_get_json("/api/status", timeout=4.0)
        if not isinstance(st, dict):
            return False, "虚拟机 Web 控制台离线，无法发送指令"
        paused = bool(st.get("paused", False))
        pause_after = bool(st.get("pause_after_game", False))

        if mode == "arm_pause_after_game":
            if paused:
                return True, "当前已处于暂停状态"
            if pause_after:
                return True, "已处于“打完本局暂停”预约状态（未重复切换）"
            ok, res = self.vm_post_json("/api/control", {"action": "toggle_pause_after_game"})
            return ok, str(res.get("message") if isinstance(res, dict) else res)
        if mode == "cancel_pause_after_game":
            if not pause_after:
                return True, "当前未预约完局暂停"
            ok, res = self.vm_post_json("/api/control", {"action": "toggle_pause_after_game"})
            return ok, str(res.get("message") if isinstance(res, dict) else res)
        if mode == "pause_now":
            if paused:
                return True, "当前已处于暂停状态"
            ok, res = self.vm_post_json("/api/control", {"action": "toggle_pause"})
            return ok, str(res.get("message") if isinstance(res, dict) else res)
        if mode == "resume_now":
            if not paused:
                return True, "当前已在运行中"
            ok, res = self.vm_post_json("/api/control", {"action": "toggle_pause"})
            return ok, str(res.get("message") if isinstance(res, dict) else res)

        ok, res = self.vm_post_json("/api/control", {"action": mode})
        msg = res.get("message") if isinstance(res, dict) else str(res)
        return ok, str(msg or "已执行")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.add_event("INFO", f"宿主机监控守护进程启动，目标 {self.base_url}")
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _sync_vm_push_config(self) -> None:
        cfg = self.vm_get_json("/api/config", timeout=4.0)
        if isinstance(cfg, dict):
            self.vm_push_channel = str(cfg.get("push_channel") or "").strip()
            self.vm_push_target = str(cfg.get("push_target") or "").strip()

    def _loop(self) -> None:
        self._sync_vm_push_config()
        threading.Thread(target=self.xp_tracker.capture_baseline, args=("monitor_start",), daemon=True).start()
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception as exc:
                self.add_event("WARN", f"轮询异常: {exc}")
            interval = max(2, int(self.settings.get("poll_interval_sec", 5)))
            self._stop_event.wait(interval)

    def _tick(self) -> None:
        mono = time.monotonic()
        if mono - self._last_legacy_check_mono >= 30.0:
            self._last_legacy_check_mono = mono
            self.legacy_watchers = detect_legacy_watchers()

        st = self.vm_get_json("/api/status", timeout=4.5)
        self.last_poll_at = now_str()

        if not isinstance(st, dict):
            self.online = False
            if self.offline_since is None:
                self.offline_since = mono
                self.add_event("WARN", f"VM Web 控制台失联 ({self.base_url})")
            offline_dur = mono - self.offline_since
            thresh = max(30, int(self.settings.get("alert_offline_sec", 120)))
            if offline_dur >= thresh:
                self.raise_alert(
                    "vm_offline",
                    "ERROR",
                    "挂机控制台失联",
                    f"已连续离线 {int(offline_dur)} 秒（{self.base_url}）",
                )
                if self.settings.get("auto_recover_app", True) and offline_dur >= max(180, thresh):
                    self._try_auto_recover(mono, reason="offline")
            return

        # Online
        if not self.online:
            self.online = True
            self.last_error = ""
            self.last_activity_mono = mono
            if self.offline_since is not None:
                dur = int(mono - self.offline_since)
                self.add_event("INFO", f"VM 控制台恢复连接（离线 {dur} 秒）")
                self.offline_since = None
                self.clear_alert("vm_offline")
            if not self.vm_push_target:
                self._sync_vm_push_config()

        phase = str(st.get("phase", ""))
        paused = bool(st.get("paused", False))
        pause_after = bool(st.get("pause_after_game", False))
        running = bool(st.get("running", True))
        games_done = int(st.get("games_done", 0))
        free_ram = int(st.get("free_ram_mb", -1) or -1)
        in_game_info = str(st.get("in_game_info", "-"))

        with self._lock:
            self.status = st

        # Archive status timeline
        if self.settings.get("auto_archive_logs", True):
            if phase != self.last_phase or games_done != self.last_games_done:
                try:
                    tp = os.path.join(self._today_dir(), "status_timeline.jsonl")
                    rec = {"ts": self.last_poll_at, **st}
                    with open(tp, "a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                except Exception:
                    pass

        # Track match transitions
        if "InProgress" in phase and "InProgress" not in self.last_phase:
            self.in_progress_since = mono
            self.add_event("INFO", f"进入对局（累计 {games_done} 局，剩余内存 {free_ram}MB）")
            self.xp_tracker.on_match_start_async()
        elif "InProgress" in self.last_phase and "InProgress" not in phase:
            self.in_progress_since = None
            self.pending_report_at = mono + 12.0
            self.clear_alert("match_stuck")
            self.add_event("INFO", f"对局结束 -> {phase}（累计 {games_done} 局）")
            self.xp_tracker.on_match_end_async(games_done)

        if self.last_games_done >= 0 and games_done > self.last_games_done:
            self.pending_report_at = mono + 10.0
            self.add_event("INFO", f"完成局数 +1：{self.last_games_done} -> {games_done}")
            self.xp_tracker.on_match_end_async(games_done)

        # Track live activity to detect engine/UI deadlocks without false positives during active matches
        if paused or not running:
            self.last_activity_mono = mono
            self.clear_alert("engine_frozen")
        elif (
            phase != self.last_phase
            or games_done != self.last_games_done
            or (in_game_info and in_game_info != "-" and in_game_info != self.last_in_game_info)
        ):
            self.last_activity_mono = mono
            self.clear_alert("engine_frozen")

        self.last_phase = phase
        self.last_games_done = games_done
        self.last_in_game_info = in_game_info

        # Low RAM check
        ram_limit = int(self.settings.get("alert_low_ram_mb", 110))
        if 0 < free_ram < ram_limit:
            self.low_ram_streak += 1
            if self.low_ram_streak >= 3:
                self.raise_alert(
                    "low_ram",
                    "WARN",
                    "虚拟机内存偏低",
                    f"当前剩余物理内存仅 {free_ram} MB（阈值 {ram_limit} MB），局内状态：{in_game_info}",
                )
        else:
            if self.low_ram_streak >= 3:
                self.clear_alert("low_ram")
            self.low_ram_streak = 0

        # Match stuck check
        stuck_min = int(self.settings.get("alert_stuck_match_min", 40))
        if self.in_progress_since is not None and stuck_min > 0:
            dur_min = (mono - self.in_progress_since) / 60.0
            if dur_min >= stuck_min:
                self.raise_alert(
                    "match_stuck",
                    "WARN",
                    "单局超时疑似卡局",
                    f"已处于 InProgress {dur_min:.1f} 分钟（阈值 {stuck_min} 分钟），当前：{in_game_info}",
                )

        # Pull logs & action trace
        if self._poll_logs():
            self.last_activity_mono = mono
            self.clear_alert("engine_frozen")

        # Watchdog: detect active engine freeze (HTTP 200 OK but zero log/phase/in_game_info progress)
        freeze_min = int(self.settings.get("watchdog_freeze_min", 15) or 0)
        if running and not paused and freeze_min > 0:
            idle_sec = mono - self.last_activity_mono
            if idle_sec >= freeze_min * 60:
                self.raise_alert(
                    "engine_frozen",
                    "ERROR",
                    "挂机引擎疑似僵死",
                    f"已连续 {idle_sec / 60:.1f} 分钟无新日志与状态变化（阶段：{phase}，阈值 {freeze_min} 分钟）",
                )
                if self.settings.get("auto_recover_app", True):
                    self._try_auto_recover(mono, reason="frozen")

        # Archive latest match report when pending
        if self.pending_report_at is not None and mono >= self.pending_report_at:
            self.pending_report_at = None
            self._archive_latest_report(games_done)

        # Evaluate scheduled stop & max games rules
        self._check_schedules(phase, paused, pause_after, running, games_done, mono)

        # Periodic auto-audit
        if self.settings.get("auto_audit_enabled", True):
            iv_sec = max(15, int(self.settings.get("auto_audit_interval_min", 120))) * 60
            if self._last_auto_audit_mono == 0.0:
                self._last_auto_audit_mono = mono
            elif mono - self._last_auto_audit_mono >= iv_sec and not self.audit_running:
                self._last_auto_audit_mono = mono
                self.trigger_audit(push_result=bool(self.settings.get("auto_audit_push", False)), reason="定时自动体检")

    def _poll_logs(self) -> bool:
        lg = self.vm_get_json("/api/logs", timeout=4.0)
        if not isinstance(lg, dict):
            return False
        raw_logs = lg.get("logs") or []
        if not raw_logs:
            return False
        start_idx = 0
        if self.seen_log_tail:
            tail_list = list(self.seen_log_tail)
            max_k = min(len(tail_list), len(raw_logs))
            matched = 0
            for k in range(max_k, 0, -1):
                if tail_list[-k:] == raw_logs[:k]:
                    matched = k
                    break
            if matched > 0:
                start_idx = matched
            else:
                raw_logs = [x for x in raw_logs if x not in self.seen_log_tail]
        new_lines = raw_logs[start_idx:]
        if not new_lines:
            return False

        prefix = now_dt().strftime("%m-%d")
        archive = self.settings.get("auto_archive_logs", True)
        f_handle = None
        if archive:
            try:
                f_handle = open(os.path.join(self._today_dir(), "engine_logs.txt"), "a", encoding="utf-8")
            except Exception:
                f_handle = None
        try:
            for ln in new_lines:
                self.seen_log_tail.append(ln)
                full_ln = f"{prefix} {ln}"
                with self._lock:
                    self.recent_logs.append(full_ln)
                self._count_log_line(full_ln)
                if f_handle:
                    f_handle.write(full_ln + "\n")
                if self.settings.get("alert_on_breaker", True) and not ("引擎 v" in ln and "已启动（" in ln):
                    if "熔断" in ln or "自动暂停（" in ln:
                        self.raise_alert("breaker", "ERROR", "引擎触发熔断自动暂停", ln)
                    elif "连续" in ln and ("失败" in ln or "无响应" in ln):
                        self.raise_alert("lcu_fail", "WARN", "LCU / 建房连续异常", ln)
        finally:
            if f_handle:
                f_handle.close()
        return True

    def _archive_latest_report(self, games_done: int) -> None:
        raw = self.vm_get("/api/monitor/latest", timeout=5.0)
        if not raw:
            return
        text = raw.decode("utf-8", errors="ignore")
        if "暂无已完成对局" in text or text == self.last_report_text:
            return
        self.last_report_text = text
        if self.settings.get("auto_archive_logs", True):
            fn = f"match_{games_done:03d}_{now_dt().strftime('%H%M%S')}.md"
            fp = os.path.join(self._today_dir(), "match_reports", fn)
            try:
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(text)
                self.add_event("INFO", f"已归档单局报告: {fn}")
            except Exception:
                pass

    def _check_schedules(
        self, phase: str, paused: bool, pause_after: bool, running: bool, games_done: int, mono: float
    ) -> None:
        today_key = now_dt().strftime("%Y-%m-%d")

        # 1. Time-based stop schedule
        if self.settings.get("stop_schedule_enabled", False):
            t_str = str(self.settings.get("stop_time") or "").strip()
            triggered_date = str(self.settings.get("stop_triggered_date") or "")
            m = re.match(r"^(\d{1,2}):(\d{2})$", t_str)
            if m and triggered_date != today_key:
                now = now_dt()
                target = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
                if now >= target:
                    self._fire_stop_policy("定时停机", f"到达设定时间 {t_str}", phase, paused, pause_after, running)
                    self.settings["stop_triggered_date"] = today_key
                    save_settings(self.settings)

        # 2. Match-count based stop schedule
        if self.settings.get("max_games_enabled", False) and not self.settings.get("max_games_triggered", False):
            target_n = int(self.settings.get("max_games_baseline", 0)) + max(1, int(self.settings.get("max_games_count", 5)))
            if games_done >= target_n:
                self._fire_stop_policy(
                    "局数达标停机",
                    f"已完成 {games_done} 局（达到目标 {target_n} 局）",
                    phase,
                    paused,
                    pause_after,
                    running,
                )
                self.settings["max_games_triggered"] = True
                save_settings(self.settings)

        # 3. Post-pause cascade (stop_app / stop_vm_after_pause)
        if self._post_stop_pending_action and (paused or not running):
            if self._post_stop_paused_since is None:
                self._post_stop_paused_since = mono
                self.add_event("INFO", f"已确认挂机停止，15 秒后执行后续动作：{self._post_stop_pending_action}")
            elif mono - self._post_stop_paused_since >= 15.0:
                act = self._post_stop_pending_action
                self._post_stop_pending_action = ""
                self._post_stop_paused_since = None
                self.trigger_audit(push_result=True, reason="停机前终局体检")
                if act == "stop_app":
                    self.run_vm_action("stop-app")
                elif act == "stop_vm_after_pause":
                    self.run_vm_action("stop")

    def _fire_stop_policy(
        self, kind: str, reason: str, phase: str, paused: bool, pause_after: bool, running: bool
    ) -> None:
        action = str(self.settings.get("stop_action") or "pause_after_game")
        self.add_event("WARN", f"触发[{kind}]（{reason}），执行策略={action}，当前阶段={phase}")
        if paused or not running:
            msg = f"{kind}触发，但引擎已处于暂停/停止状态"
        elif action == "pause_now":
            _, msg = self.idempotent_control("pause_now")
        elif is_in_match_phase(phase):
            _, msg = self.idempotent_control("arm_pause_after_game")
            if action in ("stop_app", "stop_vm_after_pause"):
                self._post_stop_pending_action = action
                self._post_stop_paused_since = None
        else:
            _, msg = self.idempotent_control("pause_now")
            if action in ("stop_app", "stop_vm_after_pause"):
                self._post_stop_pending_action = action
                self._post_stop_paused_since = None

        self.add_event("INFO", f"[{kind}] 指令回执：{msg}")
        ch, tg = self._effective_push()
        if ch and tg:
            threading.Thread(
                target=self._push_async,
                args=(ch, tg, f"[Rift监控] {kind}已触发", f"原因：{reason}\n策略：{action}\n阶段：{phase}\n回执：{msg}"),
                daemon=True,
            ).start()

    def _try_auto_recover(self, mono: float, reason: str = "offline") -> bool:
        """Pure-Python host watchdog recovery (0 AI tokens, never kills League of Legends.exe)."""
        with self._lock:
            if self._recover_running or self.vm_cmd_running:
                return False
            # Rate limit: max 2 recoveries per rolling hour & min 5 min gap between attempts
            self._recover_timestamps = [t for t in self._recover_timestamps if mono - t < 3600]
            if len(self._recover_timestamps) >= 2:
                return False
            if self._recover_timestamps and (mono - self._recover_timestamps[-1] < 300):
                return False
            self._recover_timestamps.append(mono)
            self._recover_running = True

        threading.Thread(
            target=self._auto_recover_worker,
            args=(reason,),
            daemon=True,
        ).start()
        return True

    def _run_vm_ctl_sync(self, action: str, auto_start: bool = False, timeout: int = 120) -> tuple[bool, str]:
        ts = now_str()
        cmd = [
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", VM_CTL_PATH,
            "-ConfigPath", VM_CONFIG_PATH,
            "-Action", action,
        ]
        if auto_start:
            cmd.append("-AutoStart")
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)
            out = (p.stdout.decode("utf-8", "replace") + "\n" + p.stderr.decode("gbk", "replace")).strip()
            ok = p.returncode == 0
        except Exception as exc:
            out = str(exc)
            ok = False
        with self._lock:
            self.vm_cmd_history.appendleft({
                "ts": ts,
                "action": f"watchdog:{action}",
                "ok": ok,
                "output": out[-3000:],
            })
        return ok, out

    def _auto_recover_worker(self, reason: str) -> None:
        label = "引擎僵死" if reason == "frozen" else "控制台失联"
        try:
            self.add_event("WARN", f"[看门狗] 检测到{label}，开始 SSH 预检...")
            # 1. Verify VM SSH reachability & LeagueClient presence before touching RiftAssist
            rc, out, err = self._ssh_ps(
                "$lc=@(Get-Process LeagueClient,LeagueClientUx -EA SilentlyContinue).Count; "
                "$ra=@(Get-Process RiftAssist -EA SilentlyContinue).Count; "
                "$gm=@(Get-Process 'League of Legends' -EA SilentlyContinue).Count; "
                "@{lc=$lc;ra=$ra;gm=$gm} | ConvertTo-Json -Compress",
                timeout=18,
            )
            if rc != 0 or not out.strip():
                self.add_event("WARN", f"[看门狗] SSH 预检失败（虚拟机可能关机或换 IP），跳过自动拉起: {(err or out).strip()[:160]}")
                return

            probe = json.loads(out.strip().splitlines()[-1])
            lc_cnt = int(probe.get("lc", 0) or 0)
            ra_cnt = int(probe.get("ra", 0) or 0)
            gm_cnt = int(probe.get("gm", 0) or 0)
            self.add_event("INFO", f"[看门狗] 预检结果：LeagueClient={lc_cnt}, RiftAssist={ra_cnt}, Game={gm_cnt}")

            if lc_cnt == 0:
                self.raise_alert(
                    "lol_client_missing",
                    "ERROR",
                    "LOL 客户端未运行",
                    "看门狗检测到虚拟机内无 LeagueClient 进程，已跳过自动拉起 RiftAssist",
                )
                return
            self.clear_alert("lol_client_missing")

            # 2. Final safety double-check for frozen reason (respect manual pause)
            if reason == "frozen":
                st_now = self.vm_get_json("/api/status", timeout=4.0)
                if isinstance(st_now, dict) and (st_now.get("paused") or not st_now.get("running", True)):
                    self.add_event("INFO", "[看门狗] 复检发现引擎已暂停/停止，取消自动重启")
                    return

            # 3. Stop only RiftAssist.exe if still alive (NEVER touch League of Legends.exe or LeagueClient)
            if ra_cnt > 0 or reason == "frozen":
                self.add_event("WARN", f"[看门狗] 执行安全重启 RiftAssist（仅停脚本进程，不中断局内游戏进程）...")
                ok_stop, out_stop = self._run_vm_ctl_sync("stop-app", auto_start=False, timeout=45)
                if not ok_stop:
                    self.add_event("WARN", f"[看门狗] stop-app 返回异常（继续尝试拉起）: {out_stop[:160]}")
                time.sleep(2.5)

            # 4. Relaunch RiftAssist in Session 1 with --autostart
            ok_start, out_start = self._run_vm_ctl_sync("start-app", auto_start=True, timeout=45)
            if not ok_start:
                self.add_event("ERROR", f"[看门狗] start-app 失败: {out_start[:200]}")
                return

            # 5. Wait up to 24s for Web Console to come back online
            recovered = False
            for _ in range(12):
                time.sleep(2.0)
                st_after = self.vm_get_json("/api/status", timeout=3.0)
                if isinstance(st_after, dict) and st_after.get("running", False):
                    recovered = True
                    self.last_activity_mono = time.monotonic()
                    self.offline_since = None
                    self.clear_alert("vm_offline")
                    self.clear_alert("engine_frozen")
                    self.add_event(
                        "INFO",
                        f"[看门狗] 自动恢复成功！当前阶段={st_after.get('phase', '-')}, "
                        f"LCU={st_after.get('lcu_connected')}, free_ram={st_after.get('free_ram_mb')}MB",
                    )
                    break

            if not recovered:
                self.add_event("ERROR", "[看门狗] 已执行 start-app，但 24 秒内未能连上 Web 控制台，等待下次巡检")
        except Exception as exc:
            self.add_event("ERROR", f"[看门狗] 自动恢复执行异常: {exc}")
        finally:
            with self._lock:
                self._recover_running = False

    # ---------------- SSH & Deep Audit ----------------

    def _ssh_ps(self, ps_code: str, timeout: int = 25) -> tuple[int, str, str]:
        key = self.vm_cfg.get("key_path", os.path.expanduser("~/.ssh/rift_vm_ed25519"))
        user = self.vm_cfg.get("vm_user", "Administrator")
        ip = self.vm_cfg.get("vm_ip", "192.168.1.7")
        port = str(self.vm_cfg.get("ssh_port", 22))
        enc = base64.b64encode(ps_code.encode("utf-16le")).decode("ascii")
        p = subprocess.run(
            [
                "ssh.exe", "-i", key, "-p", port,
                "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=8",
                f"{user}@{ip}",
                f"powershell -NoProfile -EncodedCommand {enc}",
            ],
            capture_output=True,
            timeout=timeout,
            creationflags=_NO_WINDOW,
        )
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("gbk", "replace")

    def trigger_audit(self, push_result: bool = False, reason: str = "手动体检", since_hours: int = 0) -> bool:
        with self._lock:
            if self.audit_running:
                return False
            self.audit_running = True
        threading.Thread(
            target=self._run_audit_worker,
            args=(push_result, reason, since_hours),
            daemon=True,
        ).start()
        return True

    def _run_audit_worker(self, push_result: bool, reason: str, since_hours: int) -> None:
        try:
            res = self._perform_deep_audit(reason, since_hours)
            with self._lock:
                self.last_audit = res
            self.add_event("INFO", f"深度体检完成（{reason}）：{res['verdict']} | {res['headline']}")
            if push_result:
                ch, tg = self._effective_push()
                if ch and tg:
                    send_push_notification(ch, tg, f"[Rift体检] {res['verdict']}", res["markdown"][:2800])
        except Exception as exc:
            self.add_event("ERROR", f"深度体检失败: {exc}")
        finally:
            with self._lock:
                self.audit_running = False

    def _perform_deep_audit(self, reason: str, since_hours: int) -> dict[str, Any]:
        ts_now = now_str()
        live_st = self.vm_get_json("/api/status", timeout=4.0) or {}

        # 1. VM Health via SSH
        vm_health: dict[str, Any] = {"ssh_ok": False, "free_ram_mb": -1, "free_disk_gb": -1, "rift_count": 0, "procs": []}
        try:
            rc, out, err = self._ssh_ps(
                "$os=Get-CimInstance Win32_OperatingSystem; "
                "$freeMB=[math]::Round($os.FreePhysicalMemory/1024); "
                "$disk=[math]::Round((Get-PSDrive C).Free/1GB,2); "
                "$rp=@(Get-Process RiftAssist -EA SilentlyContinue); "
                "$lol=@(Get-Process LeagueClient,LeagueClientUx,'League of Legends',wegame,RiftAssist -EA SilentlyContinue | "
                "Select-Object ProcessName,Id,@{N='MB';E={[math]::Round($_.WorkingSet64/1MB,1)}},@{N='CPU_S';E={[math]::Round($_.CPU,1)}}); "
                "$ux=Get-CimInstance Win32_Process -Filter \"Name='LeagueClientUx.exe'\"; "
                "$lport=''; $ltok=''; "
                "if ($ux -and $ux.CommandLine -match '--app-port=(\\d+)') { $lport=$Matches[1] }; "
                "if ($ux -and $ux.CommandLine -match '--remoting-auth-token=([^\\s\"]+)') { $ltok=$Matches[1] }; "
                "@{free_ram_mb=$freeMB;free_disk_gb=$disk;rift_count=$rp.Count;procs=$lol;lcu_port=$lport;lcu_tok=$ltok} | ConvertTo-Json -Depth 4 -Compress"
            )
            if rc == 0 and out.strip():
                j = json.loads(out.strip().splitlines()[-1])
                vm_health["ssh_ok"] = True
                vm_health["free_ram_mb"] = j.get("free_ram_mb", -1)
                vm_health["free_disk_gb"] = j.get("free_disk_gb", -1)
                vm_health["rift_count"] = j.get("rift_count", 0)
                procs = j.get("procs") or []
                if isinstance(procs, dict):
                    procs = [procs]
                vm_health["procs"] = procs
                lcu_port = str(j.get("lcu_port") or "")
                lcu_tok = str(j.get("lcu_tok") or "")
            else:
                vm_health["error"] = (err or out).strip()[:200]
                lcu_port = lcu_tok = ""
        except Exception as exc:
            vm_health["error"] = str(exc)
            lcu_port = lcu_tok = ""

        # 2. LCU Match History via SSH
        summoner: dict[str, Any] = {}
        matches: list[dict[str, Any]] = []
        if lcu_port and lcu_tok:
            key = self.vm_cfg.get("key_path", os.path.expanduser("~/.ssh/rift_vm_ed25519"))
            user = self.vm_cfg.get("vm_user", "Administrator")
            ip = self.vm_cfg.get("vm_ip", "192.168.1.7")
            ssh_port = str(self.vm_cfg.get("ssh_port", 22))
            auth = base64.b64encode(f"riot:{lcu_tok}".encode()).decode()

            def lcu_get(ep: str) -> Any:
                p = subprocess.run(
                    [
                        "ssh.exe", "-i", key, "-p", ssh_port,
                        "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                        f"{user}@{ip}",
                        f'curl.exe --noproxy * --ssl-no-revoke --max-time 6 -sk -H "Authorization: Basic {auth}" "https://127.0.0.1:{lcu_port}{ep}"',
                    ],
                    capture_output=True,
                    timeout=14,
                    creationflags=_NO_WINDOW,
                )
                try:
                    return json.loads(p.stdout.decode("utf-8", "replace").strip())
                except Exception:
                    return None

            me = lcu_get("/lol-summoner/v1/current-summoner") or {}
            puuid = str(me.get("puuid") or "")
            summoner = {
                "name": me.get("gameName") or me.get("displayName") or "",
                "level": me.get("summonerLevel", 0),
                "xp_pct": me.get("percentCompleteForNextLevel", 0),
            }
            if puuid:
                hist = lcu_get(f"/lol-match-history/v1/products/lol/{puuid}/matches?begIndex=0&endIndex=24") or {}
                games = (hist.get("games") or {}).get("games") or []
                if since_hours > 0:
                    cutoff_ms = int((now_dt() - dt.timedelta(hours=since_hours)).timestamp() * 1000)
                else:
                    cutoff_ms = int(now_dt().replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
                today_games = [g for g in games if int(g.get("gameCreation", 0)) >= cutoff_ms]
                today_games.sort(key=lambda g: int(g.get("gameCreation", 0)))

                for idx, g in enumerate(today_games, 1):
                    gid = g.get("gameId")
                    det = lcu_get(f"/lol-match-history/v1/games/{gid}") or g
                    created = dt.datetime.fromtimestamp(int(det.get("gameCreation", 0)) / 1000).strftime("%H:%M")
                    dur_s = int(det.get("gameDuration", 0))
                    parts = det.get("participants") or []
                    pids = det.get("participantIdentities") or []
                    id_map = {pi.get("participantId"): (pi.get("player") or {}) for pi in pids}
                    my_p = None
                    for pt in parts:
                        if id_map.get(pt.get("participantId"), {}).get("puuid") == puuid:
                            my_p = pt
                            break
                    if not my_p and parts:
                        my_p = parts[0]
                    if not my_p:
                        continue
                    stp = my_p.get("stats") or {}
                    my_team = my_p.get("teamId")
                    cid = int(my_p.get("championId", 0))
                    items = [int(stp.get(f"item{i}", 0)) for i in range(6)]
                    ally_carries = 0
                    for pt in parts:
                        if pt.get("teamId") == my_team and pt.get("participantId") != my_p.get("participantId"):
                            s2 = pt.get("stats") or {}
                            if int(s2.get("kills", 0)) >= 6 or int(s2.get("totalDamageDealtToChampions", 0)) >= 12000:
                                ally_carries += 1
                    matches.append({
                        "idx": idx,
                        "time": created,
                        "game_id": gid,
                        "win": bool(stp.get("win", False)),
                        "duration_sec": dur_s,
                        "duration_str": f"{dur_s // 60:02d}:{dur_s % 60:02d}",
                        "champion": CHAMPION_NAMES.get(cid, f"英雄#{cid}"),
                        "kills": int(stp.get("kills", 0)),
                        "deaths": int(stp.get("deaths", 0)),
                        "assists": int(stp.get("assists", 0)),
                        "cs": int(stp.get("totalMinionsKilled", 0)) + int(stp.get("neutralMinionsKilled", 0)),
                        "dmg": int(stp.get("totalDamageDealtToChampions", 0)),
                        "turret_dmg": int(stp.get("damageDealtToTurrets", 0)),
                        "gold": int(stp.get("goldEarned", 0)),
                        "slots": sum(1 for x in items if x > 0),
                        "tonic_stuck": any(x in (2150, 2151, 2152, 2153) for x in items),
                        "ally_carries": ally_carries,
                    })

        # 3. Aggregate metrics & automatic health verdict
        n = len(matches)
        summary: dict[str, Any] = {"count": n}
        issues: list[str] = []
        severity = "OK"  # OK | WARN | ERROR

        if not live_st:
            issues.append("RiftAssist Web 控制台当前离线")
            severity = "ERROR"
        if vm_health["ssh_ok"]:
            if 0 < vm_health["free_ram_mb"] < 120:
                issues.append(f"虚拟机剩余内存偏低 ({vm_health['free_ram_mb']} MB)")
                severity = "WARN" if severity == "OK" else severity
            if 0 <= vm_health["free_disk_gb"] < 5:
                issues.append(f"虚拟机 C 盘剩余空间紧张 ({vm_health['free_disk_gb']} GB)")
                severity = "WARN" if severity == "OK" else severity
            if vm_health["rift_count"] > 2:
                issues.append(f"检测到异常多开 RiftAssist 进程 ({vm_health['rift_count']} 个；单实例 PyInstaller 正常为 2 个父子进程)")
                severity = "ERROR"
            elif vm_health["rift_count"] == 0:
                issues.append("虚拟机内未检测到 RiftAssist 进程")
                severity = "ERROR"
        else:
            issues.append(f"SSH 健康采集失败: {vm_health.get('error', '未知')}")
            severity = "WARN" if severity == "OK" else severity

        if n > 0:
            wins = sum(1 for m in matches if m["win"])
            wr = wins / n * 100
            hw = sum(1 for m in matches if m["ally_carries"] > 0 and m["win"])
            hl = sum(1 for m in matches if m["ally_carries"] > 0 and not m["win"])
            bw = sum(1 for m in matches if m["ally_carries"] == 0 and m["win"])
            bl = sum(1 for m in matches if m["ally_carries"] == 0 and not m["win"])
            avg_dur = sum(m["duration_sec"] for m in matches) / n / 60
            avg_k = sum(m["kills"] for m in matches) / n
            avg_d = sum(m["deaths"] for m in matches) / n
            avg_a = sum(m["assists"] for m in matches) / n
            avg_cs = sum(m["cs"] for m in matches) / n
            avg_dmg = sum(m["dmg"] for m in matches) / n
            avg_tdmg = sum(m["turret_dmg"] for m in matches) / n
            zero_tdmg = sum(1 for m in matches if m["turret_dmg"] == 0)
            full6 = sum(1 for m in matches if m["slots"] == 6)
            tonic_cnt = sum(1 for m in matches if m["tonic_stuck"])
            zero_all = sum(1 for m in matches if m["kills"] == 0 and m["deaths"] == 0 and m["assists"] == 0 and m["cs"] == 0)

            summary.update({
                "wins": wins, "losses": n - wins, "win_rate": round(wr, 1),
                "human_w": hw, "human_l": hl, "bot_w": bw, "bot_l": bl,
                "avg_dur_min": round(avg_dur, 1),
                "avg_kda": f"{avg_k:.1f}/{avg_d:.1f}/{avg_a:.1f}",
                "avg_cs": round(avg_cs, 1),
                "avg_dmg": int(avg_dmg),
                "avg_turret_dmg": int(avg_tdmg),
                "zero_turret_games": zero_tdmg,
                "full6_rate": round(full6 / n * 100, 1),
                "tonic_stuck_games": tonic_cnt,
                "zero_action_games": zero_all,
            })

            if zero_all > 0:
                issues.append(f"存在 {zero_all} 局 0/0/0 零动作异常局（警惕裁决之镰）")
                severity = "ERROR"
            if wr < 65 and n >= 4:
                issues.append(f"今日胜率偏低 ({wr:.1f}%)")
                severity = "WARN" if severity == "OK" else severity
            if tonic_cnt > 0:
                issues.append(f"{tonic_cnt}/{n} 局结算仍残留三重补药")
                severity = "WARN" if severity == "OK" else severity
            if avg_dur > 24:
                issues.append(f"场均局时偏长 ({avg_dur:.1f} 分钟)")
                severity = "WARN" if severity == "OK" else severity

        if self.log_counters.get("breaker", 0) > 0:
            issues.append(f"今日引擎日志出现 {self.log_counters['breaker']} 次熔断记录")
            severity = "ERROR"

        verdict_map = {"OK": "🟢 运行健康", "WARN": "🟡 需轻度关注", "ERROR": "🔴 异常需介入"}
        verdict = verdict_map[severity]
        headline = (
            f"今日 {n} 局 | 胜率 {summary.get('win_rate', 0)}% | 均时 {summary.get('avg_dur_min', 0)}m | "
            f"均伤 {summary.get('avg_dmg', 0)} | 均塔伤 {summary.get('avg_turret_dmg', 0)} | 满6格 {summary.get('full6_rate', 0)}%"
            if n > 0
            else "今日暂无 LCU 完局战绩"
        )

        # Build Markdown audit report
        md_lines = [
            f"# RiftAssist 自动体检报告（{ts_now}）",
            "",
            f"- **体检结论**：{verdict}（触发方式：{reason}）",
            f"- **账号信息**：{summoner.get('name', '-')} Lv.{summoner.get('level', '-')}（进度 {summoner.get('xp_pct', 0)}%）",
            f"- **实时状态**：phase=`{live_st.get('phase', 'OFFLINE')}` | games_done=`{live_st.get('games_done', '-')}` | {live_st.get('in_game_info', '-')}",
            f"- **VM 健康**：剩余内存 `{vm_health['free_ram_mb']} MB` | C 盘剩余 `{vm_health['free_disk_gb']} GB` | RiftAssist 进程数 `{vm_health['rift_count']}`",
            f"- **日志统计**：自动吃药 `{self.log_counters['elixir_used']}` | 回防 `{self.log_counters['base_defense']}` | 购入 `{self.log_counters['shop_buy_ok']}` | 卡店 `{self.log_counters['shop_stuck']}` | 看门狗 `{self.log_counters['watchdog']}` | 熔断 `{self.log_counters['breaker']}`",
        ]
        if issues:
            md_lines.append("")
            md_lines.append("## 关注项")
            for iss in issues:
                md_lines.append(f"- {iss}")
        if n > 0:
            md_lines.append("")
            md_lines.append(f"## 今日战绩汇总（{n} 局）")
            md_lines.append(
                f"- 胜率：**{summary['wins']}W / {summary['losses']}L（{summary['win_rate']}%）**"
                f"（有输出队友局 `{summary['human_w']}W/{summary['human_l']}L`，纯脚本局 `{summary['bot_w']}W/{summary['bot_l']}L`）"
            )
            md_lines.append(
                f"- 均时长：`{summary['avg_dur_min']} 分钟` | 均 KDA：`{summary['avg_kda']}` | 均补刀：`{summary['avg_cs']}`"
            )
            md_lines.append(
                f"- 场均英雄伤害：`{summary['avg_dmg']:,}` | 场均塔伤：`{summary['avg_turret_dmg']:,}`（0塔伤 `{summary['zero_turret_games']}/{n}`）| 满 6 格率：`{summary['full6_rate']}%` | 三重补药残留：`{summary['tonic_stuck_games']}/{n}`"
            )
            md_lines.append("")
            md_lines.append("| # | 时间 | 结果 | 时长 | 英雄 | KDA | 补刀 | 英雄伤害 | 塔伤 | 格数 | 补药残留 |")
            md_lines.append("| :---: | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: |")
            for m in matches:
                md_lines.append(
                    f"| M{m['idx']:02d} | {m['time']} | {'胜' if m['win'] else '负'} | {m['duration_str']} | "
                    f"{m['champion']} | {m['kills']}/{m['deaths']}/{m['assists']} | {m['cs']} | {m['dmg']:,} | "
                    f"{m['turret_dmg']:,} | {m['slots']}/6 | {'有' if m['tonic_stuck'] else '-'} |"
                )

        md_text = "\n".join(md_lines)
        report_file = os.path.join(self._today_dir(), f"audit_{now_dt().strftime('%H%M%S')}.md")
        try:
            with open(report_file, "w", encoding="utf-8") as f:
                f.write(md_text)
        except Exception:
            report_file = ""

        return {
            "ts": ts_now,
            "reason": reason,
            "severity": severity,
            "verdict": verdict,
            "headline": headline,
            "issues": issues,
            "summoner": summoner,
            "vm_health": vm_health,
            "summary": summary,
            "matches": matches,
            "markdown": md_text,
            "report_file": report_file,
        }

    # ---------------- VM Ops via vm_ctl.ps1 ----------------

    def run_vm_action(self, action: str, auto_start: bool = False) -> bool:
        allowed = {"status", "start", "stop", "suspend", "start-app", "stop-app", "pull-logs", "deploy", "test-push"}
        if action not in allowed:
            return False
        with self._lock:
            if self.vm_cmd_running:
                return False
            self.vm_cmd_running = True
        threading.Thread(target=self._vm_action_worker, args=(action, auto_start), daemon=True).start()
        return True

    def _vm_action_worker(self, action: str, auto_start: bool) -> None:
        ts = now_str()
        self.add_event("INFO", f"执行 VM 运维命令：vm_ctl.ps1 -Action {action}" + (" -AutoStart" if auto_start else ""))
        cmd = [
            "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", VM_CTL_PATH,
            "-ConfigPath", VM_CONFIG_PATH,
            "-Action", action,
        ]
        if auto_start:
            cmd.append("-AutoStart")
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=180, creationflags=_NO_WINDOW)
            out = (p.stdout.decode("utf-8", "replace") + "\n" + p.stderr.decode("gbk", "replace")).strip()
            ok = p.returncode == 0
        except Exception as exc:
            out = str(exc)
            ok = False

        with self._lock:
            self.vm_cmd_history.appendleft({
                "ts": ts,
                "action": action,
                "ok": ok,
                "output": out[-3000:],
            })
            self.vm_cmd_running = False
        self.add_event("INFO" if ok else "ERROR", f"VM 命令 {action} {'成功' if ok else '失败'}")

    def snapshot_state(self) -> dict[str, Any]:
        # XP callbacks can acquire the monitor lock. Never hold it while waiting on XP.
        xp_summary = self.xp_tracker.build_summary()
        with self._lock:
            # Compute schedule countdown
            countdown = ""
            if self.settings.get("stop_schedule_enabled"):
                t_str = str(self.settings.get("stop_time") or "")
                m = re.match(r"^(\d{1,2}):(\d{2})$", t_str)
                if m:
                    now = now_dt()
                    if self.settings.get("stop_triggered_date") == now.strftime("%Y-%m-%d"):
                        countdown = f"今日 {t_str} 已触发"
                    else:
                        tgt = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
                        diff = int((tgt - now).total_seconds())
                        if diff > 0:
                            h, rem = divmod(diff, 3600)
                            mn, sec = divmod(rem, 60)
                            countdown = f"距 {t_str} 还有 {h:02d}:{mn:02d}:{sec:02d}"
                        else:
                            countdown = f"即将触发 ({t_str})"

            mono = time.monotonic()
            active = self.online and bool(self.status.get("running", False)) and not bool(self.status.get("paused", False))
            idle_sec = max(0, int(mono - self.last_activity_mono)) if active else 0
            recent_rec = sum(1 for t in self._recover_timestamps if mono - t < 3600)
            return {
                "now": now_str(),
                "started_at": self.started_at,
                "vm_url": self.base_url,
                "online": self.online,
                "last_poll_at": self.last_poll_at,
                "last_error": self.last_error,
                "status": dict(self.status),
                "settings": dict(self.settings),
                "countdown": countdown,
                "alerts": list(self.alerts),
                "log_counters": dict(self.log_counters),
                "recent_logs": list(self.recent_logs)[-180:],
                "events": list(self.events)[-80:],
                "legacy_watchers": list(self.legacy_watchers),
                "audit_running": self.audit_running,
                "last_audit": self.last_audit,
                "vm_cmd_running": self.vm_cmd_running,
                "vm_cmd_history": list(self.vm_cmd_history)[:10],
                "vm_push_configured": bool(self.vm_push_channel and self.vm_push_target),
                "vm_push_channel": self.vm_push_channel,
                "data_dir": self._today_dir(),
                "watchdog": {
                    "enabled": bool(self.settings.get("auto_recover_app", True)),
                    "freeze_min": int(self.settings.get("watchdog_freeze_min", 15) or 0),
                    "idle_sec": idle_sec,
                    "recover_running": self._recover_running,
                    "recover_count_1h": recent_rec,
                },
                "xp_summary": xp_summary,
            }


def make_handler(daemon: RiftMonitorDaemon) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, obj: Any, code: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length > 0 else "{}"
            try:
                data = json.loads(raw)
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def do_GET(self) -> None:
            path = urllib.parse.unquote(self.path.split("?", 1)[0])
            if path in ("/", "/index.html"):
                if not os.path.isfile(UI_HTML_PATH):
                    self.send_error(404, "monitor_ui.html missing")
                    return
                with open(UI_HTML_PATH, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/state":
                self._send_json(daemon.snapshot_state())
            elif path == "/api/settings":
                self._send_json(daemon.settings)
            elif path == "/api/xp":
                self._send_json(daemon.xp_tracker.snapshot_api())
            elif path == "/api/bot/config":
                cfg = daemon.vm_get_json("/api/config", timeout=5.0)
                if isinstance(cfg, dict):
                    self._send_json(cfg)
                else:
                    self._send_json({"error": "VM 离线或无法读取配置"}, 502)
            elif path == "/api/bot/live_frame":
                data = daemon.vm_get("/api/live_frame", timeout=6.0)
                if not data:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path == "/api/bot/latest_report":
                raw = daemon.vm_get("/api/monitor/latest", timeout=5.0)
                text = raw.decode("utf-8", errors="ignore") if raw else "VM 离线或暂无最新单局报告"
                self._send_json({"text": text})
            elif path == "/api/bot/debug_shots":
                files = daemon.vm_get_json("/api/debug", timeout=5.0)
                self._send_json(files if isinstance(files, list) else [])
            elif path.startswith("/api/bot/debug_img/"):
                fname = os.path.basename(path[len("/api/bot/debug_img/"):])
                data = daemon.vm_get(f"/debug/{urllib.parse.quote(fname)}", timeout=5.0)
                if not data:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            body = self._read_json()

            if path == "/api/settings":
                with daemon._lock:
                    candidate = dict(daemon.settings)
                    old_time = candidate.get("stop_time")
                    for k, v in body.items():
                        if k in DEFAULT_SETTINGS:
                            candidate[k] = v
                    if not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", str(candidate.get("stop_time", ""))):
                        self._send_json({"ok": False, "message": "停机时间应为 00:00 至 23:59"}, 400)
                        return
                    # Reset daily trigger flag if user changed stop_time or re-enabled
                    if body.get("stop_time") and body.get("stop_time") != old_time:
                        candidate["stop_triggered_date"] = ""
                    if body.get("reset_stop_trigger"):
                        candidate["stop_triggered_date"] = ""
                    if body.get("reset_max_games"):
                        candidate["max_games_baseline"] = int(daemon.status.get("games_done", 0) or 0)
                        candidate["max_games_triggered"] = False
                    try:
                        save_settings(candidate)
                    except OSError:
                        self._send_json({"ok": False, "message": "规则未保存，原设置保持不变"}, 500)
                        return
                    daemon.settings.update(candidate)
                daemon.add_event("INFO", "自动化监控规则已保存生效")
                self._send_json({"ok": True, "settings": daemon.settings})

            elif path == "/api/bot/control":
                action = str(body.get("action") or "")
                ok, msg = daemon.idempotent_control(action)
                daemon.add_event("INFO" if ok else "WARN", f"远程指令 [{action}] -> {msg}")
                self._send_json({"ok": ok, "message": msg}, 200 if ok else 502)

            elif path == "/api/bot/config":
                ok, res = daemon.vm_post_json("/api/config", body, timeout=8.0)
                daemon.add_event("INFO" if ok else "WARN", f"热更新 VM config.json {'成功' if ok else '失败'}")
                self._send_json({"ok": ok, "result": res}, 200 if ok else 502)

            elif path == "/api/audit":
                push = bool(body.get("push", False))
                since_h = int(body.get("since_hours", 0) or 0)
                started = daemon.trigger_audit(push_result=push, reason="手动深度体检", since_hours=since_h)
                self._send_json({"ok": started, "message": "已启动深度体检（约 3~8 秒）" if started else "体检正在进行中"})

            elif path == "/api/xp/snapshot":
                snap = daemon.xp_tracker.capture_baseline(reason="manual_api", force_pre=True)
                self._send_json({"ok": bool(snap), "summary": daemon.xp_tracker.build_summary()}, 200 if snap else 502)

            elif path == "/api/xp/claim":
                res = daemon.xp_tracker.claim_pass_rewards(reason="manual_api")
                self._send_json(res, 200 if res.get("ok") else 502)

            elif path == "/api/vm/action":
                act = str(body.get("action") or "")
                auto_start = bool(body.get("auto_start", False))
                started = daemon.run_vm_action(act, auto_start=auto_start)
                self._send_json(
                    {"ok": started, "message": f"已启动 VM 命令: {act}" if started else "已有 VM 命令在执行中或命令非法"},
                    200 if started else 409,
                )

            elif path == "/api/alert/clear":
                daemon.clear_alert(str(body.get("key") or ""))
                self._send_json({"ok": True})

            elif path == "/api/alert/test":
                ch, tg = daemon._effective_push()
                ok, info = send_push_notification(
                    ch, tg, "RiftAssist 宿主机监控台测试推送", f"时间：{now_str()}\n宿主机独立监控台推送链路正常。"
                )
                daemon.add_event("INFO" if ok else "WARN", f"宿主机测试推送({ch}): {info}")
                self._send_json({"ok": ok, "message": f"{ch or '未配置'}: {info}"})

            elif path == "/api/legacy_watcher/stop":
                watchers = detect_legacy_watchers()
                killed = []
                for w in watchers:
                    pid = w["pid"]
                    if pid > 0:
                        subprocess.run(["taskkill.exe", "/F", "/PID", str(pid)], capture_output=True, creationflags=_NO_WINDOW)
                        killed.append(pid)
                daemon.legacy_watchers = detect_legacy_watchers()
                daemon.add_event("INFO", f"已接管并停止旧监控进程 PID={killed}")
                self._send_json({"ok": True, "killed": killed})

            else:
                self.send_error(404)

    return Handler


def is_port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.6):
            return True
    except OSError:
        return False


def open_ui_window(url: str) -> None:
    """Try opening in Edge/Chrome standalone app window mode; fallback to default browser."""
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for exe in candidates:
        if os.path.isfile(exe):
            try:
                subprocess.Popen(
                    [exe, f"--app={url}", "--window-size=1280,860"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except Exception:
                pass
    webbrowser.open(url)


def main() -> int:
    parser = argparse.ArgumentParser(description="RiftAssist Standalone Host Monitor & Control UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    url = f"http://{args.host}:{args.port}"
    if is_port_open(args.host, args.port):
        print(f"RiftAssist 监控台已在运行：{url}")
        if not args.no_browser:
            open_ui_window(url)
        return 0

    daemon = RiftMonitorDaemon()
    daemon.start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(daemon))
    print(f"RiftAssist 宿主机独立监控台已启动：{url}", flush=True)
    if not args.no_browser:
        threading.Timer(0.6, open_ui_window, args=(url,)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        daemon.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
