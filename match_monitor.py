"""Standalone & embedded match telemetry observer for LoLBot-Coop optimization.

Read-only observer (never sends keyboard/mouse input):
- Polls LiveClientData (127.0.0.1:2999/liveclientdata/allgamedata) every 1.5s
- Captures rolling 5s in-memory frame buffer + live Windows cursor position
- Reads bot action trace (logs/action_trace.jsonl) to catch oscillation loops
- Auto-saves OpenCV-annotated anomaly screenshots (DEATH pre+moment, BURST_DMG,
  OSCILLATE, STUCK, SHOP_STUCK, CAM_UNLOCKED, NO_BUY)
- Generates AI-ready per-match diagnostic report at logs/monitor/<match_dir>/report.md
  and mirrors the latest report to logs/monitor/LATEST_REPORT.md.

Can run automatically alongside CoopBotEngine OR standalone via:
    python match_monitor.py
"""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
import gc
import json
import os
import shutil
import threading
import time
from typing import Any, Callable, Optional

import cv2
import numpy as np
import requests
import urllib3

from config_manager import get_system_free_ram_mb
from input_driver import Rect, find_game_window, get_client_rect
from vision import (
    _hud_exclusion_rects,
    _minimap_box,
    capture_window,
    analyze_lane_frame,
    Target,
    detect_enemy_targets,
    detect_own_minimap_pos,
    is_own_champion_centered,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ALL_GAME_DATA_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"
ACTION_TRACE_PATH = os.path.join("logs", "action_trace.jsonl")


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


def get_cursor_pos() -> tuple[int, int]:
    pt = _POINT()
    if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return -1, -1


def append_action_trace(action: str, detail: str = "", path: str = ACTION_TRACE_PATH) -> None:
    """Lightweight append-only action trace written by bot_engine for monitor analysis."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = {"ts": round(time.time(), 2), "action": action, "detail": detail}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def reset_action_trace(path: str = ACTION_TRACE_PATH) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("")
    except OSError:
        pass


def _annotate_frame(
    frame_bgr: np.ndarray,
    rect: Rect,
    cursor_xy: tuple[int, int],
    minimap_scale: float,
    info_line: str,
    trigger: str,
    targets: Optional[tuple[Target, ...]] = None,
) -> np.ndarray:
    """Draw OpenCV perception overlays (targets, minimap box, cursor, HUD summary) onto a copy."""
    vis = frame_bgr.copy()
    h, w = vis.shape[:2]

    # 1. Enemy target detections (using exact same minimap/HUD mask as bot_engine)
    if targets is None:
        targets = tuple(detect_enemy_targets(frame_bgr, minimap_scale))
    for t in targets:
        color = (40, 40, 255) if t.kind == "champion" else ((220, 60, 255) if t.kind == "turret" else (0, 140, 255))
        bw = max(24, t.bar_width)
        x1 = max(0, t.x - bw // 2)
        y1 = max(0, t.y - 46)
        x2 = min(w - 1, t.x + bw // 2)
        y2 = min(h - 1, t.y + 8)
        cv2.rectangle(vis, (x1, y1), (x2, y2), color, 2)
        cv2.putText(
            vis,
            "CHAMP" if t.kind == "champion" else ("TWR" if t.kind == "turret" else "MIN"),
            (x1, max(14, y1 - 4)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.42,
            color,
            1,
            cv2.LINE_AA,
        )

    # 1b. Masked HUD / minimap exclusion zones (faint purple outline)
    for ex1, ey1, ex2, ey2 in _hud_exclusion_rects(w, h, minimap_scale):
        cv2.rectangle(vis, (ex1, ey1), (min(w - 1, ex2), min(h - 1, ey2)), (180, 70, 180), 1)

    # 2. Computed minimap box + white-box GPS marker
    ml, mt, ms = _minimap_box(rect, minimap_scale)
    mx1, my1 = max(0, ml - rect.left), max(0, mt - rect.top)
    mx2, my2 = min(w - 1, mx1 + ms), min(h - 1, my1 + ms)
    cv2.rectangle(vis, (mx1, my1), (mx2, my2), (255, 220, 0), 2)
    gps = detect_own_minimap_pos(frame_bgr, rect, minimap_scale)
    gps_txt = f"MM({minimap_scale:.1f})"
    if gps is not None:
        gx, gy = int(mx1 + gps[0] * ms), int(my1 + gps[1] * ms)
        cv2.circle(vis, (gx, gy), 4, (0, 255, 255), -1)
        gps_txt = f"MM({minimap_scale:.1f}) GPS={gps[0]:.2f},{gps[1]:.2f}"
    cv2.putText(
        vis,
        gps_txt,
        (mx1, max(14, my1 - 4)),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.40,
        (255, 220, 0),
        1,
        cv2.LINE_AA,
    )

    # 3. Viewport center camera-lock reference box
    cv2.rectangle(
        vis,
        (int(w * 0.34), int(h * 0.26)),
        (int(w * 0.66), int(h * 0.62)),
        (90, 160, 90),
        1,
    )

    # 4. Live mouse cursor crosshair
    cx, cy = cursor_xy[0] - rect.left, cursor_xy[1] - rect.top
    if 0 <= cx < w and 0 <= cy < h:
        cv2.drawMarker(vis, (cx, cy), (0, 255, 120), cv2.MARKER_CROSS, 22, 2)

    # 5. Top diagnostic banner
    cv2.rectangle(vis, (0, 0), (w, 28), (15, 18, 28), -1)
    cv2.putText(
        vis,
        f"[{trigger}] {info_line}",
        (8, 19),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.48,
        (240, 240, 240),
        1,
        cv2.LINE_AA,
    )
    return vis


class MatchMonitor:
    """Independent read-only match observer producing AI-ready diagnostic reports."""

    def __init__(
        self,
        out_root: str = os.path.join("logs", "monitor"),
        interval_sec: float = 3.0,
        minimap_scale_fn: Optional[Callable[[], float]] = None,
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._out_root = out_root
        self._interval = interval_sec
        self._minimap_scale_fn = minimap_scale_fn or (lambda: 1.5)
        self._log = on_log or (lambda msg: print(f"[Monitor] {msg}", flush=True))

        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._session = requests.Session()
        self._session.trust_env = False

        # Active match state
        self._in_match = False
        self._match_dir = ""
        self._timeline_path = ""
        self._shots_dir = ""
        self._champ = "Unknown"
        self._team = "ORDER"
        self._samples = 0
        self._cam_centered_samples = 0
        self._shop_open_samples = 0
        self._max_game_time = 0.0
        self._last_kda = "0/0/0"
        self._last_cs = 0
        self._last_gold = 0.0
        self._last_items = 0
        self._deaths = 0
        self._anomalies: list[dict[str, Any]] = []
        self._cooldowns: dict[str, float] = {}
        self._shot_count = 0

        # Rolling trackers (keep ring small to minimize VM RAM pressure)
        self._ring: deque[tuple[float, np.ndarray, tuple[int, int]]] = deque(maxlen=2)
        self._prev_hp = 0.0
        self._prev_hp_ts = 0.0
        self._was_dead = False
        self._prev_gray: Optional[np.ndarray] = None
        self._still_since = 0.0
        self._shop_since = 0.0
        self._cam_off_since = 0.0
        self._nobuy_since = 0.0
        self._trace_offset = 0
        self._recent_actions: deque[tuple[float, str]] = deque(maxlen=30)

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.is_running():
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._loop, name="MatchMonitor", daemon=True)
        self._thread.start()
        self._log("[监控] 独立对局诊断监控已启动（自动记录时间轴、异常标注截图与 AI 报告）")

    def stop(self) -> None:
        self._stop_ev.set()
        if self._in_match:
            self._finalize_match()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.5)
        self._thread = None

    def _poll_allgamedata(self) -> Optional[dict[str, Any]]:
        try:
            r = self._session.get(ALL_GAME_DATA_URL, verify=False, timeout=0.6)
            if r.ok:
                return r.json()
        except Exception:
            pass
        return None

    def _prune_old_matches(self, max_age_days: int = 3) -> None:
        """Auto-clean old logs/monitor match directories (>max_age_days) to bound VM disk usage (V4.8)."""
        try:
            if not os.path.isdir(self._out_root):
                return
            cutoff = time.time() - max(1, max_age_days) * 86400.0
            for name in os.listdir(self._out_root):
                full = os.path.join(self._out_root, name)
                if os.path.isdir(full) and len(name) >= 15 and name[:8].isdigit():
                    if os.path.getmtime(full) < cutoff:
                        shutil.rmtree(full, ignore_errors=True)
        except OSError:
            pass

    def _start_match(self, champ: str, team: str) -> None:
        self._prune_old_matches(max_age_days=3)
        self._in_match = True
        ts = time.strftime("%Y%m%d_%H%M%S")
        safe_champ = "".join(c for c in champ if c.isalnum() or c in ("_", "-")) or "Champ"
        self._match_dir = os.path.join(self._out_root, f"{ts}_{safe_champ}")
        self._shots_dir = os.path.join(self._match_dir, "shots")
        self._timeline_path = os.path.join(self._match_dir, "timeline.jsonl")
        os.makedirs(self._shots_dir, exist_ok=True)

        self._champ = champ
        self._team = team
        self._samples = 0
        self._cam_centered_samples = 0
        self._shop_open_samples = 0
        self._max_game_time = 0.0
        self._last_kda = "0/0/0"
        self._last_cs = 0
        self._last_gold = 0.0
        self._last_items = 0
        self._deaths = 0
        self._anomalies = []
        self._cooldowns = {}
        self._shot_count = 0
        self._ring.clear()
        self._prev_hp = 0.0
        self._prev_hp_ts = 0.0
        self._was_dead = False
        self._prev_gray = None
        now = time.monotonic()
        self._still_since = now
        self._shop_since = 0.0
        self._cam_off_since = 0.0
        self._nobuy_since = 0.0
        self._recent_actions.clear()
        self._trace_offset = os.path.getsize(ACTION_TRACE_PATH) if os.path.isfile(ACTION_TRACE_PATH) else 0
        self._log(f"[监控] 已开始录制对局数据：{self._match_dir}")

    def _read_new_actions(self) -> str:
        if not os.path.isfile(ACTION_TRACE_PATH):
            return "-"
        try:
            size = os.path.getsize(ACTION_TRACE_PATH)
            if size < self._trace_offset:
                self._trace_offset = 0
            with open(ACTION_TRACE_PATH, "r", encoding="utf-8", errors="ignore") as f:
                f.seek(self._trace_offset)
                lines = f.readlines()
                self._trace_offset = f.tell()
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    self._recent_actions.append((float(rec.get("ts", time.time())), str(rec.get("action", ""))))
                except Exception:
                    pass
        except OSError:
            pass
        return self._recent_actions[-1][1] if self._recent_actions else "-"

    def _detect_oscillation(self) -> bool:
        """Detect >= 6 rapid flips between advance/attack and retreat/kite within 10s."""
        cutoff = time.time() - 10.0
        seq: list[str] = []
        for ts, act in self._recent_actions:
            if ts < cutoff:
                continue
            if act in ("attack", "advance", "skill"):
                seq.append("FWD")
            elif act in ("kite", "retreat", "tower_retreat", "burst_retreat"):
                seq.append("BACK")
        flips = sum(1 for i in range(1, len(seq)) if seq[i] != seq[i - 1])
        return flips >= 6

    def _can_trigger(self, tag: str, cooldown_sec: float) -> bool:
        now = time.monotonic()
        if now - self._cooldowns.get(tag, 0.0) < cooldown_sec:
            return False
        self._cooldowns[tag] = now
        return True

    def _save_shot(
        self,
        frame_bgr: Optional[np.ndarray],
        rect: Optional[Rect],
        cursor_xy: tuple[int, int],
        game_time: float,
        tag: str,
        info_line: str,
    ) -> str:
        if frame_bgr is None or rect is None or self._shot_count >= 40:
            return ""
        self._shot_count += 1
        mm, ss = int(game_time // 60), int(game_time % 60)
        fname = f"{self._shot_count:02d}_{mm:02d}m{ss:02d}s_{tag}.jpg"
        fpath = os.path.join(self._shots_dir, fname)
        try:
            vis = _annotate_frame(
                frame_bgr, rect, cursor_xy, self._minimap_scale_fn(), info_line, tag
            )
            cv2.imwrite(fpath, vis, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
            return f"shots/{fname}"
        except Exception:
            return ""

    def _record_anomaly(
        self,
        game_time: float,
        tag: str,
        desc: str,
        shot_rel: str = "",
    ) -> None:
        mm, ss = int(game_time // 60), int(game_time % 60)
        self._anomalies.append(
            {"time": f"{mm:02d}:{ss:02d}", "tag": tag, "desc": desc, "shot": shot_rel}
        )

    def _loop(self) -> None:
        miss_count = 0
        tick_count = 0
        while not self._stop_ev.is_set():
            data = self._poll_allgamedata()
            if data is None:
                if self._in_match:
                    miss_count += 1
                    if miss_count >= 4:
                        self._finalize_match()
                        gc.collect()
                        miss_count = 0
                self._stop_ev.wait(self._interval)
                continue

            miss_count = 0
            tick_count += 1
            try:
                self._process_tick(data)
            except Exception:
                pass
            if tick_count % 15 == 0:
                gc.collect()
            free_mb = get_system_free_ram_mb()
            wait_sec = max(self._interval, 6.0) if (0 < free_mb < 150) else self._interval
            self._stop_ev.wait(wait_sec)

    def _process_tick(self, data: dict[str, Any]) -> None:
        ap = data.get("activePlayer") or {}
        gd = data.get("gameData") or {}
        players = data.get("allPlayers") or []
        game_time = float(gd.get("gameTime", 0.0))
        if game_time < 4.0:
            return

        riot_id = ap.get("riotId") or ap.get("summonerName") or ""
        me: dict[str, Any] = {}
        for p in players:
            if p.get("riotId") == riot_id or p.get("summonerName") == riot_id:
                me = p
                break
        if not me and players:
            me = players[0]

        champ = str(me.get("championName") or "Unknown")
        team = str(me.get("team") or "ORDER")
        if not self._in_match:
            self._start_match(champ, team)

        stats = ap.get("championStats") or {}
        hp = float(stats.get("currentHealth", 0.0))
        max_hp = max(1.0, float(stats.get("maxHealth", 1.0)))
        hp_ratio = hp / max_hp
        gold = float(ap.get("currentGold", 0.0))
        level = int(ap.get("level", 1))
        is_dead = bool(me.get("isDead", False)) or hp <= 0.0
        scores = me.get("scores") or {}
        kda = f"{scores.get('kills', 0)}/{scores.get('deaths', 0)}/{scores.get('assists', 0)}"
        cs = int(scores.get("creepScore", 0))
        items = me.get("items") or []
        item_count = sum(1 for it in items if int(it.get("itemID", 0)) not in (0, 3340, 3363, 3364))

        self._max_game_time = max(self._max_game_time, game_time)
        self._last_kda = kda
        self._last_cs = cs
        self._last_gold = gold
        self._last_items = item_count

        hwnd = find_game_window()
        rect = get_client_rect(hwnd) if hwnd else None
        frame = capture_window(rect) if rect else None
        cursor = get_cursor_pos()
        last_act = self._read_new_actions()
        now = time.monotonic()

        mm_scale = self._minimap_scale_fn()
        view = analyze_lane_frame(frame, mm_scale) if frame is not None else None
        targets = view.targets if view else ()
        champs_vis = sum(t.kind == "champion" for t in targets)
        minions_vis = sum(t.kind == "minion" for t in targets)
        allies_near = view.ally_count >= 2 if view else False
        tower_vis = view.tower_visible if view else False
        cam_ok = is_own_champion_centered(frame) if frame is not None else True
        shop_open = view.shop_open if view else False

        self._samples += 1
        if cam_ok and not is_dead and not shop_open:
            self._cam_centered_samples += 1
        if shop_open:
            self._shop_open_samples += 1

        info_line = (
            f"{int(game_time//60):02d}:{int(game_time%60):02d} HP={int(hp)}/{int(max_hp)} "
            f"G={int(gold)} CS={cs} Item={item_count} Ally={int(allies_near)} "
            f"Twr={int(tower_vis)} Cam={int(cam_ok)} Shop={int(shop_open)} Act={last_act}"
        )

        # Write timeline JSONL row
        row = {
            "t": round(game_time, 1),
            "hp": int(hp),
            "max_hp": int(max_hp),
            "gold": int(gold),
            "lv": level,
            "cs": cs,
            "kda": kda,
            "items": item_count,
            "dead": is_dead,
            "enemy_champs": champs_vis,
            "enemy_minions": minions_vis,
            "enemy_turrets": sum(t.kind == "turret" for t in targets),
            "allies_near": allies_near,
            "tower_vis": tower_vis,
            "cam_ok": cam_ok,
            "shop_open": shop_open,
            "action": last_act,
            "cursor": [cursor[0] - rect.left, cursor[1] - rect.top] if rect else [-1, -1],
        }
        try:
            with open(self._timeline_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

        # 1. DEATH detection (export pre-3s ring frame + death moment frame)
        if is_dead and not self._was_dead:
            self._deaths += 1
            if self._ring:
                pre_t, pre_f, pre_cur = self._ring[0]
                pre_shot = self._save_shot(pre_f, rect, pre_cur, pre_t, "DEATH_PRE", info_line)
                if pre_shot:
                    self._record_anomaly(pre_t, "DEATH_PRE", f"阵亡前现场 (HP={int(self._prev_hp)}, Twr={tower_vis})", pre_shot)
            shot = self._save_shot(frame, rect, cursor, game_time, "DEATH", info_line)
            cause = "疑似越塔/扛塔" if tower_vis else ("被多敌方围攻" if champs_vis >= 2 else "残血未及时撤退")
            self._record_anomaly(game_time, "DEATH", f"第 {self._deaths} 次阵亡（{cause}，KDA={kda}）", shot)
        self._was_dead = is_dead

        # Keep rolling buffer of alive frames
        if frame is not None and not is_dead:
            self._ring.append((game_time, frame, cursor))

        if is_dead:
            self._prev_hp = 0.0
            self._prev_hp_ts = now
            self._still_since = now
            self._cam_off_since = 0.0
            return

        # 2. Sudden burst / turret damage (>12% maxHP in <2.2s)
        dt = now - self._prev_hp_ts
        hp_drop = (self._prev_hp - hp) if self._prev_hp > 0 else 0.0
        self._prev_hp = hp
        self._prev_hp_ts = now
        if 0.1 < dt < 2.5 and hp_drop >= max(75.0, max_hp * 0.12):
            if self._can_trigger("BURST_DMG", 10.0):
                shot = self._save_shot(frame, rect, cursor, game_time, "BURST_DMG", info_line)
                self._record_anomaly(
                    game_time,
                    "BURST_DMG",
                    f"{dt:.1f}s 内骤降 {int(hp_drop)} HP (剩余 {int(hp_ratio*100)}%, 见塔={tower_vis}, 有兵={allies_near})",
                    shot,
                )

        # 3. Action oscillation loop (forward/attack <-> back/kite)
        if self._detect_oscillation() and self._can_trigger("OSCILLATE", 15.0):
            shot = self._save_shot(frame, rect, cursor, game_time, "OSCILLATE", info_line)
            self._record_anomaly(game_time, "OSCILLATE", "10秒内高频前进/后退来回抽搐（>=6次切换）", shot)

        # 4. Visual stuck (>15s almost zero center-frame motion while alive)
        if frame is not None:
            h, w = frame.shape[:2]
            crop = cv2.resize(
                cv2.cvtColor(frame[int(h * 0.30) : int(h * 0.70), int(w * 0.30) : int(w * 0.70)], cv2.COLOR_BGR2GRAY),
                (160, 90),
            )
            if self._prev_gray is not None:
                diff = float(np.mean(cv2.absdiff(crop, self._prev_gray)))
                if diff > 3.2:
                    self._still_since = now
            self._prev_gray = crop
            if now - self._still_since >= 15.0 and self._can_trigger("STUCK", 20.0):
                shot = self._save_shot(frame, rect, cursor, game_time, "STUCK", info_line)
                self._record_anomaly(game_time, "STUCK", f"画面连续静止超过 15s (last_action={last_act})", shot)

        # 5. Shop stuck (>12s continuously open)
        if shop_open:
            if self._shop_since == 0.0:
                self._shop_since = now
            elif now - self._shop_since >= 12.0 and self._can_trigger("SHOP_STUCK", 20.0):
                shot = self._save_shot(frame, rect, cursor, game_time, "SHOP_STUCK", info_line)
                self._record_anomaly(game_time, "SHOP_STUCK", "商店面板连续保持打开超过 12s 未关闭", shot)
        else:
            self._shop_since = 0.0

        # 6. Camera unlocked (>6s own green bar missing from center while alive & no shop)
        if not cam_ok and not shop_open and game_time > 15.0:
            if self._cam_off_since == 0.0:
                self._cam_off_since = now
            elif now - self._cam_off_since >= 6.0 and self._can_trigger("CAM_UNLOCKED", 25.0):
                shot = self._save_shot(frame, rect, cursor, game_time, "CAM_UNLOCKED", info_line)
                self._record_anomaly(game_time, "CAM_UNLOCKED", "自身血条连续 >6s 不在视野中心（视角疑似未锁定）", shot)
        else:
            self._cam_off_since = 0.0

        # 7. Unspent gold >1000G while full HP & stationary/in-base for >15s
        if gold >= 1000.0 and hp_ratio >= 0.98 and not targets and game_time > 60.0:
            if self._nobuy_since == 0.0:
                self._nobuy_since = now
            elif now - self._nobuy_since >= 15.0 and self._can_trigger("NO_BUY", 45.0):
                shot = self._save_shot(frame, rect, cursor, game_time, "NO_BUY", info_line)
                self._record_anomaly(game_time, "NO_BUY", f"满血携带 {int(gold)}G 停留 >15s 未买装备（当前 {item_count} 件）", shot)
        else:
            self._nobuy_since = 0.0

    def _finalize_match(self) -> None:
        if not self._in_match:
            return
        self._in_match = False
        dur_min = max(0.1, self._max_game_time / 60.0)
        cs_per_min = self._last_cs / dur_min
        cam_pct = (self._cam_centered_samples / max(1, self._samples)) * 100.0
        shop_sec = self._shop_open_samples * self._interval

        tag_counts: dict[str, int] = {}
        for a in self._anomalies:
            tag_counts[a["tag"]] = tag_counts.get(a["tag"], 0) + 1

        lines = [
            f"# LoL 人机对局自动诊断报告（{self._champ} / {self._team}）",
            "",
            f"- 录制目录：`{os.path.abspath(self._match_dir)}`",
            f"- 对局时长：`{int(self._max_game_time // 60)} 分 {int(self._max_game_time % 60)} 秒` | 采样点：`{self._samples}`",
            f"- 最终战绩：KDA `{self._last_kda}` | 阵亡 `{self._deaths}` 次 | 补刀 `{self._last_cs}`（`{cs_per_min:.1f} CS/min`） | 装备数 `{self._last_items}` | 结余金币 `{int(self._last_gold)}G`",
            f"- 视角居中率：`{cam_pct:.1f}%` | 商店累计打开时长：`约 {shop_sec:.0f} 秒`",
            f"- 异常统计：`{json.dumps(tag_counts, ensure_ascii=False)}`",
            "",
            "## 异常事件时间线与标注截图",
        ]
        if not self._anomalies:
            lines.append("- 本局未检测到异常事件，表现平稳。")
        else:
            for a in self._anomalies:
                shot_txt = f" -> `{a['shot']}`" if a["shot"] else ""
                lines.append(f"- `[{a['time']}]` **{a['tag']}**: {a['desc']}{shot_txt}")

        lines.extend([
            "",
            "## 给 AI 的直接复盘说明",
            "将本报告与 `shots/` 下对应标注截图发给 AI 即可：",
            "- 红框=识别到的敌方英雄，橙框=敌方小兵，青框=计算的小地图范围，绿十字=当时鼠标坐标。",
            "- 完整逐秒数据见同目录 `timeline.jsonl`。",
        ])

        report_path = os.path.join(self._match_dir, "report.md")
        try:
            with open(report_path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            latest = os.path.join(self._out_root, "LATEST_REPORT.md")
            shutil.copy2(report_path, latest)
            self._log(f"[监控] 已生成对局诊断报告：{os.path.abspath(report_path)}（异常 {len(self._anomalies)} 条）")
        except OSError:
            pass


def main() -> None:
    print("LoLBot 独立对局诊断监控已启动（按 Ctrl+C 退出，等待游戏对局开始...）")
    mon = MatchMonitor()
    mon.start()
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        mon.stop()
        print("监控已停止。")


if __name__ == "__main__":
    main()
