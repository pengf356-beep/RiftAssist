"""Coop-vs-AI automation state machine v4.1 (Autonomous Side-Lane + Recommended-Tab Shop).

Architecture:
- Zero memory reading, zero DLL injection — strictly LCU API + 2999 LiveClientData + SendInput
- Autonomous bot/top (or mid) lane pushing via native LoL Attack-Move (key_down A + 2x left-click)
  guided by 2999 API turret progress caps + minimap lane-corridor frontline + GPS white-box tracking
- Target-gated, per-champion mana-smart skill casting (ONLY fires when a real enemy champion or
  minion wave is detected inside the central safe combat zone; never wastes ultimates or jump-ins)
- Pure Recommended-Tab mouse shopping (ZERO typing, ZERO Ctrl+L, ZERO chat-box misfires) using
  pixel-exact vertical gold-border shop bounds + fountain GPS guard + backoff circuit breaker
- Match-end debounce, fast-fail honor skip, camera-lock guardian, and L-shaped safe recall retreat
"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import asdict, dataclass
import math
import random
import threading
import time
from typing import Callable, Optional

from config_manager import BotConfig, load_config, merge_config, run_preflight_checks, save_config
from game_config import apply_optimal_settings
from input_driver import (
    InputBackend,
    SendInputBackend,
    find_game_window,
    focus_window,
    get_client_rect,
    is_key_pressed,
)
from lcu import ALL_RANGED_CHAMPION_IDS, LcuClient
from live_data import ConsumableItem, LiveDataReader, LiveGameState
from match_monitor import MatchMonitor, append_action_trace, reset_action_trace
from notifier import PushNotifier, save_match_stats
from telemetry import MatchTelemetry, TelemetryRecorder
from vision import (
    FrameChecks,
    analyze_lane_frame,
    analyze_minimap_frontline,
    analyze_own_lane_state,
    capture_window,
    detect_combat_skill_targets,
    detect_own_minimap_pos,
    detect_shop_bounds,
    esc_menu_close_button,
    gps_screen_step,
    is_in_own_fountain,
    minimap_waypoint,
    screen_kite_step,
    shop_boots_slots,
    shop_close_button,
    shop_component_slots,
    shop_recommended_slots,
    shop_recommended_tab,
    shop_starter_slots,
    skill_levelup_button,
    smart_retreat_step,
)
from watchdog import (
    BotWatchdog,
    check_client_oom_and_restart,
    kill_game_process,
    schedule_vm_shutdown,
)
from web_console import WebConsoleServer

PRESET_CHAMPIONS: list[tuple[str, int]] = [
    ("崔丝塔娜", 18),
    ("凯特琳", 51),
    ("厄运小姐", 21),
    ("艾希", 22),
    ("金克丝", 222),
    ("吉格斯", 115),
    ("韦鲁斯", 110),
    ("拉克丝", 99),
    ("莫甘娜", 25),
    ("布兰德", 63),
    ("安妮", 1),
    ("提莫", 17),
    ("希维尔", 15),
]

NAME_TO_ID = {name: cid for name, cid in PRESET_CHAMPIONS}

CHAMPION_SKILL_PRIORITY: dict[int, tuple[str, str, str, str]] = {
    22: ("R", "W", "Q", "E"),
    51: ("R", "Q", "W", "E"),
    222: ("R", "Q", "W", "E"),
    18: ("R", "E", "Q", "W"),
    15: ("R", "Q", "W", "E"),
    21: ("R", "Q", "E", "W"),
    99: ("R", "E", "Q", "W"),
    25: ("R", "W", "Q", "E"),
    1: ("R", "Q", "W", "E"),
    17: ("R", "E", "Q", "W"),
    110: ("R", "Q", "E", "W"),
    63: ("R", "W", "E", "Q"),
    115: ("R", "Q", "E", "W"),
}

CHAMP_NAME_TO_ID: dict[str, int] = {
    "寒冰射手": 22, "Ashe": 22, "艾希": 22,
    "皮城女警": 51, "Caitlyn": 51, "凯特琳": 51,
    "暴走萝莉": 222, "Jinx": 222, "金克丝": 222,
    "麦林炮手": 18, "Tristana": 18, "崔丝塔娜": 18,
    "战争女神": 15, "Sivir": 15, "希维尔": 15,
    "赏金猎人": 21, "MissFortune": 21, "厄运小姐": 21,
    "光辉女郎": 99, "Lux": 99, "拉克丝": 99,
    "堕落天使": 25, "Morgana": 25, "莫甘娜": 25,
    "黑暗之女": 1, "Annie": 1, "安妮": 1,
    "迅捷斥候": 17, "Teemo": 17, "提莫": 17,
    "惩戒之箭": 110, "Varus": 110, "韦鲁斯": 110,
    "复仇焰魂": 63, "Brand": 63, "布兰德": 63,
    "爆破鬼才": 115, "Ziggs": 115, "吉格斯": 115,
}

AP_CHAMPION_IDS: set[int] = {99, 25, 1, 17, 63, 115}

# Per-champion combat spell whitelists:
# - HERO spells: safe offensive abilities aimed directly at a detected enemy champion (never jump-in suicide!)
# - WAVE spells: safe mana-efficient waveclear abilities (never waste R ultimate or utility/escape spells!)
CHAMPION_HERO_SPELLS: dict[int, tuple[str, ...]] = {
    22: ("W", "Q", "R"),         # Ashe (never E Hawkshot)
    51: ("Q", "R"),              # Caitlyn (skip W traps & E recoil)
    222: ("W", "R"),             # Jinx (never toggle Q rocket OOM)
    18: ("Q", "E", "R"),         # Tristana (NEVER W jump-in suicide!)
    15: ("Q", "W"),              # Sivir
    21: ("E", "Q", "W", "R"),    # Miss Fortune
    99: ("E", "Q", "R"),         # Lux
    25: ("Q", "W"),              # Morgana
    1: ("Q", "W", "R"),          # Annie
    17: ("Q", "R"),              # Teemo (E is passive)
    110: ("E", "Q", "R"),        # Varus
    63: ("W", "E", "Q", "R"),    # Brand
    115: ("Q", "E", "R"),        # Ziggs (avoid W self-launch)
}

CHAMPION_WAVE_SPELLS: dict[int, tuple[str, ...]] = {
    22: ("W",),
    51: ("Q",),
    222: ("W",),
    18: ("Q", "E"),
    15: ("Q", "W"),
    21: ("Q", "W"),
    99: ("E",),
    25: ("W",),
    1: ("Q", "W"),
    17: ("Q",),
    110: ("E",),
    63: ("W", "E"),
    115: ("Q", "E"),
}

# Safe slow/peel/speed spells fired while kiting or retreating (never jump-in!)
CHAMPION_ESCAPE_SPELLS: dict[int, tuple[str, ...]] = {
    22: ("W",),        # Ashe Volley slow
    51: ("E", "Q"),    # Caitlyn 90 Caliber Net recoil-dash + slow, fallback Q poke (V4.8)
    222: ("W",),       # Jinx Zap slow
    18: ("R", "E"),    # Tristana knockback peel (NEVER W!)
    15: ("E", "Q"),    # Sivir spell shield / Q
    21: ("E", "W"),    # MF Make It Rain slow + Strut speed
    99: ("E", "Q"),    # Lux slow + root
    25: ("Q", "E"),    # Morgana root + Black Shield
    1: ("E", "W"),     # Annie Molten Shield speed
    17: ("W", "Q"),    # Teemo Move Quick + Blind
    110: ("E",),       # Varus slow
    63: ("Q",),        # Brand Q
    115: ("E",),       # Ziggs Hexplosive Minefield slow (never W blind bounce)
}

# Zero-dash immobile ADCs that should start kiting/peeling earlier against enemy champions (V4.8)
IMMOBILE_ADC_IDS: frozenset[int] = frozenset({22, 222, 110, 21})

# LoL default item slot 0..5 -> keyboard key (slot 6 trinket is bound to '4', NOT slot 3!) (V4.10.1)
ITEM_SLOT_TO_KEY: tuple[str, ...] = ("1", "2", "3", "5", "6", "7")
# Instant-consume elixirs: Triple Tonic (2151=Avarice/Lv3, 2152=Force/Lv6, 2150=Skill/Lv9) & shop elixirs
INSTANT_ELIXIR_ITEM_IDS: frozenset[int] = frozenset({2150, 2151, 2152, 2153, 2138, 2139, 2140})
SKILL_ELIXIR_ITEM_ID: int = 2150
HEAL_POTION_ITEM_IDS: frozenset[int] = frozenset({2003, 2031, 2033})
BISCUIT_ITEM_ID: int = 2010
CONTROL_WARD_ITEM_ID: int = 2055


def is_instant_elixir(item: ConsumableItem) -> bool:
    """Return True for Triple Tonic / buff elixirs that should be consumed immediately at any HP."""
    if item.item_id == CONTROL_WARD_ITEM_ID or not item.can_use or not (0 <= item.slot < 6):
        return False
    if item.item_id in INSTANT_ELIXIR_ITEM_IDS:
        return True
    name = item.display_name or ""
    nl = name.lower()
    return any(k in name for k in ("合剂", "补药")) or any(k in nl for k in ("elixir", "tonic"))

# Safe attack-speed / tower-demolition abilities fired when uncontested on enemy turret
CHAMPION_TOWER_SPELLS: dict[int, tuple[str, ...]] = {
    18: ("E", "Q"),    # Tristana Explosive Charge + Rapid Fire melts towers
    22: ("Q",),        # Ashe Ranger's Focus
    21: ("W",),        # MF Strut attack speed
    15: ("W",),        # Sivir Ricochet attack speed
    17: ("W",),        # Teemo Move Quick
    115: ("W",),       # Ziggs Satchel Charge executes low-HP turrets
}


def get_champion_spell_pool(champ_id: int, vs_champion: bool) -> tuple[str, ...]:
    """Return safe spell keys for either enemy champion combat or minion waveclear."""
    if vs_champion:
        return CHAMPION_HERO_SPELLS.get(champ_id, ("Q", "W", "R"))
    return CHAMPION_WAVE_SPELLS.get(champ_id, ("Q",))


def choose_skill_to_upgrade(
    champ_id: int, level: int, ability_levels: dict[str, int]
) -> Optional[str]:
    """Select the next legally upgradable skill obeying exact LoL rank caps."""
    order = CHAMPION_SKILL_PRIORITY.get(champ_id, ("R", "Q", "W", "E"))
    r_max = 0 if level < 6 else (1 if level < 11 else (2 if level < 16 else 3))
    basic_max = min(5, max(1, (level + 1) // 2))

    if ability_levels.get("R", 0) < r_max:
        return "R"
    if level >= 3:
        for key in order:
            if key != "R" and ability_levels.get(key, 0) == 0:
                return key
    for key in order:
        if key == "R":
            continue
        if ability_levels.get(key, 0) < basic_max:
            return key
    return None


@dataclass
class BotSnapshot:
    running: bool = False
    paused: bool = False
    pause_after_game: bool = False
    lcu_connected: bool = False
    phase: str = "未连接"
    games_done: int = 0
    in_game_info: str = "-"


class CoopBotEngine:
    def __init__(
        self,
        on_log: Callable[[str], None],
        on_status: Callable[[BotSnapshot], None],
        input_backend: Optional[InputBackend] = None,
    ) -> None:
        self._on_log_cb = on_log
        self._recent_logs: deque[str] = deque(maxlen=100)
        self._on_status = on_status
        self._lcu = LcuClient()
        self._live = LiveDataReader()
        self._inp = input_backend or SendInputBackend()
        self._watchdog = BotWatchdog()
        self._tel = TelemetryRecorder()
        self._notifier = PushNotifier()
        self._web: Optional[WebConsoleServer] = None

        self._stop_ev = threading.Event()
        self._paused = False
        self._pause_after_game = False
        self._thread: Optional[threading.Thread] = None
        self._config_lock = threading.RLock()
        self._config = load_config()
        self._snap = BotSnapshot()
        self._monitor = MatchMonitor(
            minimap_scale_fn=lambda: self._minimap_scale,
            on_log=self._log,
        )

        self._cfg_applied = False
        self._picked_champ_id: Optional[int] = None
        self._is_ranged_champ = True
        self._active_lane = self._config.lane
        self._games_since_rest = 0
        self._next_rest_after = random.randint(3, 5)
        self._rest_until = 0.0

        self._game_initialized = False
        self._in_match_flag = False
        self._live_miss_streak = 0
        self._match_max_game_time = 0.0
        self._honor_skip_attempts = 0
        self._last_lobby_action = 0.0
        self._lcu_http_fail_streak = 0
        self._lobby_create_fail_streak = 0
        self._minimap_scale = 1.5

        # Per-match V4.3 state
        self._was_dead = False
        self._bought_while_dead = False
        self._bought_boots = False
        self._full_build_done = False
        self._full_slot_zero_spend_trips = 0
        self._buy_fail_streak = 0
        self._recall_interrupt_streak = 0
        self._dead_enemy_turrets: set[str] = set()
        self._dead_own_turrets: set[str] = set()
        self._seen_turret_events: set[str] = set()
        self._base_defense_until = 0.0
        self._base_defense_clear_streak = 0
        self._lane_cycle_idx = 0
        self._cam_off_streak = 0
        self._esc_close_streak = 0
        self._freeze_sig: Optional[tuple[int, int, int, int, int, bool]] = None
        self._freeze_since = 0.0
        self._reconnect_since = 0.0
        self._cast_spell_idx = 0
        self._last_unspent_pts = 0
        self._skill_upgrade_fails = 0
        self._prev_hp = 0.0
        self._prev_hp_time = 0.0
        self._last_mx: Optional[float] = None
        self._last_my: Optional[float] = None
        self._last_shop_time = 0.0
        self._last_skill_cast = 0.0
        self._last_summoner_cast = 0.0
        self._last_potion_time = 0.0
        self._last_elixir_time = 0.0
        self._skill_elixir_consumed = False
        self._last_turret_check = 0.0
        self._last_recall_time = 0.0
        self._last_ui_guard = 0.0
        self._last_early_step = 0.0
        self._last_tower_retreat_log = 0.0
        self._last_kite_time = 0.0
        self._last_y_toggle_time = 0.0
        self._last_tower_spell_cast = 0.0
        self._lane_rotated = False
        self._runes_applied_champ = 0
        self._recent_death_times: deque[float] = deque(maxlen=6)
        self._activity_sig: tuple[int, int] = (0, 0)
        self._activity_last_ts = 0.0
        self._last_low_activity_nudge = 0.0

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self._recent_logs.append(f"[{ts}] {msg}")
        try:
            self._on_log_cb(msg)
        except Exception:
            pass

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def reload_config(self, config: BotConfig) -> None:
        """Hot-apply updated config and refresh PushNotifier immediately."""
        with self._config_lock:
            self._config = config
            self._notifier = PushNotifier(config.push_channel, config.push_target)

    def update_config(self, changes: dict) -> BotConfig:
        """Serialize GUI/web changes, persisting before publishing the new state."""
        with self._config_lock:
            candidate = merge_config(self._config, changes)
            if candidate != self._config:
                save_config(candidate)
                self.reload_config(candidate)
            return candidate

    def send_test_push(self) -> tuple[bool, str]:
        """Trigger an immediate connectivity test push using the latest config."""
        self._notifier = PushNotifier(self._config.push_channel, self._config.push_target)
        return self._notifier.send_test_message(log_fn=self._log)

    def start(self, config: Optional[BotConfig] = None) -> None:
        if self.is_running():
            return
        self.reload_config(config or load_config())
        self._active_lane = self._config.lane
        self._stop_ev.clear()
        self._paused = False
        self._pause_after_game = False
        self._cfg_applied = False
        self._games_since_rest = 0
        self._next_rest_after = random.randint(3, 5)
        self._rest_until = 0.0
        self._lcu_http_fail_streak = 0
        self._lobby_create_fail_streak = 0
        self._watchdog.reset_live_ok()
        self._snap = BotSnapshot(running=True, paused=False, pause_after_game=False, phase="启动中")
        self._emit_status()

        reset_action_trace()
        if self._config.enable_monitor:
            self._monitor.start()

        try:
            self._web = WebConsoleServer(self, port=self._config.web_console_port)
            self._web.start()
            self._log(f"宿主机 Web 控制台已启动：http://0.0.0.0:{self._config.web_console_port}")
        except Exception as e:
            self._log(f"Web 控制台启动失败（端口可能被占用）: {e}")

        _, report = run_preflight_checks(self._lcu)
        for line in report:
            self._log(line)

        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._log(
            f"引擎 v1.0 已启动（自主{self._active_lane}路 + 残血塔识别/防打断推塔 + 提前转中守家 + 自动爆破符文 + 精确槽位药水 + LCU熔断，F9暂停/F10停止）"
        )

    def stop(self) -> None:
        self._stop_ev.set()
        self._pause_after_game = False
        self._snap.running = False
        self._snap.paused = False
        self._snap.pause_after_game = False
        self._emit_status()
        self._monitor.stop()
        if self._web:
            self._web.stop()
            self._web = None
        self._log("正在停止挂机引擎...")

    def toggle_pause(self) -> None:
        if not self.is_running():
            return
        self._paused = not self._paused
        self._snap.paused = self._paused
        self._emit_status()
        self._log("已暂停（按 F9 继续）" if self._paused else "已恢复运行")

    def toggle_pause_after_game(self) -> bool:
        """Arm or disarm auto-pause once the current match completes."""
        self._pause_after_game = not self._pause_after_game
        self._snap.pause_after_game = self._pause_after_game
        self._emit_status()
        if self._pause_after_game:
            self._log("[预约暂停] 已开启：当前对局打完后将自动暂停，不再开下一局。")
        else:
            self._log("[预约暂停] 已取消：打完本局后将继续自动排队。")
        return self._pause_after_game

    def test_lcu(self) -> str:
        ep = self._lcu.connect()
        if not ep:
            return "未检测到 LeagueClientUx.exe，请先登录英雄联盟客户端"
        phase = self._lcu.get_phase() or "Unknown"
        qid = self._lcu.resolve_coop_queue_id(self._config.difficulty)
        return f"LCU 连接成功！PID={ep.pid}, 端口={ep.port}, 当前阶段={phase}, 人机队列ID={qid}"

    def _emit_status(self) -> None:
        try:
            self._on_status(
                BotSnapshot(
                    running=self._snap.running,
                    paused=self._snap.paused,
                    pause_after_game=self._snap.pause_after_game,
                    lcu_connected=self._snap.lcu_connected,
                    phase=self._snap.phase,
                    games_done=self._snap.games_done,
                    in_game_info=self._snap.in_game_info,
                )
            )
        except Exception:
            pass

    def _poll_hotkeys(self) -> None:
        if is_key_pressed("F10"):
            self._log("检测到热键 F10，立即停止！")
            self.stop()
            time.sleep(0.35)
        elif is_key_pressed("F9"):
            self.toggle_pause()
            time.sleep(0.35)

    def _run_loop(self) -> None:
        last_exc_sig = ""
        same_exc_streak = 0
        try:
            while not self._stop_ev.is_set():
                try:
                    self._run_loop_step()
                    same_exc_streak = 0
                    last_exc_sig = ""
                except Exception as exc:
                    sig = f"{type(exc).__name__}: {exc}"
                    if sig == last_exc_sig:
                        same_exc_streak += 1
                    else:
                        last_exc_sig = sig
                        same_exc_streak = 1
                    if same_exc_streak <= 3 or same_exc_streak % 10 == 0:
                        self._log(f"[失败] 引擎单步异常（第{same_exc_streak}次，已自动隔离恢复）: {sig}")
                    time.sleep(5.0 if same_exc_streak >= 10 else 1.5)
        finally:
            self._snap.running = False
            self._snap.paused = False
            self._snap.pause_after_game = False
            self._emit_status()
            self._log("挂机引擎已停止。")

    def _run_loop_step(self) -> None:
        self._poll_hotkeys()
        if self._stop_ev.is_set():
            return
        if self._paused:
            time.sleep(0.2)
            return

        live = self._live.poll()
        if self._stop_ev.is_set() or self._paused:
            return
        if live is not None:
            self._live_miss_streak = 0
            self._honor_skip_attempts = 0
            self._lcu_http_fail_streak = 0
            self._lobby_create_fail_streak = 0
            if live.game_time > self._match_max_game_time:
                self._match_max_game_time = live.game_time
            self._watchdog.reset_live_ok()
            self._watchdog.reset_phase("LiveActive")
            self._snap.lcu_connected = True
            self._snap.phase = "InProgress（对局中）"
            self._snap.in_game_info = (
                f"{live.champion_name or '英雄'}({self._active_lane}) | Lv.{live.level} | "
                f"HP {int(live.hp)}/{int(live.max_hp)} | MP {int(live.mana)}/{int(live.max_mana)} | "
                f"金币 {int(live.gold)} | {int(live.game_time // 60):02d}:{int(live.game_time % 60):02d}"
            )
            self._emit_status()
            self._in_match_flag = True
            self._tick_in_game(live)
            return

        if self._in_match_flag:
            self._live_miss_streak += 1
            lcu_phase = self._lcu.get_phase() or ""
            # Debounce transient 2999 API hiccups during loading screen (prevent double-counting!)
            if self._live_miss_streak < 4 or lcu_phase in ("InProgress", "GameStart", "Reconnect"):
                time.sleep(1.2)
                return

            had_real_match = self._match_max_game_time >= 45.0
            self._in_match_flag = False
            self._live_miss_streak = 0
            self._match_max_game_time = 0.0
            self._game_initialized = False
            self._was_dead = False
            self._snap.in_game_info = "-"

            if not had_real_match:
                self._log("[防重计] 检测到读条中断/流局（有效时长 <45s），不计入完成局数")
                return

            self._snap.games_done += 1
            self._games_since_rest += 1
            self._log(f"本局人机已结束！累计完成 {self._snap.games_done} 局")

            # The report runs after a delay. Do not read the next match's mutable state.
            threading.Thread(
                target=self._report_match_async,
                args=(deepcopy(self._tel.current), self._snap.games_done, self._snap),
                daemon=True,
            ).start()

            if self._config.max_games > 0 and self._snap.games_done >= self._config.max_games:
                self._log(f"已达到设定目标局数 ({self._config.max_games} 局)，自动停止。")
                if self._config.auto_shutdown_on_done:
                    schedule_vm_shutdown(60, self._log)
                self.stop()
                return

            if self._pause_after_game:
                self._pause_after_game = False
                self._paused = True
                self._snap.paused = True
                self._snap.pause_after_game = False
                self._snap.phase = "本局已完（已自动暂停）"
                self._emit_status()
                self._log("[预约暂停] 本局已结束，已自动暂停，不再开下一局（按 F9 或点击继续恢复）。")
                return

            if (
                self._config.enable_human_rest
                and self._games_since_rest >= self._next_rest_after
            ):
                rest_mins = random.randint(15, 30)
                self._rest_until = time.monotonic() + rest_mins * 60.0
                self._games_since_rest = 0
                self._next_rest_after = random.randint(3, 5)
                self._log(f"[拟真作息] 已连续完成多局，大厅休息 {rest_mins} 分钟后再继续")

        if time.monotonic() < self._rest_until:
            rem = int((self._rest_until - time.monotonic()) // 60) + 1
            self._snap.phase = f"拟真休眠中（剩余约 {rem} 分钟）"
            self._emit_status()
            time.sleep(2.0)
            return

        self._tick_lobby()
        time.sleep(1.2)

    def _report_match_async(
        self, match: MatchTelemetry, games_done: int, session: BotSnapshot
    ) -> None:
        time.sleep(5.0)
        id_to_name = {cid: name for name, cid in PRESET_CHAMPIONS}
        matches = self._lcu.get_recent_matches(count=3)
        for m in matches:
            m["champ_name"] = id_to_name.get(m["champion_id"], f"英雄#{m['champion_id']}")
        passes = self._lcu.get_pass_progress()

        diff_map = {"intro": "峡谷人机入门", "beginner": "峡谷人机新手", "intermediate": "峡谷人机一般"}
        mode_name = diff_map.get(self._config.difficulty, "峡谷人机")

        if matches:
            save_match_stats({"time": time.strftime("%Y-%m-%d %H:%M:%S"), **matches[0]})

        self._tel.finish_match(
            match=match,
            duration_sec=matches[0]["duration"] if matches else 0,
            win=matches[0]["win"] if matches else None,
            kda=f"{matches[0]['kills']}/{matches[0]['deaths']}/{matches[0]['assists']}" if matches else "-",
        )

        if games_done % 5 == 0:
            bundle = self._tel.export_ai_review_bundle(last_n=5, current_params=asdict(self._config))
            if bundle:
                self._log(f"[AI复盘] 已生成最近 5 局诊断包：{bundle}")

        if self._snap is not session:
            return
        self._notifier.send_match_report(
            games_done=games_done,
            mode_name=mode_name,
            passes=passes,
            matches=matches,
            log_fn=self._log,
        )

        if self._snap is session and self._config.target_pass_level > 0 and passes:
            if any(p["level"] >= self._config.target_pass_level for p in passes):
                self._log(f"通行证已达到目标等级 ({self._config.target_pass_level})，自动停止！")
                if self._config.auto_shutdown_on_done:
                    schedule_vm_shutdown(60, self._log)
                self.stop()

    def _trip_safety_pause(self, phase_label: str, reason: str) -> None:
        """Auto-pause engine on severe LCU deadlock / repeated loading failure to avoid AFK penalties."""
        self._paused = True
        self._snap.paused = True
        self._snap.phase = phase_label
        self._emit_status()
        self._log(f"[安全熔断] {reason}")

    def _tick_lobby(self) -> None:
        ep = self._lcu.connect()
        self._snap.lcu_connected = ep is not None
        if not ep:
            self._lcu_http_fail_streak = 0
            self._lobby_create_fail_streak = 0
            self._snap.phase = "等待 LOL 客户端"
            self._emit_status()
            return

        raw_phase = self._lcu.get_phase()
        now = time.monotonic()

        # Distinguish deadlocked/unresponsive LCU HTTP (None) from healthy idle lobby ("None")! (V4.10)
        if raw_phase is None:
            self._lcu_http_fail_streak += 1
            self._snap.lcu_connected = False
            self._snap.phase = f"LCU无响应({self._lcu_http_fail_streak})"
            self._emit_status()
            if self._lcu_http_fail_streak == 3:
                self._log(
                    f"[LCU异常] 客户端进程存活但端口 {ep.port} 无响应（疑似死锁/崩溃），等待恢复..."
                )
            elif self._lcu_http_fail_streak >= 15:
                cnt = self._lcu_http_fail_streak
                self._lcu_http_fail_streak = 0
                self._trip_safety_pause(
                    "已自动暂停（LCU死锁）",
                    f"LOL 客户端端口 {ep.port} 连续 {cnt} 次无响应/拒连（疑似 RemotingServer 死锁），已自动暂停停止空转，请重启 LOL 客户端后继续！",
                )
            return

        self._lcu_http_fail_streak = 0
        phase = raw_phase

        if (
            self._config.auto_optimize_game_cfg
            and not self._cfg_applied
            and phase != "InProgress"
        ):
            self._cfg_applied = True
            apply_optimal_settings(self._lcu, self._log, extra_hint=self._config.client_launch_path)

        self._snap.phase = phase
        self._emit_status()

        if phase == "None":
            if check_client_oom_and_restart(
                self._lcu,
                self._config.client_oom_limit_mb,
                self._config.client_launch_path,
                self._log,
            ):
                time.sleep(8.0)
                return

        if self._watchdog.check_lobby_hang(phase, self._lcu, self._config.difficulty, self._log):
            self._tel.current.watchdog_triggers += 1
            self._last_lobby_action = now
            breaker = self._watchdog.should_trip_load_breaker()
            if breaker:
                self._watchdog.reset_live_ok()
                self._trip_safety_pause(
                    "已自动暂停（加载异常熔断）",
                    f"{breaker}（客户端疑似死锁），已自动暂停防止连环挂机惩罚，请重启 LOL 客户端后继续！",
                )
            return

        breaker = self._watchdog.should_trip_load_breaker()
        if breaker:
            self._watchdog.reset_live_ok()
            self._trip_safety_pause(
                "已自动暂停（加载异常熔断）",
                f"{breaker}（客户端疑似死锁），已自动暂停防止连环挂机惩罚，请重启 LOL 客户端后继续！",
            )
            return

        if phase != "ChampSelect":
            self._runes_applied_champ = 0

        if phase == "None":
            if now - self._last_lobby_action > 3.0:
                self._last_lobby_action = now
                ok, qid = self._lcu.create_coop_lobby(self._config.difficulty)
                if ok:
                    self._lobby_create_fail_streak = 0
                    self._log(f"已自动创建人机房间（difficulty={self._config.difficulty}, queueId={qid}）")
                else:
                    self._lobby_create_fail_streak += 1
                    self._log(f"创建人机房间失败（queueId={qid}，第 {self._lobby_create_fail_streak} 次），稍后重试...")
                    if self._lobby_create_fail_streak >= 10:
                        cnt = self._lobby_create_fail_streak
                        self._lobby_create_fail_streak = 0
                        self._trip_safety_pause(
                            "已自动暂停（建房失败熔断）",
                            f"连续 {cnt} 次创建人机房间失败（queueId={qid}），请检查客户端状态或队列限制，已自动暂停！",
                        )
        elif phase == "Lobby":
            self._lobby_create_fail_streak = 0
            if now - self._last_lobby_action > 3.0:
                self._last_lobby_action = now
                if self._lcu.start_matchmaking():
                    self._log("已自动开始匹配人机队列")
        elif phase == "ReadyCheck":
            time.sleep(random.uniform(1.0, 3.2))
            if self._lcu.accept_ready_check():
                self._log("已自动接受对局")
        elif phase == "ChampSelect":
            if now - self._last_lobby_action > 1.8:
                self._last_lobby_action = now
                picked = self._lcu.auto_pick_and_lock(
                    self._config.preferred_champions,
                    ranged_priority=self._config.ranged_priority,
                )
                if picked:
                    self._picked_champ_id = picked
                    self._is_ranged_champ = picked in ALL_RANGED_CHAMPION_IDS
                    tag = "远程" if self._is_ranged_champ else "随机近战兜底"
                    self._log(f"已自动锁定英雄 ID={picked}（{tag}）")
                target_rune_cid = picked or self._picked_champ_id
                if (
                    self._config.auto_runes
                    and target_rune_cid > 0
                    and self._runes_applied_champ != target_rune_cid
                ):
                    ok_r, desc_r = self._lcu.apply_auto_runes(target_rune_cid)
                    if ok_r:
                        self._runes_applied_champ = target_rune_cid
                        self._log(f"[自动符文] 已切换 {desc_r}")
                    else:
                        self._log(f"[自动符文] 配置未生效（{desc_r}），稍后重试或沿用当前页")
        elif phase == "PreEndOfGame":
            if now - self._last_lobby_action > 2.5:
                self._last_lobby_action = now
                self._honor_skip_attempts += 1
                if self._honor_skip_attempts <= 2:
                    self._lcu.skip_honor()
                    self._log(f"跳过点赞界面 ({self._honor_skip_attempts}/2)...")
                else:
                    ok, qid = self._lcu.create_coop_lobby(self._config.difficulty)
                    self._honor_skip_attempts = 0
                    self._log(f"[快速跳过结算] 直接重建人机房间（ok={ok}, queueId={qid}）")
        elif phase in ("EndOfGame", "WaitingForStats"):
            self._honor_skip_attempts = 0
            if now - self._last_lobby_action > 3.0:
                self._last_lobby_action = now
                if self._lcu.play_again():
                    self._log("已点击再来一局，准备下一把人机")
        elif phase == "Reconnect":
            if now - self._last_lobby_action > 10.0:
                self._last_lobby_action = now
                ok = self._lcu.reconnect()
                self._log(f"[断线重连] 检测到 Reconnect 阶段，已触发重连（ok={ok}）")

    def _check_in_game_freeze(
        self, state: LiveGameState, now: float, reconnect_vis: Optional[bool] = None
    ) -> Optional[str]:
        """Detect frozen/disconnected LoL game process where 2999 gameTime keeps ticking forever."""
        if state.game_time > 3300.0:
            return f"对局时长异常超时 ({int(state.game_time // 60)} 分钟 > 55 分钟)"
        if reconnect_vis is True:
            if self._reconnect_since <= 0.0:
                self._reconnect_since = now
            elif now - self._reconnect_since >= 40.0:
                return "检测到顶栏「重新连接中」弹窗持续 >40s"
        elif reconnect_vis is False:
            self._reconnect_since = 0.0

        if state.game_time >= 120.0:
            sig = (int(state.hp), int(state.mana), int(state.gold), state.level, state.item_count, state.is_dead)
            if sig == self._freeze_sig:
                if self._freeze_since > 0.0 and now - self._freeze_since >= 90.0:
                    return f"局内数值 (HP={sig[0]}, Gold={sig[2]}, Lv={sig[3]}) 连续 90s 冻结无变化"
            else:
                self._freeze_sig = sig
                self._freeze_since = now
        return None

    def _recover_frozen_game(self, reason: str) -> None:
        self._tel.current.watchdog_triggers += 1
        self._tel.add_anomaly(self._match_max_game_time, f"断线冻结强杀: {reason}")
        self._log(f"[看门狗] {reason}，正在终止僵死游戏进程以触发重连或退回大厅")
        self._freeze_sig = None
        self._freeze_since = 0.0
        self._reconnect_since = 0.0
        kill_game_process()
        time.sleep(6.0)

    # ------------------------------------------------------------------
    # In-Game V4 Engine: F2~F5 Ally-Follow + Native A-Move + Ctrl+L Shop
    # ------------------------------------------------------------------

    def _current_champ_id(self, state: LiveGameState) -> int:
        return self._picked_champ_id or CHAMP_NAME_TO_ID.get(state.champion_name, 0)

    def _tick_in_game(self, state: LiveGameState) -> None:
        hwnd = find_game_window()
        if not hwnd:
            time.sleep(0.5)
            return
        rect = get_client_rect(hwnd)
        if not rect:
            time.sleep(0.5)
            return
        if state.game_time < 6.0:
            time.sleep(0.5)
            return

        focus_window(hwnd)
        now = time.monotonic()

        # 1. One-time match initialization
        if not self._game_initialized:
            self._game_initialized = True
            self._active_lane = self._config.lane
            self._was_dead = False
            self._bought_while_dead = False
            self._bought_boots = False
            self._full_build_done = False
            self._full_slot_zero_spend_trips = 0
            self._buy_fail_streak = 0
            self._recall_interrupt_streak = 0
            self._dead_enemy_turrets = set()
            self._dead_own_turrets = set()
            self._seen_turret_events = set()
            self._base_defense_until = 0.0
            self._base_defense_clear_streak = 0
            self._lane_cycle_idx = 0
            self._cam_off_streak = 0
            self._esc_close_streak = 0
            self._freeze_sig = None
            self._freeze_since = self._reconnect_since = 0.0
            self._last_shop_time = self._last_recall_time = 0.0
            self._last_turret_check = self._last_summoner_cast = self._last_skill_cast = 0.0
            self._activity_sig = (0, 0)
            self._activity_last_ts = now
            self._last_low_activity_nudge = 0.0
            self._cast_spell_idx = 0
            self._last_unspent_pts = 0
            self._skill_upgrade_fails = 0
            self._last_potion_time = 0.0
            self._last_elixir_time = 0.0
            self._skill_elixir_consumed = False
            self._prev_hp = state.hp
            self._prev_hp_time = now
            self._last_mx = None
            self._last_my = None
            self._last_ui_guard = 0.0
            self._last_early_step = 0.0
            self._last_tower_retreat_log = 0.0
            self._last_kite_time = 0.0
            self._last_y_toggle_time = 0.0
            self._last_tower_spell_cast = 0.0
            self._lane_rotated = False
            self._recent_death_times.clear()
            self._minimap_scale = self._read_minimap_scale()
            if not self._picked_champ_id and state.champion_name:
                self._picked_champ_id = CHAMP_NAME_TO_ID.get(state.champion_name, 0) or None
            self._tel.start_match(
                state.champion_name or str(self._picked_champ_id or "Unknown"),
                self._is_ranged_champ,
                self._active_lane,
            )
            self._log(
                f"进入对局（阵营={state.team}，走={self._active_lane}路，小地图={self._minimap_scale:.2f}），"
                f"推荐栏购买出门装并出门"
            )
            time.sleep(0.5)
            self._inp.tap_key("SPACE", hold=0.10)
            if self._config.auto_skill and state.unspent_skill_points > 0:
                self._upgrade_ability(rect, state)
            if self._config.auto_buy and state.gold >= 400 and state.game_time < 120.0:
                self._buy_items(rect, state, in_fountain_verified=True)
            wp = minimap_waypoint(rect, state.team, self._active_lane, 0.37, self._minimap_scale)
            self._inp.click(wp[0], wp[1], button="right", jitter=2)
            time.sleep(0.6)
            return

        # 2. Auto skill upgrade (exact LoL rank limits + '^' UI fallback)
        freeze_reason = self._check_in_game_freeze(state, now, reconnect_vis=None)
        if freeze_reason:
            self._recover_frozen_game(freeze_reason)
            return
        if self._config.auto_skill and self._effective_unspent_skill_points(state) > 0:
            self._upgrade_ability(rect, state)

        # 3. Dead state: shop cleanly in Recommended tab while dead (even at 6 slots to upgrade components!)
        if state.is_dead:
            if not self._was_dead:
                self._tel.current.deaths += 1
                self._recent_death_times.append(state.game_time)
                self._tel.add_anomaly(state.game_time, f"阵亡 (Lv.{state.level}, gold={int(state.gold)})")
                self._bought_while_dead = False
                self._recall_interrupt_streak = 0
            self._was_dead = True
            self._prev_hp = 0.0
            self._prev_hp_time = now
            if state.item_count < 6:
                self._full_build_done = False
            if self._config.auto_buy and not self._bought_while_dead and not self._full_build_done and state.gold >= 450:
                self._bought_while_dead = True
                self._buy_items(rect, state, in_fountain_verified=True)
            time.sleep(1.0)
            return

        # 4. Just respawned in fountain
        if self._was_dead:
            self._was_dead = False
            self._prev_hp = state.hp
            self._prev_hp_time = now
            if state.item_count < 6:
                self._full_build_done = False
            if self._config.auto_buy and not self._bought_while_dead and not self._full_build_done and state.gold >= 450:
                self._buy_items(rect, state, in_fountain_verified=True)
            self._bought_while_dead = False
            self._cam_off_streak = 0
            wp = minimap_waypoint(rect, state.team, self._active_lane, 0.37, self._minimap_scale)
            self._inp.click(wp[0], wp[1], button="right", jitter=2)
            time.sleep(0.5)
            return

        # 5. Sync destroyed turrets directly from LiveGameState.killed_turrets & check mid-game rotation
        self._sync_turret_kills(state.team, state.killed_turrets)
        if now - self._last_turret_check > 20.0:
            self._last_turret_check = now
            self._update_dead_turrets(state.team)
        self._maybe_rotate_to_mid(state)

        # 6. Dynamic territory-aware HP burst / low-HP protection (40% own side / 50% enemy side!)
        hp_dt = now - self._prev_hp_time
        hp_drop = (self._prev_hp - state.hp) if self._prev_hp > 0 else 0.0
        self._prev_hp = state.hp
        self._prev_hp_time = now
        burst_hit = 0.05 < hp_dt < 2.2 and self._is_burst_hit(
            state.game_time, hp_drop, state.max_hp, state.hp_ratio, ratio_early=0.12, min_abs_early=75.0
        )

        # Exact-slot consumables: Triple Tonic / buff elixirs (instant at any HP/time), Biscuits, & HP potions (V4.10.1)
        self._use_consumables(state, now)

        retreat_thr = self._dynamic_retreat_threshold(state.team)
        if state.hp_ratio < retreat_thr and now - self._last_recall_time > 14.0:
            self._defensive_summoners_if_critical(rect, state, now)
            self._last_recall_time = now
            self._perform_safe_recall(rect, state, reason=f"血量偏低 ({int(state.hp_ratio * 100)}%)")
            return

        if burst_hit:
            append_action_trace("burst_retreat", f"drop={int(hp_drop)}")
            self._tel.current.tower_retreat_count += 1
            self._defensive_summoners_if_critical(rect, state, now)
            rx, ry = smart_retreat_step(
                rect, self._last_mx, self._last_my, state.team, self._active_lane, self._minimap_scale
            )
            self._inp.click(rx, ry, button="right", jitter=6)
            time.sleep(0.95)
            self._inp.click(rx, ry, button="right", jitter=6)
            time.sleep(0.95)
            return

        # 7. Capture 1 lightweight frame per cycle for UI guard, camera lock, GPS & skill target gate
        frame = capture_window(rect)
        if frame is None:
            # Never substitute fictitious allied minions or click on missing frames.
            self._stop_ev.wait(0.25)
            return
        checks = FrameChecks(frame)
        if checks.shop_open:
            self._esc_close_streak = 0
            self._log("[防卡死] 检测到商店面板保持打开，自动安全关闭")
            self._close_shop_if_open(rect)
            self._stop_ev.wait(0.35)
            return
        if now - self._last_ui_guard >= 3.0:
            self._last_ui_guard = now
            rec_reason = self._check_in_game_freeze(
                state, now, reconnect_vis=checks.reconnect_visible
            )
            if rec_reason:
                self._recover_frozen_game(rec_reason)
                return
            if checks.esc_open:
                self._esc_close_streak += 1
                ex, ey = esc_menu_close_button(rect)
                self._inp.click(ex, ey, button="left", jitter=2)
                self._log("[防卡死] 检测到选项菜单打开，已自动关闭")
                time.sleep(0.35)
                return
            self._esc_close_streak = 0
            popup_btn = checks.popup_button(rect)
            if popup_btn is not None:
                self._inp.click(popup_btn[0], popup_btn[1], button="left", jitter=2)
                self._log("[防卡死] 检测到局内模态警告弹窗，已自动确认关闭")
                time.sleep(0.35)
                return

        # Camera-lock guardian (V4.5): snap via SPACE only; NEVER blind-toggle Y every 2 frames!
        if state.game_time > 15.0:
            if checks.centered:
                self._cam_off_streak = 0
            else:
                self._cam_off_streak += 1
                if self._cam_off_streak >= 2:
                    self._inp.tap_key("SPACE", hold=0.14)
                    time.sleep(0.06)
                if self._cam_off_streak >= 6 and now - self._last_y_toggle_time >= 25.0:
                    self._cam_off_streak = 0
                    self._last_y_toggle_time = now
                    self._inp.tap_key("Y", hold=0.06)
                    time.sleep(0.06)

        pos = detect_own_minimap_pos(frame, rect, self._minimap_scale)
        if pos is not None:
            self._last_mx, self._last_my = pos

        # V4.11: Low-activity self-recovery (if stuck >180s alive with 0 CS/K/A/turret progress)
        act_sig = (state.cs + state.kills + state.assists, len(self._dead_enemy_turrets))
        if act_sig != self._activity_sig or state.game_time < 130.0:
            self._activity_sig = act_sig
            self._activity_last_ts = now
        elif now - self._activity_last_ts >= 180.0 and now - self._last_low_activity_nudge >= 45.0:
            self._last_low_activity_nudge = now
            self._activity_last_ts = now
            self._log("[低活跃纠偏] 超过 3 分钟无补刀/击杀/推塔进展，强制居中视角并重新巡航推线")
            append_action_trace("low_activity_nudge", f"lane={self._active_lane}")
            self._inp.tap_key("SPACE", hold=0.14)
            time.sleep(0.08)
            nudge_p = min(0.55, self._lane_turret_progress_cap(state.team))
            wp = minimap_waypoint(rect, state.team, self._active_lane, nudge_p, self._minimap_scale)
            self._inp.attack_move_hold(wp[0], wp[1], jitter=3)
            time.sleep(0.5)
            return

        # If currently standing in own fountain with enough gold, buy directly (even at 6 slots to upgrade!)
        if state.item_count < 6:
            self._full_build_done = False
        if (
            self._config.auto_buy
            and not self._full_build_done
            and state.gold >= 500.0
            and state.hp_ratio >= 0.90
            and self._last_mx is not None
            and self._last_my is not None
            and is_in_own_fountain(self._last_mx, self._last_my, state.team)
            and now - self._last_shop_time >= 14.0
        ):
            self._buy_items(rect, state, in_fountain_verified=True)
            wp = minimap_waypoint(rect, state.team, self._active_lane, 0.37, self._minimap_scale)
            self._inp.click(wp[0], wp[1], button="right", jitter=2)
            time.sleep(0.4)
            return

        # 8a. Urgent base defense recall (V4.9): if own inhib/Nexus turret just fell while out on lane, warp home!
        if (
            self._is_base_defense_active(state.team, now)
            and self._current_own_progress(state.team) > 0.36
            and now - self._last_recall_time > 14.0
        ):
            self._last_recall_time = now
            self._perform_safe_recall(rect, state, reason="基地受袭，紧急回城守家")
            return

        # Pre-compute lane perception once per frame (shared by recall guard & autonomous cycle)
        lane_view = analyze_lane_frame(frame, self._minimap_scale, shop_open=False)
        sieging_now = lane_view.tower_visible and lane_view.ally_count >= 1

        # 8. Proactive recall to buy/upgrade items (defer while actively sieging an enemy turret!)
        base_cd = 90.0 if state.gold >= 2500.0 else 120.0
        backoff_cd = min(360.0, base_cd * (2 ** min(self._buy_fail_streak, 2)))
        buy_gold_thr = max(1400, int(self._config.proactive_buy_gold))
        if state.game_time >= 900.0 or state.item_count >= 3:
            buy_gold_thr = max(1800, buy_gold_thr)
        if (
            self._config.auto_buy
            and not self._full_build_done
            and not self._is_base_defense_active(state.team, now)
            and not sieging_now
            and self._lane_turret_progress_cap(state.team) < 0.95
            and not (state.enemy_dead_count >= 4 and state.hp_ratio >= 0.55)
            and state.game_time > 240.0
            and state.gold >= buy_gold_thr
            and now - self._last_recall_time > backoff_cd
        ):
            self._last_recall_time = now
            self._perform_safe_recall(
                rect, state, reason=f"经济充足 ({int(state.gold)}G) 回泉水合成/购买推荐大件"
            )
            return

        # 9. Early-game safe wait behind own outer turret until minions clash (~1:08)
        if state.game_time < 68.0:
            if now - self._last_early_step >= 4.0:
                self._last_early_step = now
                wp = minimap_waypoint(rect, state.team, self._active_lane, 0.37, self._minimap_scale)
                self._inp.click(wp[0], wp[1], button="right", jitter=3)
                afk_x, afk_y = rect.rel(0.498, 0.465)
                self._inp.click(afk_x, afk_y, button="left", jitter=2)
                append_action_trace("early_wait", f"t={int(state.game_time)}")
            time.sleep(0.5)
            return

        # 10. MAIN V4.11 GAMEPLAY: Pure Autonomous Lane Native A-Move + Demolish Siege + Target-Gated Skills
        self._execute_autonomous_lane_cycle(rect, state, frame, shop_open=False, precomputed_view=lane_view)

    def _attack_range_px(self, rect, attack_range: float) -> float:
        """Convert live 2999 attackRange (e.g. 550..650) into screen pixel radius."""
        base_px = 240.0 * (rect.width / 1280.0)
        scaled = base_px * (max(125.0, float(attack_range)) / 550.0)
        return max(140.0, min(360.0 * (rect.width / 1280.0), scaled))

    def _try_cast_escape_spell(self, rect, state: LiveGameState, target=None) -> bool:
        """Cast a safe peel/slow/speed ability when kiting or retreating."""
        now = time.monotonic()
        if now - self._last_skill_cast < 3.5:
            return False
        if state.max_mana > 1.0 and state.mana < 50.0:
            return False
        cid = self._current_champ_id(state)
        pool = CHAMPION_ESCAPE_SPELLS.get(cid, ())
        avail = [k for k in pool if state.ability_levels.get(k, 0) > 0]
        if not avail:
            return False
        self._last_skill_cast = now
        spell = avail[0]
        if target is not None:
            tx, ty = rect.left + target.x, rect.top + target.y
            self._inp.move_to(tx, ty)
            time.sleep(0.025)
        self._inp.tap_key(spell, hold=0.055)
        if target is not None:
            time.sleep(0.04)
            self._inp.click(rect.left + target.x, rect.top + target.y, button="left", jitter=3)
        append_action_trace("skill", f"{spell}:escape")
        return True

    def _try_cast_tower_spell(self, rect, state: LiveGameState, turret_target=None) -> bool:
        """Cast safe attack-speed / demolition spells (e.g. Tristana E+Q, Ashe Q, MF W) on enemy turret."""
        now = time.monotonic()
        if now - self._last_tower_spell_cast < 7.0:
            return False
        if state.max_mana > 1.0 and (state.mana < 75.0 or (state.mana / state.max_mana) < 0.30):
            return False
        cid = self._current_champ_id(state)
        pool = CHAMPION_TOWER_SPELLS.get(cid, ())
        avail = [k for k in pool if state.ability_levels.get(k, 0) > 0]
        if not avail:
            return False
        self._last_tower_spell_cast = now
        self._last_skill_cast = now
        for spell in avail[:2]:
            if turret_target is not None:
                tx, ty = rect.left + turret_target.x, rect.top + turret_target.y
                self._inp.move_to(tx, ty)
                time.sleep(0.025)
            self._inp.tap_key(spell, hold=0.055)
            if turret_target is not None and spell == "E":
                time.sleep(0.04)
                self._inp.click(rect.left + turret_target.x, rect.top + turret_target.y, button="left", jitter=3)
            time.sleep(0.06)
            append_action_trace("skill", f"{spell}:tower")
        return True

    def _maybe_rotate_to_mid(self, state: LiveGameState) -> bool:
        """Rotate from side-lane to mid once T2 falls or if camped; never leave an already-cracked inhib/nexus path."""
        if self._lane_rotated or self._active_lane == "mid":
            return False
        any_nexus_down, _ = self._nexus_turrets_status(state.team)
        enemy_dead = [t for t in self._dead_enemy_turrets if self._is_enemy_turret(t, state.team)]
        if any_nexus_down or len(enemy_dead) >= 7:
            return False
        side_tags = ("_L_", "TOP", "_L2_") if self._active_lane == "top" else ("_R_", "BOT", "_L0_")
        side_turrets = [
            t.upper()
            for t in enemy_dead
            if any(tag in t.upper() for tag in side_tags)
        ]
        side_dead = len(side_turrets)
        if side_dead >= 3 or any("_P1_" in tu for tu in side_turrets):
            return False
        recent_deaths = sum(1 for dt_s in self._recent_death_times if state.game_time - dt_s <= 210.0)
        if (
            (side_dead >= 2 and state.game_time >= 540.0)
            or (side_dead >= 1 and state.game_time >= 660.0)
            or (state.game_time >= 660.0 and recent_deaths >= 3)
        ):
            old_lane = self._active_lane
            self._active_lane = "mid"
            self._lane_rotated = True
            self._log(
                f"[智能转线] {old_lane}路已破 {side_dead} 塔（近3.5分钟阵亡 {recent_deaths} 次），自动转中路抱团推进！"
            )
            append_action_trace("lane_rotate", f"{old_lane}->mid")
            return True
        return False

    def _execute_autonomous_lane_cycle(
        self, rect, state: LiveGameState, frame, *, shop_open: Optional[bool] = None, precomputed_view=None
    ) -> None:
        """V4.11 Autonomous lane engine:
        - Shared single-pass HSV perception + damaged-turret recognition (never kites half-HP turrets)
        - Demolish-friendly tower siege even with 1 non-melee enemy defender under tower when healthy + >=2 minions
        - Live 2026 turret-cap tracking (_L0_/_L1_/_L2_ + T1/T2 + Order/Chaos)
        - Anti-turret-dive guard, outnumbered guard, multi-hero kite guard & early mid-T2 base defense
        """
        if frame is None or self._stop_ev.is_set() or self._paused:
            return
        view = (
            precomputed_view
            if precomputed_view is not None
            else analyze_lane_frame(frame, self._minimap_scale, shop_open=shop_open)
        )
        if view.shop_open:
            return
        self._lane_cycle_idx += 1
        now = time.monotonic()
        cap = self._lane_turret_progress_cap(state.team)

        own_prog = 0.38
        off_lane = False
        if self._last_mx is not None and self._last_my is not None:
            own_prog, dev = analyze_own_lane_state(
                self._last_mx, self._last_my, state.team, self._active_lane
            )
            off_lane = dev > 0.14

        ally_cnt = view.ally_count
        tower_vis = view.tower_visible
        combat_targets = view.combat_targets(rect.width, rect.height)
        champs = [t for t in combat_targets if t.kind == "champion"]
        turrets = [t for t in combat_targets if t.kind == "turret"]
        minions = [t for t in combat_targets if t.kind == "minion"]

        # Guard A (MoSen anti-feed #1): Enemy turret visible & insufficient allied minions -> retreat
        # Allow healthy long-range carries (>=550 range, >82% HP) or enemy-wipe siege (>=3 enemy dead) with >=1 minion
        enemy_wipe_push = state.enemy_dead_count >= 3
        safe_long_poke = (
            ally_cnt >= 1
            and state.attack_range >= 550.0
            and (state.hp_ratio > 0.82 or (enemy_wipe_push and state.hp_ratio >= 0.65))
        )
        if tower_vis and ally_cnt < 2 and own_prog >= 0.38 and not safe_long_poke:
            self._tel.current.tower_retreat_count += 1
            if now - self._last_tower_retreat_log >= 8.0:
                self._last_tower_retreat_log = now
                self._log(f"[防抗塔] 敌方防御塔可见且己方小兵不足 ({ally_cnt})，立即沿边路后撤")
            rx, ry = smart_retreat_step(
                rect, self._last_mx, self._last_my, state.team, self._active_lane, self._minimap_scale
            )
            self._inp.click(rx, ry, button="right", jitter=5)
            time.sleep(0.85)
            self._inp.click(rx, ry, button="right", jitter=5)
            append_action_trace("tower_retreat", f"allies={ally_cnt}:p={own_prog:.2f}")
            time.sleep(0.75)
            return

        # Guard B (MoSen anti-feed #2): Enemy champion visible in enemy half with <2 allied minions
        # Immobile zero-dash ADCs (Ashe/Jinx/Varus/MF) keep a slightly safer HP floor (80% vs 78%)
        cid_cur = self._current_champ_id(state)
        is_immobile = cid_cur in IMMOBILE_ADC_IDS
        guard_b_prog = 0.45
        guard_b_hp = 0.80 if is_immobile else 0.78
        if champs and ally_cnt < 2 and own_prog >= guard_b_prog and state.hp_ratio < guard_b_hp:
            self._try_cast_escape_spell(rect, state, champs[0])
            rx, ry = smart_retreat_step(
                rect, self._last_mx, self._last_my, state.team, self._active_lane, self._minimap_scale
            )
            self._inp.click(rx, ry, button="right", jitter=5)
            append_action_trace("outnumbered_retreat", f"allies={ally_cnt}:hp={int(state.hp_ratio*100)}")
            time.sleep(1.15)
            return

        cx, cy = rect.width * 0.5, rect.height * 0.47
        range_px = self._attack_range_px(rect, state.attack_range)

        # Guard C (V4.6 anti-1vN burst): >=2 enemy champions inside 85% attack range -> immediate kite even at full HP
        if len(champs) >= 2:
            nearest_grp = min(champs, key=lambda t: math.hypot(t.x - cx, t.y - cy))
            grp_dist = math.hypot(nearest_grp.x - cx, nearest_grp.y - cy)
            if grp_dist < range_px * 0.85:
                rx, ry = screen_kite_step(
                    rect,
                    nearest_grp.x,
                    nearest_grp.y,
                    self._last_mx,
                    self._last_my,
                    state.team,
                    self._active_lane,
                    self._minimap_scale,
                )
                self._inp.click(rx, ry, button="right", jitter=5)
                self._try_cast_escape_spell(rect, state, nearest_grp)
                self._defensive_summoners_if_critical(rect, state, now)
                append_action_trace(
                    "multi_hero_kite",
                    f"n={len(champs)}:d={int(grp_dist)}/{int(range_px)}:hp={int(state.hp_ratio*100)}",
                )
                time.sleep(0.95)
                return

        # V4.9 Base Defense Mode: defend own Nexus/inhibitor corridor when own high-ground falls
        if self._is_base_defense_active(state.team, now):
            def_p = self._base_defense_progress(state.team)
            did_def_kite = False
            if (
                champs
                and self._config.ranged_kiting
                and self._is_ranged_champ
                and now - self._last_kite_time >= 1.3
            ):
                nearest_d = min(champs, key=lambda t: math.hypot(t.x - cx, t.y - cy))
                dist_d = math.hypot(nearest_d.x - cx, nearest_d.y - cy)
                if dist_d < range_px * (0.82 if is_immobile else 0.76):
                    self._last_kite_time = now
                    did_def_kite = True
                    rx, ry = screen_kite_step(
                        rect, nearest_d.x, nearest_d.y, self._last_mx, self._last_my,
                        state.team, "mid", self._minimap_scale,
                    )
                    kite_dt = max(0.22, min(0.44, 0.40 / max(0.65, state.attack_speed)))
                    self._inp.click(rx, ry, button="right", jitter=5)
                    time.sleep(kite_dt)
                    self._try_cast_escape_spell(rect, state, nearest_d)
                    self._inp.attack_move_hold(rect.left + nearest_d.x, rect.top + nearest_d.y, jitter=4)
                    append_action_trace("orbwalk_kite", f"def:d={int(dist_d)}/{int(range_px)}")
            if not did_def_kite:
                wp = minimap_waypoint(rect, state.team, "mid", def_p, self._minimap_scale)
                self._inp.attack_move_hold(wp[0], wp[1], jitter=3)
                append_action_trace("base_defense", f"p={def_p:.2f}:ec={len(champs)}:em={len(minions)}")
                self._maybe_cast_lane_spell(
                    rect, state, frame, own_prog, precomputed_targets=combat_targets, allow_base_defense=True
                )
            if own_prog <= 0.34 and not champs and not minions:
                self._base_defense_clear_streak += 1
                if self._base_defense_clear_streak >= 4:
                    self._base_defense_until = 0.0
                    self._base_defense_clear_streak = 0
                    self._log("[回防解除] 己方基地兵线已清空，恢复正常推进！")
            else:
                self._base_defense_clear_streak = 0
            self._autonomous_wait(rect, state, duration_sec=random.uniform(1.6, 2.0))
            return

        front = (
            analyze_minimap_frontline(
                frame, rect, state.team, self._active_lane, self._minimap_scale
            )
            if frame is not None
            else None
        )

        if cap >= 0.97:
            # Both Nexus turrets destroyed -> push straight onto enemy Nexus without stalling on trailing waves
            push_p = cap
        elif cap >= 0.95:
            # Nexus-finish mode (at least 1 Nexus turret down or >=7 enemy turrets dead)
            if front is not None:
                push_p = min(cap, max(0.72, front + 0.06, own_prog + 0.08))
            else:
                push_p = min(cap, max(0.75, own_prog + 0.12))
        elif front is not None:
            effective_cap = max(cap, min(0.88, front)) if front >= 0.55 else cap
            push_p = min(effective_cap, max(0.38, front + 0.02))
        else:
            push_p = min(cap, max(0.40, own_prog + 0.09))

        # HTB Dynamic attackRange x attackSpeed 2D Screen-Space Orbwalk Kiting!
        did_kite = False
        did_tower_focus = False
        if (
            champs
            and self._config.ranged_kiting
            and self._is_ranged_champ
            and now - self._last_kite_time >= 1.3
        ):
            nearest = min(champs, key=lambda t: math.hypot(t.x - cx, t.y - cy))
            dist_px = math.hypot(nearest.x - cx, nearest.y - cy)
            kite_ratio = 0.82 if is_immobile else 0.76
            if dist_px < range_px * kite_ratio:
                self._last_kite_time = now
                did_kite = True
                rx, ry = screen_kite_step(
                    rect,
                    nearest.x,
                    nearest.y,
                    self._last_mx,
                    self._last_my,
                    state.team,
                    self._active_lane,
                    self._minimap_scale,
                )
                kite_dt = max(0.22, min(0.44, 0.40 / max(0.65, state.attack_speed)))
                self._inp.click(rx, ry, button="right", jitter=5)
                time.sleep(kite_dt)
                self._try_cast_escape_spell(rect, state, nearest)
                tx, ty = rect.left + nearest.x, rect.top + nearest.y
                self._inp.attack_move_hold(tx, ty, jitter=4)
                append_action_trace("orbwalk_kite", f"d={int(dist_px)}/{int(range_px)}")

        if not did_kite:
            near_champs = [t for t in champs if math.hypot(t.x - cx, t.y - cy) <= range_px * 0.92]
            close_threat = any(math.hypot(t.x - cx, t.y - cy) <= range_px * 0.55 for t in champs)
            safe_contested_siege = (
                len(near_champs) <= 1
                and not close_threat
                and ally_cnt >= 2
                and state.hp_ratio >= 0.65
            )
            can_siege_tower = (
                (bool(turrets) or tower_vis)
                and (
                    (not near_champs and (ally_cnt >= 2 or (ally_cnt >= 1 and state.hp_ratio >= 0.80 and enemy_wipe_push)))
                    or safe_contested_siege
                )
            )
            if off_lane and self._last_mx is not None and self._last_my is not None:
                sx, sy = gps_screen_step(
                    rect,
                    self._last_mx,
                    self._last_my,
                    state.team,
                    self._active_lane,
                    max(0.34, min(push_p, own_prog + 0.06)),
                    self._minimap_scale,
                    cautious=False,
                )
                self._inp.attack_move_hold(sx, sy, jitter=4)
                append_action_trace("lane_recenter", f"{self._active_lane}:p={own_prog:.2f}")
            elif can_siege_tower:
                # V4.9: Right-click turret body directly so autos hit tower instead of getting pulled onto minions!
                did_tower_focus = True
                twr = turrets[0] if turrets else None
                self._try_cast_tower_spell(rect, state, twr)
                if twr is not None:
                    self._inp.click(rect.left + twr.x, rect.top + twr.y, button="right", jitter=3)
                else:
                    wp = minimap_waypoint(rect, state.team, self._active_lane, push_p, self._minimap_scale)
                    self._inp.attack_move_hold(wp[0], wp[1], jitter=2)
                append_action_trace("tower_focus", f"allies={ally_cnt}:direct={int(twr is not None)}")
            else:
                # P1b: Low-HP minion last-hit priority when safe (skip during final open-Nexus rush!)
                nexus_rush = cap >= 0.97 and own_prog >= 0.84 and not near_champs
                low_bw = int(26 * (rect.width / 1280.0))
                dying = (
                    [
                        m
                        for m in minions
                        if m.bar_width <= low_bw and math.hypot(m.x - cx, m.y - cy) <= range_px * 1.08
                    ]
                    if (not champs and not nexus_rush)
                    else []
                )
                if dying:
                    best_m = min(dying, key=lambda m: m.bar_width)
                    self._inp.click(rect.left + best_m.x, rect.top + best_m.y, button="right", jitter=3)
                    append_action_trace("lasthit", f"bw={best_m.bar_width}")
                else:
                    wp = minimap_waypoint(rect, state.team, self._active_lane, push_p, self._minimap_scale)
                    self._inp.attack_move_hold(wp[0], wp[1], jitter=2)
                    append_action_trace("lane_amove", f"{self._active_lane}:p={push_p:.2f}")

            # A second click on a different target would cancel the tower action.
            if not did_tower_focus:
                self._maybe_cast_lane_spell(rect, state, frame, own_prog, precomputed_targets=combat_targets)

        # Faster 1.8..2.3s wait window (polled every 0.25s) for rapid turret/burst reaction
        interrupted = self._autonomous_wait(rect, state, duration_sec=random.uniform(1.8, 2.3))
        if interrupted:
            return

        # Every 5th cycle near the frontline, pull back briefly to drop aggro (only when enemy hero present)
        if (
            champs
            and not did_kite
            and not did_tower_focus
            and not enemy_wipe_push
            and cap < 0.90
            and self._lane_cycle_idx % 5 == 0
            and own_prog >= 0.36
        ):
            rx, ry = smart_retreat_step(
                rect, self._last_mx, self._last_my, state.team, self._active_lane, self._minimap_scale
            )
            self._inp.click(rx, ry, button="right", jitter=6)
            append_action_trace("aggro_stepback", f"p={own_prog:.2f}")
            time.sleep(0.75)

    def _maybe_cast_lane_spell(
        self,
        rect,
        state: LiveGameState,
        frame,
        own_prog: float,
        precomputed_targets=None,
        allow_base_defense: bool = False,
    ) -> None:
        """Cast spells ONLY when real enemy targets are visually confirmed inside central screen."""
        if frame is None or (not allow_base_defense and own_prog < 0.24):
            return
        now = time.monotonic()
        if now - self._last_skill_cast < 4.0:
            return

        targets = (
            precomputed_targets
            if precomputed_targets is not None
            else detect_combat_skill_targets(frame, self._minimap_scale)
        )
        if not targets:
            return

        champs = [t for t in targets if t.kind == "champion"]
        minions = [t for t in targets if t.kind == "minion"]
        cid = self._current_champ_id(state)
        mana_ratio = (state.mana / state.max_mana) if state.max_mana > 1.0 else 1.0

        if champs:
            if state.max_mana > 1.0 and (mana_ratio < 0.22 or state.mana < 55.0):
                return
            pool = get_champion_spell_pool(cid, vs_champion=True)
            target = champs[0]
            tag = "hero"
        elif len(minions) >= 2:
            if now - self._last_skill_cast < 7.5:
                return
            if state.max_mana > 1.0 and (mana_ratio < 0.48 or state.mana < 90.0):
                return
            pool = get_champion_spell_pool(cid, vs_champion=False)
            target = minions[0]
            tag = "wave"
        else:
            return

        avail = [k for k in pool if state.ability_levels.get(k, 0) > 0]
        if not avail:
            return

        self._last_skill_cast = now
        spell = avail[self._cast_spell_idx % len(avail)]
        self._cast_spell_idx += 1
        tx, ty = rect.left + target.x, rect.top + target.y
        self._inp.move_to(tx, ty)
        time.sleep(0.03)
        self._inp.tap_key(spell, hold=0.06)
        time.sleep(0.05)
        self._inp.click(tx, ty, button="left", jitter=3)
        append_action_trace("skill", f"{spell}:{tag}")

    def _autonomous_wait(self, rect, state: LiveGameState, duration_sec: float) -> bool:
        """Sleep in 0.25s slices while polling 2999 API for HP drops/death/hotkeys.
        Returns True if interrupted early by danger/death/stop.
        """
        end_t = time.monotonic() + duration_sec
        last_hp = state.hp
        retreat_thr = self._dynamic_retreat_threshold(state.team)
        while time.monotonic() < end_t:
            self._poll_hotkeys()
            if self._stop_ev.is_set() or self._paused:
                return True
            if self._stop_ev.wait(0.25) or self._paused:
                return True
            cur = self._live.poll()
            if self._stop_ev.is_set() or self._paused or cur is None or cur.is_dead:
                return True
            if self._config.auto_skill and cur.unspent_skill_points > 0:
                self._upgrade_ability(rect, cur)
            drop = last_hp - cur.hp
            if cur.hp_ratio < retreat_thr or self._is_burst_hit(
                cur.game_time, drop, cur.max_hp, cur.hp_ratio, ratio_early=0.11, min_abs_early=70.0
            ):
                self._prev_hp = last_hp
                self._prev_hp_time = time.monotonic() - 0.25
                return True
            last_hp = cur.hp
        self._prev_hp = last_hp
        self._prev_hp_time = time.monotonic()
        return False

    def _defensive_summoners_if_critical(self, rect, state: LiveGameState, now: float) -> None:
        """HTB SwitchLowBloodD: pop D (Heal/Barrier/Ghost) at <34% HP; F only at critical <22% HP."""
        if not self._config.auto_summoners or state.hp_ratio >= 0.34:
            return
        if now - self._last_summoner_cast > 25.0:
            self._last_summoner_cast = now
            rx, ry = smart_retreat_step(
                rect, self._last_mx, self._last_my, state.team, self._active_lane, self._minimap_scale
            )
            self._inp.move_to(rx, ry)
            time.sleep(0.03)
            self._inp.tap_key("D")
            append_action_trace("summoner", f"D:hp={int(state.hp_ratio*100)}")
            if state.hp_ratio < 0.22:
                time.sleep(0.06)
                self._inp.tap_key("F")
                append_action_trace("summoner", f"F:hp={int(state.hp_ratio*100)}")

    def _current_own_progress(self, team: str) -> float:
        if self._last_mx is not None and self._last_my is not None:
            prog, _ = analyze_own_lane_state(self._last_mx, self._last_my, team, self._active_lane)
            return prog
        return 0.40

    def _dynamic_retreat_threshold(self, team: str) -> float:
        """Territory-aware HP safety floor tuned for Fleet Footwork sustain (32..34% own half / 38..42% enemy half)."""
        base = max(0.32, float(self._config.retreat_hp_ratio))
        if self._current_own_progress(team) >= 0.52:
            return min(0.42, max(0.38, base))
        return max(0.32, base - 0.04)

    def _is_enemy_turret(self, turret: str, team: str) -> bool:
        tu = turret.upper()
        if team.upper() == "ORDER":
            return "T2" in tu or "CHAOS" in tu
        return "T1" in tu or "ORDER" in tu

    def _is_base_defense_active(self, team: str, now: Optional[float] = None) -> bool:
        """Return True while own base defense window is active (cancelled immediately if enemy Nexus is wide open)."""
        _, both_enemy_nexus = self._nexus_turrets_status(team)
        if both_enemy_nexus:
            self._base_defense_until = 0.0
            return False
        t_now = time.monotonic() if now is None else now
        return t_now < self._base_defense_until

    def _base_defense_progress(self, team: str) -> float:
        """Return defensive patrol progress along mid corridor (0.15 at Nexus if own P4/P5 fell, else 0.24)."""
        own_upper = [t.upper() for t in self._dead_own_turrets if not self._is_enemy_turret(t, team)]
        if any("_P4_" in tu or "_P5_" in tu or tu.endswith(("_P4", "_P5")) for tu in own_upper):
            return 0.15
        return 0.24

    def _sync_turret_kills(self, team: str, killed_turrets: tuple[str, ...]) -> None:
        for turret in killed_turrets:
            if not turret or turret in self._seen_turret_events:
                continue
            self._seen_turret_events.add(turret)
            if self._is_enemy_turret(turret, team):
                self._dead_enemy_turrets.add(turret)
                new_cap = self._lane_turret_progress_cap(team)
                self._log(
                    f"[推塔进度] 敌方防御塔已摧毁: {turret}（{self._active_lane}路推进上限 -> {new_cap:.2f}）"
                )
            else:
                self._dead_own_turrets.add(turret)
                tu = turret.upper()
                is_nexus = "_P4_" in tu or "_P5_" in tu or tu.endswith(("_P4", "_P5"))
                is_inhib = "_P1_" in tu or tu.endswith("_P1")
                is_mid_t2 = ("_L1_" in tu or "_C_" in tu or "MID" in tu) and ("_P2_" in tu or tu.endswith("_P2"))
                own_t2_dead = sum(
                    1
                    for t in self._dead_own_turrets
                    if ("_P2_" in t.upper() or t.upper().endswith("_P2"))
                )
                _, both_enemy_nexus = self._nexus_turrets_status(team)
                if (is_nexus or is_inhib) and not both_enemy_nexus:
                    dur = 90.0 if is_nexus else 75.0
                    self._base_defense_until = max(self._base_defense_until, time.monotonic() + dur)
                    self._base_defense_clear_streak = 0
                    self._log(
                        f"[回防告急] 己方高地/门牙塔被摧毁: {turret}，切入基地回防清线（{int(dur)}s）！"
                    )
                    append_action_trace("base_defense_alert", turret)
                elif (is_mid_t2 or own_t2_dead >= 2) and not both_enemy_nexus:
                    self._base_defense_until = max(self._base_defense_until, time.monotonic() + 60.0)
                    self._base_defense_clear_streak = 0
                    if self._active_lane != "mid":
                        self._active_lane = "mid"
                        self._lane_rotated = True
                    self._log(
                        f"[提前回防] 己方中路二塔/双二塔被摧毁: {turret}，提前转中清线防抱团破高地（60s）！"
                    )
                    append_action_trace("early_mid_defense", turret)

    @staticmethod
    def _is_burst_hit(
        game_time: float,
        hp_drop: float,
        max_hp: float,
        hp_ratio: float,
        ratio_early: float = 0.12,
        min_abs_early: float = 75.0,
    ) -> bool:
        """Detect sudden burst damage; tightens after 15 min to prevent late-game full-HP chain-CC deaths."""
        if hp_drop <= 0.0:
            return False
        if game_time >= 900.0:
            return hp_ratio < 0.88 and (hp_drop >= 150.0 or hp_drop >= max(90.0, max_hp * 0.08))
        return hp_ratio < 0.80 and hp_drop >= max(min_abs_early, max_hp * ratio_early)

    def _nexus_turrets_status(self, team: str) -> tuple[bool, bool]:
        """Return (any_nexus_turret_down, both_nexus_turrets_down) for enemy base (_P4_ / _P5_)."""
        enemy_upper = [t.upper() for t in self._dead_enemy_turrets if self._is_enemy_turret(t, team)]
        p4 = any("_P4_" in tu or tu.endswith("_P4") for tu in enemy_upper)
        p5 = any("_P5_" in tu or tu.endswith("_P5") for tu in enemy_upper)
        return (p4 or p5), (p4 and p5)

    def _lane_turret_progress_cap(self, team: str) -> float:
        """Hard-cap waypoint progress by counting destroyed enemy turrets in active lane.

        Supports both legacy (_L_/_C_/_R_) and 2026 Riot (_L0_=Bot, _L1_=Mid, _L2_=Top) naming,
        plus unlocks Nexus-finish mode (0.955 / 0.975) once Nexus turrets fall or >= 7 enemy turrets are down.
        """
        if self._active_lane == "mid":
            lane_tags = ("_C_", "MID", "_L1_")
        elif self._active_lane == "top":
            lane_tags = ("_L_", "TOP", "_L2_")
        else:
            lane_tags = ("_R_", "BOT", "_L0_")
        enemy_dead = [t for t in self._dead_enemy_turrets if self._is_enemy_turret(t, team)]
        any_nexus, both_nexus = self._nexus_turrets_status(team)
        if both_nexus:
            return 0.975
        if any_nexus or len(enemy_dead) >= 7:
            return 0.955
        if len(enemy_dead) >= 6:
            return 0.90
        dead_in_lane = sum(
            1
            for t in enemy_dead
            if any(tag in t.upper() for tag in lane_tags)
        )
        if dead_in_lane == 0:
            return 0.59
        if dead_in_lane == 1:
            return 0.68
        if dead_in_lane == 2:
            return 0.80
        return 0.90

    def _update_dead_turrets(self, team: str) -> None:
        try:
            resp = self._live._session.get(
                "https://127.0.0.1:2999/liveclientdata/eventdata", timeout=0.6
            )
            events = resp.json().get("Events", []) if resp.ok else []
        except Exception:
            return
        killed = tuple(
            str(ev.get("TurretKilled") or "")
            for ev in events
            if ev.get("EventName") == "TurretKilled" and ev.get("TurretKilled")
        )
        self._sync_turret_kills(team, killed)

    def _read_minimap_scale(self) -> float:
        import configparser
        from config_manager import find_game_cfg_path

        cfg_path = find_game_cfg_path(self._lcu.get_client_dir(), self._config.client_launch_path)
        if not cfg_path:
            return 1.5 if self._config.auto_optimize_game_cfg else 1.0
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read(cfg_path, encoding="utf-8")
            val = float(cp.get("HUD", "MinimapScale", fallback="1.5"))
            return max(0.0, min(2.5, val))
        except Exception:
            return 1.5 if self._config.auto_optimize_game_cfg else 1.0

    def _perform_safe_recall(self, rect, state: LiveGameState, reason: str) -> None:
        self._tel.current.recall_attempt_count += 1
        own_prog = self._current_own_progress(state.team)
        # Retreat much farther when deep in enemy territory or after a recent recall interrupt
        base_steps = 4 if own_prog >= 0.52 else 3
        total_steps = base_steps + min(2, self._recall_interrupt_streak)
        self._log(f"{reason}，沿边路安全后撤 ({total_steps * 1.2:.1f}s) 并回城")

        retreat_hp_start = state.hp
        for _ in range(total_steps):
            if self._stop_ev.is_set() or self._paused:
                return
            rx, ry = smart_retreat_step(
                rect, self._last_mx, self._last_my, state.team, self._active_lane, self._minimap_scale
            )
            self._inp.click(rx, ry, button="right", jitter=6)
            time.sleep(1.2)
            f_step = capture_window(rect)
            if f_step is not None:
                p_step = detect_own_minimap_pos(f_step, rect, self._minimap_scale)
                if p_step is not None:
                    self._last_mx, self._last_my = p_step

        if self._stop_ev.is_set() or self._paused:
            return

        # Confirm safe disengagement (1.2s no-damage check); if still being chased, sprint to own turret!
        pre1 = self._live.poll() or state
        if pre1.is_dead:
            return
        time.sleep(0.9)
        pre = self._live.poll() or pre1
        if pre.is_dead:
            return
        if pre.hp < pre1.hp - 15.0 or (pre.hp < retreat_hp_start - 120.0 and pre.hp_ratio < 0.45):
            self._recall_interrupt_streak += 1
            self._log("后撤途中仍在挨打，直接向己方安全塔疾跑脱战！")
            safe_wp = minimap_waypoint(rect, state.team, self._active_lane, 0.28, self._minimap_scale)
            self._inp.click(safe_wp[0], safe_wp[1], button="right", jitter=3)
            time.sleep(3.5)
            return

        self._inp.tap_key("B", hold=0.06)
        t0 = time.monotonic()
        start_hp_ratio = pre.hp_ratio
        prev_hp = pre.hp
        recalled = False

        for _ in range(25):
            self._poll_hotkeys()
            if self._stop_ev.is_set() or self._paused:
                return
            time.sleep(0.4)
            cur = self._live.poll()
            if cur is None or cur.is_dead:
                return
            if cur.hp < prev_hp - 12.0:
                self._recall_interrupt_streak += 1
                self._tel.current.recall_interrupt_count += 1
                self._tel.add_anomaly(cur.game_time, "回城被打断")
                self._log("回城被打断，直接疾跑退回己方防御塔下！")
                safe_wp = minimap_waypoint(rect, state.team, self._active_lane, 0.28, self._minimap_scale)
                self._inp.click(safe_wp[0], safe_wp[1], button="right", jitter=3)
                time.sleep(4.2)
                return
            elapsed = time.monotonic() - t0
            if elapsed >= 8.5:
                recalled = True
                break
            if (
                start_hp_ratio < 0.72
                and elapsed >= 7.4
                and (cur.hp_ratio - start_hp_ratio) >= 0.20
                and cur.hp_ratio >= 0.92
            ):
                recalled = True
                break
            prev_hp = cur.hp

        if recalled:
            self._recall_interrupt_streak = 0
        if recalled and self._config.auto_buy and not self._full_build_done:
            time.sleep(0.55)
            self._inp.tap_key("SPACE", hold=0.08)
            time.sleep(0.12)
            chk_frame = capture_window(rect)
            in_base = False
            if chk_frame is not None:
                p_after = detect_own_minimap_pos(chk_frame, rect, self._minimap_scale)
                if p_after is not None:
                    self._last_mx, self._last_my = p_after
                    in_base = is_in_own_fountain(p_after[0], p_after[1], state.team)
            cur = self._live.poll()
            if cur is not None and (in_base or (start_hp_ratio < 0.80 and cur.hp_ratio >= 0.95)):
                self._buy_items(rect, cur, in_fountain_verified=True)
            else:
                self._log("[买装跳过] 未确认回到泉水，放弃在路边开商店")

    def _effective_unspent_skill_points(self, state: LiveGameState) -> int:
        spent = sum(state.ability_levels.values())
        if spent >= 18:
            return 0
        bonus = 1 if self._skill_elixir_consumed else 0
        return max(0, min(18, state.level + bonus) - spent)

    def _use_consumables(
        self, state: LiveGameState, now: float, *, before_shop: bool = False
    ) -> bool:
        """Consume Triple Tonic / elixirs immediately and heal potions/biscuits by exact slot key (1/2/3/5/6/7)."""
        if state.is_dead or not state.consumables:
            return False

        # 1. Triple Tonic & buff elixirs: consume immediately at ANY HP and ANY game_time to claim buff & free slot
        elixir_cd = 1.5 if before_shop else 4.0
        if now - self._last_elixir_time >= elixir_cd:
            for item in state.consumables:
                if is_instant_elixir(item):
                    key = ITEM_SLOT_TO_KEY[item.slot]
                    self._last_elixir_time = now
                    self._inp.tap_key(key, hold=0.06)
                    name = item.display_name or str(item.item_id)
                    if item.item_id == SKILL_ELIXIR_ITEM_ID or "技能" in name or "技巧" in name or "skill" in name.lower():
                        self._skill_elixir_consumed = True
                    self._log(f"[自动吃药] 使用 {name}（格{item.slot + 1}->键{key}，腾出装备格）")
                    append_action_trace("use_elixir", f"id={item.item_id} slot={item.slot} key={key}")
                    if before_shop:
                        time.sleep(0.28)
                    return True

        if not self._config.auto_potion:
            return False

        # 2. Total Biscuit (2010): permanent max-HP bonus — eat when damaged or freeing inventory slots
        if now - self._last_potion_time >= (1.5 if before_shop else 4.0):
            for item in state.consumables:
                if item.item_id == BISCUIT_ITEM_ID and item.can_use and 0 <= item.slot < 6:
                    if state.hp_ratio < 0.85 or state.item_count >= 5 or before_shop:
                        key = ITEM_SLOT_TO_KEY[item.slot]
                        self._last_potion_time = now
                        self._inp.tap_key(key, hold=0.06)
                        self._log(f"[自动吃药] 使用 {item.display_name or '饼干'}（格{item.slot + 1}->键{key}）")
                        if before_shop:
                            time.sleep(0.28)
                        return True

        # 3. Standard HP / Refillable potions: exact slot only when wounded (never blind-tap 1/2!)
        if (
            not before_shop
            and self._config.retreat_hp_ratio < state.hp_ratio < self._config.potion_hp_ratio
            and now - self._last_potion_time > 16.0
        ):
            for item in state.consumables:
                if item.item_id in HEAL_POTION_ITEM_IDS and item.can_use and 0 <= item.slot < 6:
                    key = ITEM_SLOT_TO_KEY[item.slot]
                    self._last_potion_time = now
                    self._inp.tap_key(key, hold=0.06)
                    return True

        return False

    def _upgrade_ability(self, rect, state: LiveGameState) -> None:
        cid = self._current_champ_id(state)
        key = choose_skill_to_upgrade(cid, state.level, state.ability_levels)
        if not key:
            return
        pts = self._effective_unspent_skill_points(state)
        if pts == self._last_unspent_pts:
            self._skill_upgrade_fails += 1
        else:
            self._skill_upgrade_fails = 0
        self._last_unspent_pts = pts

        if self._skill_upgrade_fails >= 2:
            btn = skill_levelup_button(rect, key)
            if btn:
                self._inp.click(btn[0], btn[1], button="left", jitter=2)
                self._skill_upgrade_fails = 0
                time.sleep(0.10)
                return

        self._inp.combo("CTRL", key)
        time.sleep(0.08)

    def _close_shop_if_open(self, rect) -> None:
        """Closed-loop pixel-verified shop close using ONLY exact gold-border X and P (NEVER blind ESC!)."""
        time.sleep(0.25)
        for step in ("p", "p2", "x", "p3"):
            f = capture_window(rect)
            if f is None:
                return
            bounds = detect_shop_bounds(f)
            if bounds is None:
                return
            if step == "x":
                cx, cy = shop_close_button(rect, bounds)
                self._inp.click(cx, cy, button="left", jitter=1)
            else:
                self._inp.tap_key("P", hold=0.06)
            time.sleep(0.45)

    def _buy_items(self, rect, state: LiveGameState, in_fountain_verified: bool = False) -> None:
        """Pure Recommended-Tab mouse shopping (ZERO typing, ZERO Ctrl+L, ZERO chat misfires)."""
        now = time.monotonic()
        if now - self._last_shop_time < 7.0:
            return
        if not in_fountain_verified and not state.is_dead and state.game_time >= 50.0:
            return
        self._last_shop_time = now
        self._tel.current.buy_attempt_count += 1

        cur_state = state
        # Free any slot occupied by Triple Tonic / elixirs / biscuits before opening shop (V4.10.1)
        if not cur_state.is_dead and self._use_consumables(cur_state, now, before_shop=True):
            refreshed = self._live.poll()
            if refreshed is not None:
                cur_state = refreshed
        before = capture_window(rect)
        before_mean = float(before.mean()) if before is not None else 0.0
        bounds = detect_shop_bounds(before) if before is not None else None
        opened_by_us = False
        if bounds is None:
            opened_by_us = True
            self._inp.tap_key("P", hold=0.06)
            for _ in range(4):
                time.sleep(0.35)
                chk = capture_window(rect)
                if chk is not None:
                    bounds = detect_shop_bounds(chk)
                    if bounds is not None:
                        break

        if bounds is None:
            # Never leave a shop panel dangling if P darkened the screen without matching bounds (V4.8)
            if opened_by_us and before_mean > 10.0:
                chk_fail = capture_window(rect)
                if chk_fail is not None and float(chk_fail.mean()) < before_mean - 10.0:
                    self._inp.tap_key("P", hold=0.06)
                    time.sleep(0.25)
            self._last_shop_time = time.monotonic()
            self._buy_fail_streak += 1
            self._tel.current.buy_failed_count += 1
            return

        # Always click '推荐' tab first
        tab_x, tab_y = shop_recommended_tab(rect, bounds)
        self._inp.click(tab_x, tab_y, button="left", jitter=2)
        time.sleep(0.28)

        spent_any = False
        buys_done = 0

        def _try_right_click_buy(sx: int, sy: int, min_drop: float, label: str) -> bool:
            nonlocal cur_state, spent_any, buys_done
            g0 = cur_state.gold
            self._inp.click(sx, sy, button="right", jitter=2)
            time.sleep(0.18)
            self._inp.click(sx, sy, button="right", jitter=2)
            time.sleep(0.22)
            after = self._live.poll()
            if after is not None and after.gold < g0 - min_drop:
                spent_any = True
                buys_done += 1
                self._log(f"[推荐买装] 已购入{label}（花费 {int(g0 - after.gold)}G，剩余 {int(after.gold)}G）")
                cur_state = after
                return True
            return False

        # Phase A: Starter item (early game with 0 items)
        if cur_state.item_count == 0 and cur_state.game_time < 120.0:
            for sx, sy in shop_starter_slots(rect, bounds):
                if _try_right_click_buy(sx, sy, 250.0, "出门装"):
                    time.sleep(0.25)
                    break
        else:
            # Phase B: Recommended Tier-2 starred boots on left sidebar once affordable (>=1100G)
            # Works even at 6 slots if upgrading basic boots!
            if not self._bought_boots and cur_state.gold >= 1100.0:
                bx, by = shop_boots_slots(rect, bounds)[0]
                if _try_right_click_buy(bx, by, 250.0, "推荐二级鞋"):
                    self._bought_boots = True

            # Phase C: Right-click Recommended big-item cards directly at ANY gold >= 350G,
            # INCLUDING when item_count == 6 (so held components upgrade into completed legendary items!)
            rec_slots = shop_recommended_slots(rect, bounds)
            for _round in range(4):
                if cur_state.gold < 350.0 or buys_done >= 4:
                    break
                bought_this_round = False
                for sx, sy in rec_slots:
                    if cur_state.gold < 350.0 or buys_done >= 4:
                        break
                    if _try_right_click_buy(sx, sy, 180.0, "推荐大件(自动合成)"):
                        bought_this_round = True
                        break
                if not bought_this_round:
                    break

            # Phase D: If still have >= 300G, open slot, and no boots yet, grab basic boots (300G)
            if not self._bought_boots and cur_state.gold >= 300.0 and cur_state.item_count < 6 and buys_done < 4:
                bx, by = shop_boots_slots(rect, bounds)[1]
                _try_right_click_buy(bx, by, 200.0, "基础草鞋")

        self._close_shop_if_open(rect)
        self._last_shop_time = time.monotonic()
        if spent_any:
            self._buy_fail_streak = 0
            self._full_slot_zero_spend_trips = 0
            self._full_build_done = False
        elif cur_state.item_count >= 6 and state.gold >= 2600.0:
            self._full_slot_zero_spend_trips += 1
            self._buy_fail_streak += 1
            if self._full_slot_zero_spend_trips >= 2:
                self._full_build_done = True
                self._log("[买装毕业] 6格已满且连续两次无法继续升级，停止主动回城买装")
        elif state.gold >= 450.0:
            self._buy_fail_streak += 1
            self._tel.current.buy_failed_count += 1
