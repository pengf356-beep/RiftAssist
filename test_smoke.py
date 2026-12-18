"""Automated verification suite for LoLBot-Coop v3.0 (all bug fixes included)."""

import ctypes
import os
import threading

import cv2
import numpy as np

import bot_engine
import config_manager
import game_config
import input_driver
import lcu
import live_data
import match_monitor
import notifier
import telemetry
import vision
import watchdog
import web_console


def main() -> None:
    # 1. Exact x64 Win32 INPUT struct size
    sz = ctypes.sizeof(input_driver.INPUT)
    assert sz == 40, f"Expected sizeof(INPUT)==40, got {sz}"
    print(f"[PASS] sizeof(INPUT) == {sz}")

    # 2. LCU cmdline + lockfile (including swapped 4th/5th fields) + ranged hero hygiene
    own_cmd = lcu.read_process_cmdline(os.getpid())
    assert own_cmd and "python" in own_cmd.lower()
    ep = lcu.parse_lcu_cmdline(1234, '"LeagueClientUx.exe" "--app-port=54321" "--remoting-auth-token=abc_XYZ"')
    assert ep and ep.port == 54321 and ep.token == "abc_XYZ"

    lf1 = lcu.parse_lockfile_text(1, "LeagueClient:1:55555:secret_tok:https")
    lf2 = lcu.parse_lockfile_text(1, "LeagueClient:1:55555:https:secret_tok")
    assert lf1 and lf1.token == "secret_tok" and lf2 and lf2.token == "secret_tok"

    for bad_id in (10, 126, 245, 350, 427, 497, 526):
        assert bad_id not in lcu.ALL_RANGED_CHAMPION_IDS, f"Melee/unsuitable ID {bad_id} still in ranged set"
    # V4.10.3 auto-rune preset routing & LCU apply_auto_runes unit verification
    k_adc, p_adc = lcu.select_rune_preset(51)  # Caitlyn -> Precision(Fleet) + Resolve(Demolish)
    assert k_adc == "adc_push" and p_adc["primaryStyleId"] == 8000 and 8021 in p_adc["selectedPerkIds"] and 8446 in p_adc["selectedPerkIds"]
    k_ap, p_ap = lcu.select_rune_preset(99)  # Lux -> Sorcery(Comet) + Resolve(Demolish)
    assert k_ap == "ap_push" and p_ap["primaryStyleId"] == 8200 and 8229 in p_ap["selectedPerkIds"] and 8446 in p_ap["selectedPerkIds"]
    k_melee, p_melee = lcu.select_rune_preset(86)  # Garen -> Precision(Conqueror) + Resolve(Demolish)
    assert k_melee == "melee_push" and p_melee["primaryStyleId"] == 8000 and 8010 in p_melee["selectedPerkIds"] and 8446 in p_melee["selectedPerkIds"]
    assert config_manager.BotConfig().auto_runes is True

    class _FakeResp:
        def __init__(self, ok=True, data=None, status_code=200):
            self.ok = ok
            self._data = data
            self.status_code = status_code
        def json(self):
            return self._data

    mock_lcu = lcu.LcuClient()
    rune_calls = []
    mock_pages = [{"id": 1001, "name": "UserOwnPage", "current": True, "isEditable": True, "isDeletable": True, "primaryStyleId": 8100, "subStyleId": 8000, "selectedPerkIds": [8112]}]
    mock_lcu.get_json = lambda path: mock_pages if path == "/lol-perks/v1/pages" else ({"canAddCustomPage": True} if path == "/lol-perks/v1/inventory" else None)
    def _fake_req(method, path, json_body=None, timeout=4.0):
        rune_calls.append((method, path, json_body))
        if method == "POST" and path == "/lol-perks/v1/pages":
            return _FakeResp(True, {"id": 2002})
        return _FakeResp(True, {})
    mock_lcu.request = _fake_req
    ok_r, desc_r = mock_lcu.apply_auto_runes(51)
    assert ok_r and "爆破" in desc_r
    assert any(m == "POST" and p == "/lol-perks/v1/pages" and b["name"] == lcu.RUNE_PAGE_NAME for m, p, b in rune_calls)
    assert any(m == "PUT" and p == "/lol-perks/v1/currentpage" and b == 2002 for m, p, b in rune_calls)
    assert not any(m == "DELETE" for m, _, _ in rune_calls), "Must not delete user's own page when slots available!"
    # Reuse path when RiftAssist-Auto already matches
    rune_calls.clear()
    mock_pages.append({"id": 2002, "name": lcu.RUNE_PAGE_NAME, "current": False, "isEditable": True, "isDeletable": True, "isValid": True, "primaryStyleId": 8000, "subStyleId": 8400, "selectedPerkIds": list(p_adc["selectedPerkIds"])})
    ok_r2, desc_r2 = mock_lcu.apply_auto_runes(22)
    assert ok_r2 and "复用" in desc_r2
    assert rune_calls == [("PUT", "/lol-perks/v1/currentpage", 2002)]
    print("[PASS] LCU parser, lockfile swap handling, ranged champion pool hygiene & V4.10.3 auto-runes")

    # 3. Thread-local mss instances must be isolated per thread (no shared GDI srcdc crash)
    inst_main = vision._get_mss()
    worker_ids: list[int] = []

    def worker() -> None:
        worker_ids.append(id(vision._get_mss()))

    t = threading.Thread(target=worker)
    t.start()
    t.join()
    assert inst_main is not None and worker_ids and worker_ids[0] != id(inst_main)
    print("[PASS] Thread-local mss isolation (main thread != worker thread)")

    # 4. OpenCV enemy targets + minimap/HUD exclusion + enemy tower danger detection
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    cv2.rectangle(frame, (600, 300), (690, 308), (20, 30, 220), -1)  # enemy champion bar
    cv2.rectangle(frame, (400, 350), (445, 355), (20, 30, 220), -1)  # enemy minion bar
    # Fake red enemy base/turrets inside minimap & right-side ally portraits MUST be ignored!
    cv2.rectangle(frame, (1120, 520), (1210, 528), (20, 30, 220), -1)  # inside minimap top
    cv2.rectangle(frame, (1150, 440), (1220, 448), (20, 30, 220), -1)  # ally portrait above minimap
    cv2.rectangle(frame, (1080, 40), (1180, 48), (20, 30, 220), -1)  # top-right killfeed
    cv2.rectangle(frame, (95, 34), (165, 42), (20, 30, 220), -1)  # top-left selected target frame (V4.7)
    cv2.rectangle(frame, (35, 195), (120, 204), (20, 30, 220), -1)  # top-left Death Recap bar (V4.8)
    cv2.rectangle(frame, (110, 440), (190, 448), (20, 30, 220), -1)  # bottom-left chat red killfeed (V4.8)
    targets = vision.detect_enemy_targets(frame, minimap_scale=1.5)
    assert len(targets) == 2 and targets[0].kind == "champion" and targets[1].kind == "minion"

    tower_frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    cv2.rectangle(tower_frame, (520, 120), (700, 134), (20, 30, 200), -1)  # full enemy turret bar
    assert vision.detect_enemy_tower_danger(tower_frame, allies_near=False) is True
    assert vision.detect_enemy_tower_danger(tower_frame, allies_near=True) is False
    # Enemy turret MUST be classified as kind='turret' (NOT 'champion') so we actually hit towers with allies!
    twr_targets = vision.detect_enemy_targets(tower_frame, minimap_scale=1.5)
    assert len(twr_targets) == 1 and twr_targets[0].kind == "turret"

    # 4b. Damaged enemy turret bar (shorter red fill + wide dark frame) vs damaged champion (must NOT trigger)
    dmg_tower = np.full((720, 1280, 3), 120, dtype=np.uint8)
    cv2.rectangle(dmg_tower, (520, 120), (690, 133), (15, 15, 15), -1)  # dark bar frame (170x14)
    cv2.rectangle(dmg_tower, (520, 120), (595, 133), (20, 30, 200), -1)  # half red fill (75x14)
    assert vision.detect_enemy_tower_visible(dmg_tower) is True
    # Damaged champion bar on dark winter snow (blue-tinted shadow S>100) must NOT trigger tower_retreat!
    snow_champ = np.full((720, 1280, 3), (95, 55, 25), dtype=np.uint8)
    cv2.rectangle(snow_champ, (560, 260), (620, 268), (20, 30, 220), -1)  # 60x8 champion bar
    assert vision.detect_enemy_tower_visible(snow_champ) is False

    # 4c. Own center blue mana bar must NOT trick count_ally_minions / detect_ally_minions_present
    mana_only = np.zeros((720, 1280, 3), dtype=np.uint8)
    cv2.rectangle(mana_only, (600, 330), (680, 336), (220, 180, 20), -1)  # own center mana bar
    assert vision.count_ally_minions(mana_only) == 0
    assert vision.detect_ally_minions_present(mana_only) is False
    cv2.rectangle(mana_only, (300, 300), (345, 305), (220, 180, 20), -1)  # ally minion 1
    assert vision.count_ally_minions(mana_only) == 1
    assert vision.detect_ally_minions_present(mana_only) is False
    cv2.rectangle(mana_only, (380, 280), (425, 285), (220, 180, 20), -1)  # ally minion 2
    assert vision.count_ally_minions(mana_only) == 2
    assert vision.detect_ally_minions_present(mana_only) is True

    # 4d. Own green OR colorblind yellow health bar centered detection + shop overlay detection
    cam_frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    assert vision.is_own_champion_centered(cam_frame) is False
    cv2.rectangle(cam_frame, (595, 310), (685, 319), (40, 220, 60), -1)  # green bar
    assert vision.is_own_champion_centered(cam_frame) is True
    cb_frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    cv2.rectangle(cb_frame, (595, 310), (650, 318), (20, 220, 240), -1)  # yellow colorblind bar (55x8)
    assert vision.is_own_champion_centered(cb_frame) is True
    # V4.6 low-HP (<35%) narrow green/yellow bar (18x8) must NOT trigger false CAM_UNLOCKED
    low_hp_green = np.zeros((720, 1280, 3), dtype=np.uint8)
    cv2.rectangle(low_hp_green, (595, 310), (613, 317), (40, 220, 60), -1)
    assert vision.is_own_champion_centered(low_hp_green) is True
    # V4.6 Nexus-finish minimap interpolation aims at enemy Nexus (clear of fountain laser) while <=0.90 stays unchanged
    bx90, by90 = vision.lane_point_on_minimap("ORDER", "bot", 0.90)
    assert abs(bx90 - 0.876) < 0.005 and abs(by90 - 0.294) < 0.005
    nx_ord, ny_ord = vision.lane_point_on_minimap("ORDER", "bot", 0.975)
    assert abs(nx_ord - 0.848) < 0.005 and abs(ny_ord - 0.152) < 0.005
    nx_chs, ny_chs = vision.lane_point_on_minimap("CHAOS", "bot", 0.975)
    assert abs(nx_chs - 0.152) < 0.005 and abs(ny_chs - 0.848) < 0.005

    # 4e. Minimap frontline corridor filter & white camera-box GPS localization
    mm_frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    rect_720 = input_driver.Rect(0, 0, 1280, 720)
    ml, mt, ms = vision._minimap_box(rect_720, 1.5)
    # Paint bright blue in bot-lane corner (nx~0.90, ny~0.85) — far from mid diagonal
    cv2.rectangle(mm_frame, (ml + int(ms * 0.85), mt + int(ms * 0.80)), (ml + int(ms * 0.95), mt + int(ms * 0.90)), (230, 180, 20), -1)
    assert vision.analyze_minimap_frontline(mm_frame, rect_720, "ORDER", "mid", 1.5) is None
    # Draw white camera viewport box at Raptors jungle (mx~0.48, my~0.69) -> MUST detect off-lane!
    cv2.rectangle(mm_frame, (ml + int(ms * 0.36), mt + int(ms * 0.62)), (ml + int(ms * 0.60), mt + int(ms * 0.76)), (250, 250, 250), 2)
    pos = vision.detect_own_minimap_pos(mm_frame, rect_720, 1.5)
    assert pos is not None
    prog, dev = vision.analyze_own_lane_state(pos[0], pos[1], "ORDER", "mid")
    assert dev > 0.11, f"Expected jungle deviation >0.11, got {dev}"

    # Simulated gold-bordered shop panel (even with bright yellow-gold item icon inside center ROI -> V4.8 MUST detect!)
    shop_frame = np.full((720, 1280, 3), (30, 22, 14), dtype=np.uint8)
    cv2.line(shop_frame, (88, 25), (88, 660), (45, 95, 120), 2)
    cv2.line(shop_frame, (1049, 25), (1049, 660), (45, 95, 120), 2)
    cv2.rectangle(shop_frame, (570, 290), (610, 302), (20, 220, 240), -1)  # gold Infinity Edge blade inside shop!
    sb = vision.detect_shop_bounds(shop_frame)
    assert sb is not None and abs(sb[0] - 88) <= 2 and abs(sb[1] - 1049) <= 2, f"Unexpected bounds {sb}"
    assert vision.is_shop_open(shop_frame) is True
    assert vision.is_esc_menu_open(shop_frame) is False
    # Right-flush shop panel (xl=309, xr=1269 > 1280*0.99) & slightly clipped past right edge
    flush_shop = np.full((720, 1280, 3), (30, 22, 14), dtype=np.uint8)
    cv2.line(flush_shop, (309, 25), (309, 660), (45, 95, 120), 2)
    cv2.line(flush_shop, (1269, 25), (1269, 660), (45, 95, 120), 2)
    fsb = vision.detect_shop_bounds(flush_shop)
    assert fsb is not None and abs(fsb[0] - 309) <= 2 and abs(fsb[1] - 1269) <= 2, f"Unexpected flush bounds {fsb}"
    assert vision.is_esc_menu_open(flush_shop) is False
    clipped_shop = np.full((720, 1280, 3), (30, 22, 14), dtype=np.uint8)
    cv2.line(clipped_shop, (340, 25), (340, 660), (45, 95, 120), 2)
    assert vision.is_shop_open(clipped_shop) is True
    assert vision.is_esc_menu_open(clipped_shop) is False
    # Dark Winter Rift fog with own hero centered MUST NOT trigger shop!
    fog_frame = np.full((720, 1280, 3), (45, 22, 15), dtype=np.uint8)
    cv2.rectangle(fog_frame, (595, 310), (685, 319), (40, 220, 60), -1)
    assert vision.is_shop_open(fog_frame) is False
    # Simulated centered ESC Options dialog with real bronze/gold 3-sided frame vs dark death screen without border (V4.8)
    esc_frame = np.full((720, 1280, 3), (140, 140, 140), dtype=np.uint8)
    cv2.rectangle(esc_frame, (365, 145), (905, 560), (25, 22, 18), -1)
    cv2.rectangle(esc_frame, (365, 145), (905, 560), (45, 95, 120), 2)
    assert vision.is_shop_open(esc_frame) is False
    assert vision.is_esc_menu_open(esc_frame) is True
    dark_death_frame = np.full((720, 1280, 3), (26, 26, 26), dtype=np.uint8)
    assert vision.is_esc_menu_open(dark_death_frame) is False
    grass_frame = np.random.RandomState(42).randint(70, 200, (720, 1280, 3), dtype=np.uint8)
    assert vision.is_shop_open(grass_frame) is False
    assert vision.is_esc_menu_open(grass_frame) is False
    assert len(vision.shop_starter_slots(rect_720, (88, 1049))) == 2
    assert len(vision.shop_recommended_slots(rect_720, (88, 1049))) == 5
    assert len(vision.shop_boots_slots(rect_720, (88, 1049))) == 2
    assert len(vision.shop_component_slots(rect_720, (88, 1049))) == 6
    assert vision.is_in_own_fountain(0.165, 0.912, "ORDER") is True
    assert vision.is_in_own_fountain(0.209, 0.901, "ORDER") is False
    assert vision.is_in_own_fountain(0.50, 0.50, "ORDER") is False
    assert vision.is_in_own_fountain(0.84, 0.09, "CHAOS") is True
    assert vision.is_in_own_fountain(0.79, 0.14, "CHAOS") is False
    assert len(vision.detect_combat_skill_targets(frame, 1.5)) == 2
    empty_lane = np.full((720, 1280, 3), (65, 115, 55), dtype=np.uint8)
    assert len(vision.detect_combat_skill_targets(empty_lane, 1.5)) == 0
    # V4.5 blocking popup guard: 0 false positives on normal/fog/shop/ESC, detects dark gold-button modal
    assert vision.detect_blocking_popup_button(empty_lane, rect_720) is None
    assert vision.detect_blocking_popup_button(fog_frame, rect_720) is None
    assert vision.detect_blocking_popup_button(shop_frame, rect_720) is None
    assert vision.detect_blocking_popup_button(esc_frame, rect_720) is None
    modal_frame = np.full((720, 1280, 3), (95, 105, 85), dtype=np.uint8)
    cv2.rectangle(modal_frame, (430, 240), (850, 465), (22, 24, 26), -1)
    cv2.rectangle(modal_frame, (570, 395), (710, 438), (45, 155, 200), 2)  # gold button border
    assert vision.detect_blocking_popup_button(modal_frame, rect_720) is not None
    # V4.7 top-center 'Attempting to Reconnect' dark banner + cyan bar detector
    assert vision.is_reconnect_banner_visible(empty_lane) is False
    assert vision.is_reconnect_banner_visible(shop_frame) is False
    assert vision.is_reconnect_banner_visible(esc_frame) is False
    rec_frame = np.full((720, 1280, 3), (95, 105, 85), dtype=np.uint8)
    cv2.rectangle(rec_frame, (538, 48), (742, 112), (24, 26, 20), -1)
    cv2.rectangle(rec_frame, (560, 83), (620, 91), (135, 150, 40), -1)  # cyan progress bar
    assert vision.is_reconnect_banner_visible(rec_frame) is True
    # V4.5 2D screen-space kite vector: moves away from top-right enemy while staying out of HUD/minimap
    kx, ky = vision.screen_kite_step(rect_720, 820, 220, 0.75, 0.86, "ORDER", "bot", 1.5)
    assert kx < 640 and ky > 338 and not vision.is_in_minimap_or_hud(kx, ky, 1280, 720, 1.5)
    print("[PASS] OpenCV targets, gold-border shop, fountain GPS, combat skill gate & ESC detectors")

    # 5. game_config A-key alignment + live apply_optimal_settings AttributeError regression check
    assert "evtPlayerAttackMove" in open("game_config.py", encoding="utf-8").read()
    assert "evtPlayerAttackMoveClick" not in open("game_config.py", encoding="utf-8").read()
    c_lcu = lcu.LcuClient()
    assert c_lcu.endpoint is None
    assert c_lcu._session.verify is False
    assert isinstance(c_lcu._resolved_queues, dict)
    assert c_lcu.resolve_coop_queue_id("intro") == 870
    game_config.apply_optimal_settings(c_lcu, log_fn=lambda _m: None)
    print("[PASS] game_config.py A-key binding & apply_optimal_settings regression verified")

    # 6. Watchdog safe OOM guard, LoL skill-cap leveling, V4 ally-follow, keyboard shop & pause_after_game
    logs: list[str] = []
    assert watchdog.check_client_oom_and_restart(lcu.LcuClient(), 1, "", logs.append) is False
    # Exact LoL skill rank limits: Lv.8 Ashe with Q=1, W=1, E=0, R=1 MUST unlock E (NOT stuck on R!)
    assert bot_engine.choose_skill_to_upgrade(22, 8, {"Q": 1, "W": 1, "E": 0, "R": 1}) == "E"
    assert bot_engine.choose_skill_to_upgrade(22, 8, {"Q": 1, "W": 1, "E": 1, "R": 1}) == "W"
    assert bot_engine.choose_skill_to_upgrade(22, 11, {"Q": 3, "W": 5, "E": 1, "R": 1}) == "R"
    assert bot_engine.choose_skill_to_upgrade(22, 2, {"Q": 0, "W": 1, "E": 0, "R": 0}) == "Q"

    # V4.1 per-champion spell whitelists (Tristana MUST NOT W jump-in; wave spells NEVER cast R!)
    assert "W" not in bot_engine.get_champion_spell_pool(18, vs_champion=True)
    assert "W" not in bot_engine.get_champion_spell_pool(18, vs_champion=False)
    assert "R" not in bot_engine.get_champion_spell_pool(22, vs_champion=False)
    assert "E" not in bot_engine.get_champion_spell_pool(22, vs_champion=True)
    assert "R" in bot_engine.get_champion_spell_pool(51, vs_champion=True)
    assert "R" not in bot_engine.get_champion_spell_pool(51, vs_champion=False)

    eng = bot_engine.CoopBotEngine(on_log=logs.append, on_status=lambda _s: None)
    assert config_manager.BotConfig().lane == "bot"
    assert config_manager.BotConfig().enable_human_rest is False
    eng._active_lane = "bot"
    assert eng._lane_turret_progress_cap("ORDER") == 0.59
    # Sync TurretKilled from LiveGameState (supports legacy T2 & 2026 Riot _L0_=Bot/_L1_=Mid/_L2_=Top naming!)
    eng._sync_turret_kills("ORDER", ("Turret_TChaos_L0_P3_511845594_0",))
    assert eng._lane_turret_progress_cap("ORDER") == 0.68
    eng._sync_turret_kills("ORDER", ("Turret_TChaos_L0_P2_528623213_0",))
    assert eng._lane_turret_progress_cap("ORDER") == 0.80
    eng._sync_turret_kills("ORDER", ("Turret_TChaos_L0_P1_478290356_0",))
    assert eng._lane_turret_progress_cap("ORDER") == 0.90
    # Top lane _L2_ check
    eng._active_lane = "top"
    eng._dead_enemy_turrets.clear()
    eng._seen_turret_events.clear()
    eng._sync_turret_kills("ORDER", ("Turret_TChaos_L2_P3_2521511112_0",))
    assert eng._lane_turret_progress_cap("ORDER") == 0.68
    eng._active_lane = "bot"
    # V4.11 Dynamic territory-aware HP retreat floor: 34% own side vs 38% enemy half (Fleet Footwork tuned)
    eng._config.retreat_hp_ratio = 0.38
    eng._last_mx, eng._last_my = 0.40, 0.88  # own bot side (prog < 0.52)
    assert abs(eng._dynamic_retreat_threshold("ORDER") - 0.34) < 1e-6
    eng._last_mx, eng._last_my = 0.88, 0.45  # deep enemy bot half (prog >= 0.52)
    assert abs(eng._dynamic_retreat_threshold("ORDER") - 0.38) < 1e-6
    # V4.4/V4.11 dynamic attack_range -> screen px, tower spells, smart mid rotation & champ priority
    assert 230.0 <= eng._attack_range_px(rect_720, 550.0) <= 250.0
    assert eng._attack_range_px(rect_720, 650.0) > eng._attack_range_px(rect_720, 550.0)
    assert "W" not in bot_engine.CHAMPION_ESCAPE_SPELLS.get(18, ())
    assert bot_engine.CHAMPION_TOWER_SPELLS.get(18) == ("E", "Q")
    assert bot_engine.CHAMPION_TOWER_SPELLS.get(115) == ("W",)
    assert config_manager.BotConfig().preferred_champions[:3] == [18, 51, 21]
    assert config_manager.BotConfig().preferred_champions[-1] == 17
    eng._active_lane = "bot"
    eng._lane_rotated = False
    eng._dead_enemy_turrets = {"Turret_TChaos_L0_P3_1", "Turret_TChaos_L0_P2_2"}
    fake_state = live_data.LiveGameState(
        game_time=600.0, game_mode="CLASSIC", team="ORDER", champion_name="Caitlyn",
        hp=900.0, max_hp=1000.0, mana=300.0, max_mana=400.0, level=9, gold=500.0,
        is_dead=False, ability_levels={"Q": 5, "W": 1, "E": 1, "R": 1}, item_count=3,
    )
    assert eng._maybe_rotate_to_mid(fake_state) is True
    assert eng._active_lane == "mid" and eng._lane_rotated is True
    # V4.6: Never rotate away from a side lane that already cracked Inhibitor turret (_P1_)
    eng._active_lane = "bot"
    eng._lane_rotated = False
    eng._dead_enemy_turrets = {"Turret_TChaos_L0_P3_1", "Turret_TChaos_L0_P2_2", "Turret_TChaos_L0_P1_3"}
    assert eng._maybe_rotate_to_mid(fake_state) is False
    # V4.6: Nexus-finish progress cap (0.955 on single Nexus turret or >=7 dead, 0.975 when both down)
    eng._dead_enemy_turrets.add("Turret_TChaos_L1_P4_4")
    assert eng._lane_turret_progress_cap("ORDER") == 0.955
    eng._dead_enemy_turrets.add("Turret_TChaos_L1_P5_5")
    assert eng._lane_turret_progress_cap("ORDER") == 0.975
    eng._dead_enemy_turrets = {
        "Turret_TChaos_L0_P3_1", "Turret_TChaos_L0_P2_2", "Turret_TChaos_L0_P1_3",
        "Turret_TChaos_L1_P3_4", "Turret_TChaos_L1_P2_5",
        "Turret_TChaos_L2_P3_6", "Turret_TChaos_L2_P2_7",
    }
    assert eng._lane_turret_progress_cap("ORDER") == 0.955
    assert eng._maybe_rotate_to_mid(fake_state) is False
    # V4.6: Late-game (>=900s) tightened burst damage check (8% / 150 HP even at 86% HP)
    assert eng._is_burst_hit(960.0, 160.0, 2200.0, 0.86) is True
    assert eng._is_burst_hit(300.0, 100.0, 1000.0, 0.75) is False
    assert eng._is_burst_hit(300.0, 130.0, 1000.0, 0.75) is True
    # Exercise match-end debounce branch directly (catches any LcuClient method name mismatch!)
    assert hasattr(eng._lcu, "get_phase")
    eng._in_match_flag = True
    eng._live_miss_streak = 3
    eng._match_max_game_time = 20.0
    eng._live.poll = lambda: None  # type: ignore[method-assign]
    eng._lcu.get_phase = lambda: "PreEndOfGame"  # type: ignore[method-assign]
    eng._run_loop_step()
    assert eng._in_match_flag is False and eng._snap.games_done == 0, "Short <45s dodge must not increment games_done"
    assert eng.toggle_pause_after_game() is True
    assert eng._snap.pause_after_game is True
    assert eng.toggle_pause_after_game() is False
    ann = match_monitor._annotate_frame(
        frame, input_driver.Rect(0, 0, 1280, 720), (640, 360), 1.5, "test", "STUCK"
    )
    assert ann.shape == frame.shape
    assert config_manager.BotConfig().enable_monitor is True
    assert config_manager.BotConfig().retreat_hp_ratio == 0.38
    # V4.6.1: Provider-level push status parsing (HTTP 200 business errors must NOT report success)
    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self.ok = 200 <= status_code < 300
            self._payload = payload
            self.text = str(payload)

        def json(self) -> dict:
            return self._payload

    ok_pp, _ = notifier.parse_provider_response("pushplus", _FakeResp(200, {"code": 200, "msg": "ok"}))
    bad_pp, msg_pp = notifier.parse_provider_response("pushplus", _FakeResp(200, {"code": 900, "msg": "token invalid"}))
    bad_fs, _ = notifier.parse_provider_response("feishu", _FakeResp(200, {"code": 19024, "msg": "keyword not match"}))
    ok_wc, _ = notifier.parse_provider_response("wecom", _FakeResp(200, {"errcode": 0, "errmsg": "ok"}))
    assert ok_pp is True and bad_pp is False and "900" in msg_pp and "token invalid" in msg_pp
    assert bad_fs is False and ok_wc is True
    new_cfg = config_manager.BotConfig(push_channel="pushplus", push_target="demo_tok")
    eng.reload_config(new_cfg)
    assert eng._notifier.channel == "pushplus" and eng._notifier.target == "demo_tok"
    # V4.7: In-game disconnect/freeze watchdog (90s static telemetry, 40s banner, >55m timeout) & LCU reconnect
    assert hasattr(eng._lcu, "reconnect")
    eng._freeze_sig = None
    eng._freeze_since = 0.0
    eng._reconnect_since = 0.0
    assert eng._check_in_game_freeze(fake_state, 100.0, reconnect_vis=None) is None
    assert eng._check_in_game_freeze(fake_state, 150.0, reconnect_vis=True) is None
    assert eng._check_in_game_freeze(fake_state, 165.0, reconnect_vis=None) is None  # None must keep timer
    assert eng._check_in_game_freeze(fake_state, 191.0, reconnect_vis=True) is not None
    eng._reconnect_since = 0.0
    assert eng._check_in_game_freeze(fake_state, 192.0, reconnect_vis=False) is not None  # >=90s frozen telemetry
    assert 'for step in ("p", "p2", "x", "p3")' in open("bot_engine.py", encoding="utf-8").read()
    # V4.8: Caitlyn E recoil-dash escape, immobile ADC set, enemy_dead_count field
    assert bot_engine.CHAMPION_ESCAPE_SPELLS.get(51) == ("E", "Q")
    assert 22 in bot_engine.IMMOBILE_ADC_IDS and 51 not in bot_engine.IMMOBILE_ADC_IDS
    assert fake_state.enemy_dead_count == 0 and fake_state.enemy_alive_count == 5
    # V4.9: Own-base defense state machine (P1/P4/P5 triggers defense; open enemy Nexus cancels it) & direct turret click
    eng._dead_enemy_turrets.clear()
    eng._dead_own_turrets.clear()
    eng._seen_turret_events.clear()
    eng._base_defense_until = 0.0
    eng._sync_turret_kills("ORDER", ("Turret_TOrder_L1_P3_111",))
    assert eng._is_base_defense_active("ORDER") is False, "Own outer turret must not trigger base defense"
    eng._sync_turret_kills("ORDER", ("Turret_TOrder_L1_P1_222",))
    assert eng._is_base_defense_active("ORDER") is True
    assert eng._base_defense_progress("ORDER") == 0.24
    eng._sync_turret_kills("ORDER", ("Turret_TOrder_L1_P4_333",))
    assert eng._base_defense_progress("ORDER") == 0.15
    eng._dead_enemy_turrets.update({"Turret_TChaos_L1_P4_444", "Turret_TChaos_L1_P5_555"})
    assert eng._is_base_defense_active("ORDER") is False, "Open enemy Nexus must override base defense"
    assert 'button="right", jitter=3)' in open("bot_engine.py", encoding="utf-8").read()
    # V4.10: LCU deadlock HTTP-fail circuit breaker & consecutive loading-hang breaker
    wd = watchdog.BotWatchdog(loading_timeout=10.0)
    wd.consecutive_load_kills = 2
    assert wd.should_trip_load_breaker() is None
    wd.consecutive_load_kills = 3
    assert wd.should_trip_load_breaker() is not None
    wd.reset_live_ok()
    assert wd.should_trip_load_breaker() is None
    wd.reset_phase("InProgress")
    wd.consecutive_load_kills = 1
    wd.reset_phase("PreEndOfGame")
    assert wd.consecutive_failed_matches == 1 and wd.should_trip_load_breaker() is None
    wd.reset_phase("InProgress")
    wd.consecutive_load_kills = 1
    wd.reset_phase("None")
    assert wd.consecutive_failed_matches == 2 and wd.should_trip_load_breaker() is not None
    wd.reset_live_ok()
    assert wd.should_trip_load_breaker() is None

    # Deadlocked LCU (connect() returns endpoint, get_phase() returns None) must NEVER call create_coop_lobby and MUST auto-pause at 15
    create_calls: list[str] = []
    eng._paused = False
    eng._lcu_http_fail_streak = 0
    eng._lcu.connect = lambda: lcu.LcuEndpoint(pid=999, port=50227, token="t")  # type: ignore[method-assign]
    eng._lcu.get_phase = lambda: None  # type: ignore[method-assign]
    eng._lcu.create_coop_lobby = lambda diff: (create_calls.append(diff) or (False, 870))  # type: ignore[method-assign]
    for _ in range(15):
        eng._tick_lobby()
    assert len(create_calls) == 0, "Deadlocked LCU (phase=None) must never spam create_coop_lobby"
    assert eng._paused is True and eng._snap.paused is True and eng._snap.lcu_connected is False

    # V4.10.1: Exact-slot Triple Tonic / elixir / biscuit / HP potion usage (slot 3 -> key '5', NEVER '4'!)
    tapped: list[str] = []

    class _MockInp:
        def tap_key(self, k: str, hold: float = 0.05) -> None:
            tapped.append(k)

    eng._inp = _MockInp()  # type: ignore[assignment]
    eng._last_elixir_time = 0.0
    eng._last_potion_time = 0.0
    eng._skill_elixir_consumed = False
    tonic_state = live_data.LiveGameState(
        game_time=720.0, game_mode="SWIFTPLAY", team="ORDER", champion_name="Caitlyn",
        hp=1168.0, max_hp=1168.0, mana=400.0, max_mana=400.0, level=9, gold=340.0,
        is_dead=False, ability_levels={"Q": 5, "W": 2, "E": 1, "R": 1}, item_count=6,
        consumables=(
            live_data.ConsumableItem(slot=2, item_id=2055, display_name="控制守卫", can_use=True),
            live_data.ConsumableItem(slot=3, item_id=2152, display_name="原力合剂", can_use=True),
        ),
    )
    assert eng._use_consumables(tonic_state, 100.0) is True
    assert tapped == ["5"], f"Slot 3 Force Elixir must press key '5', got {tapped}"
    tapped.clear()
    skill_elixir_state = live_data.LiveGameState(
        game_time=800.0, game_mode="SWIFTPLAY", team="ORDER", champion_name="Caitlyn",
        hp=1200.0, max_hp=1200.0, mana=400.0, max_mana=400.0, level=9, gold=500.0,
        is_dead=False, ability_levels={"Q": 5, "W": 2, "E": 1, "R": 1}, item_count=6,
        consumables=(live_data.ConsumableItem(slot=4, item_id=2150, display_name="技能合剂", can_use=True),),
    )
    assert eng._effective_unspent_skill_points(skill_elixir_state) == 0
    assert eng._use_consumables(skill_elixir_state, 105.0) is True
    assert tapped == ["6"] and eng._skill_elixir_consumed is True
    assert eng._effective_unspent_skill_points(skill_elixir_state) == 1
    tapped.clear()
    biscuit_state = live_data.LiveGameState(
        game_time=500.0, game_mode="SWIFTPLAY", team="ORDER", champion_name="Caitlyn",
        hp=1000.0, max_hp=1000.0, mana=400.0, max_mana=400.0, level=6, gold=500.0,
        is_dead=False, ability_levels={"Q": 3, "W": 1, "E": 1, "R": 1}, item_count=5,
        consumables=(live_data.ConsumableItem(slot=5, item_id=2010, display_name="永续意志饼干", can_use=True),),
    )
    assert eng._use_consumables(biscuit_state, 110.0) is True
    assert tapped == ["7"], f"Slot 5 Biscuit must press key '7' to free slot, got {tapped}"
    tapped.clear()
    hp_pot_state = live_data.LiveGameState(
        game_time=700.0, game_mode="SWIFTPLAY", team="ORDER", champion_name="Caitlyn",
        hp=550.0, max_hp=1000.0, mana=400.0, max_mana=400.0, level=7, gold=500.0,
        is_dead=False, ability_levels={"Q": 4, "W": 1, "E": 1, "R": 1}, item_count=4,
        consumables=(live_data.ConsumableItem(slot=2, item_id=2003, display_name="生命药水", can_use=True),),
    )
    assert eng._use_consumables(hp_pot_state, 130.0) is True
    assert tapped == ["3"], f"Slot 2 HP Potion must press key '3', got {tapped}"

    # V4.11: Early mid-T2 base defense & auto-rotate to mid + 1-turret 11m mid rotation + damaged turret detection
    dmg_tower = np.full((720, 1280, 3), (80, 80, 80), dtype=np.uint8)
    cv2.rectangle(dmg_tower, (520, 120), (690, 133), (15, 15, 15), -1)
    cv2.rectangle(dmg_tower, (520, 120), (595, 133), (20, 30, 200), -1)
    partial_t = vision.detect_enemy_targets(dmg_tower)
    assert len(partial_t) == 1 and partial_t[0].kind == "turret" and partial_t[0].x == 605

    eng._dead_own_turrets.clear()
    eng._dead_enemy_turrets.clear()
    eng._seen_turret_events.clear()
    eng._base_defense_until = 0.0
    eng._active_lane = "bot"
    eng._lane_rotated = False
    eng._sync_turret_kills("ORDER", ("Turret_TOrder_L1_P2_999_0",))
    assert eng._is_base_defense_active("ORDER") is True
    assert eng._active_lane == "mid" and eng._lane_rotated is True

    # V4.11: 1 side-turret down at 11m triggers mid rotation
    eng._active_lane = "bot"
    eng._lane_rotated = False
    eng._dead_enemy_turrets = {"Turret_TChaos_L0_P3_1"}
    rot_state = live_data.LiveGameState(
        game_time=670.0, game_mode="CLASSIC", team="ORDER", champion_name="Tristana",
        hp=1000.0, max_hp=1000.0, mana=300.0, max_mana=400.0, level=10, gold=500.0,
        is_dead=False, ability_levels={"Q": 3, "W": 1, "E": 5, "R": 1}, item_count=3,
    )
    assert eng._maybe_rotate_to_mid(rot_state) is True
    assert eng._active_lane == "mid"
    print("[PASS] Watchdog, V4.11 autonomous lane, demolish siege, early mid defense, shop & monitor verified")


if __name__ == "__main__":
    main()
