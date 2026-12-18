"""Generated images only. No screen capture, clicks, or game connection."""
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np

import bot_engine
from config_manager import BotConfig
from input_driver import Rect
import vision

RED = (20, 30, 200)
DARK = (15, 15, 15)
RECT = Rect(0, 0, 1280, 720)


def bar(frame, x, y, w, h, color):
    scale = frame.shape[1] / 1280
    frame[int(y*scale):int((y+h)*scale), int(x*scale):int((x+w)*scale)] = color


def tower(width=76, resolution=1280, noisy=False):
    size = (resolution, resolution * 9 // 16)
    if noisy:
        rng = np.random.default_rng(156)
        frame = cv2.resize(rng.integers(45, 153, (36, 64, 3), dtype=np.uint8), size)
    else:
        frame = np.full((size[1], size[0], 3), 120, dtype=np.uint8)
    bar(frame, 380, 112, 170, 14, DARK)
    bar(frame, 380, 112, width, 14, RED)
    return frame


class VisionTests(TestCase):
    def test_partial_bar_uses_whole_frame_center_at_three_resolutions(self):
        for w in (960, 1280, 1920):
            for fill in (62, 76, 107, 117, 170):
                with self.subTest(width=w, fill=fill):
                    frame = tower(fill, w)
                    view = vision.analyze_lane_frame(frame)
                    self.assertTrue(view.tower_visible)
                    self.assertEqual([t.kind for t in view.targets], ["turret"])
                    self.assertAlmostEqual(view.targets[0].x, 465 * w / 1280, delta=2)
                    self.assertEqual(vision.detect_enemy_targets(frame), list(view.targets))
                    self.assertEqual(vision.detect_enemy_tower_visible(frame), view.tower_visible)
                    self.assertEqual(view.combat_targets(w, len(frame)), vision.detect_combat_skill_targets(frame))

    def test_bar_touching_red_terrain(self):
        for w in (1280, 1920):
            for fill in (76, 170):
                view = vision.analyze_lane_frame(tower(fill, w, noisy=True))
                self.assertTrue(view.tower_visible)
                self.assertEqual(sum(t.kind == "turret" for t in view.targets), 1)
                self.assertFalse(any(t.kind == "champion" for t in view.targets))

    def test_level_badge_veto(self):
        frame = tower()
        bar(frame, 364, 108, 16, 22, DARK)
        bar(frame, 370, 115, 5, 8, (220, 220, 220))
        view = vision.analyze_lane_frame(frame)
        self.assertFalse(view.tower_visible)
        self.assertEqual([t.kind for t in view.targets], ["champion"])

    def test_no_tail_on_flat_black_or_blue_shadow(self):
        for background in (DARK, (35, 15, 6), (120, 120, 120)):
            frame = np.full((720, 1280, 3), background, dtype=np.uint8)
            bar(frame, 380, 112, 76, 14, RED)
            self.assertFalse(vision.detect_enemy_tower_visible(frame))
            self.assertEqual(vision.detect_enemy_targets(frame)[0].kind, "champion")

    def test_hud_and_small_frame(self):
        frame = np.full((720, 1280, 3), 120, np.uint8)
        for x, y in ((18, 95), (1100, 502), (301, 660), (1040, 38)):
            bar(frame, x, y, 170, 14, RED)
        for capture in (frame, frame[:180, :150]):
            view = vision.analyze_lane_frame(capture)
            self.assertFalse(view.tower_visible)
            self.assertEqual(view.targets, ())

    def test_single_hsv_pass_and_immutable_input(self):
        frame = tower()
        bar(frame, 300, 320, 45, 6, (220, 180, 20))
        bar(frame, 340, 390, 45, 6, (220, 180, 20))
        before = frame.copy()
        with patch.object(cv2, "cvtColor", wraps=cv2.cvtColor) as convert:
            result = vision.analyze_lane_frame(frame)
            self.assertEqual(1, convert.call_count)
        self.assertEqual(result.ally_count, 2)
        np.testing.assert_array_equal(before, frame)

    def test_guard_cache_expires_with_frame(self):
        f = tower()
        with patch.object(vision, "detect_shop_bounds", wraps=vision.detect_shop_bounds) as shop:
            checks = vision.FrameChecks(f)
            self.assertFalse(checks.shop_open)
            self.assertFalse(checks.reconnect_visible)
            self.assertFalse(checks.esc_open)
            self.assertIsNone(checks.popup_button(RECT))
            self.assertEqual(shop.call_count, 1)
            self.assertFalse(vision.FrameChecks(f.copy()).shop_open)
            self.assertEqual(shop.call_count, 2)

    def test_shop_prevents_actions(self):
        f = np.full((720, 1280, 3), (30, 22, 14), dtype=np.uint8)
        for x in (88, 1049):
            bar(f, x, 25, 2, 635, (45, 95, 120))
        bar(f, 420, 330, 170, 14, RED)
        view = vision.analyze_lane_frame(f)
        self.assertTrue(view.shop_open)
        self.assertFalse(view.targets)
        self.assertFalse(view.tower_visible)

    def test_capture_backend_init_failure_reaches_fallback(self):
        with patch.object(vision, "_get_mss", side_effect=OSError), patch.object(
            vision.ImageGrab, "grab", return_value=np.full((720, 1280, 3), 126, np.uint8)
        ) as fallback:
            self.assertEqual(vision.capture_window(RECT).shape, (720, 1280, 3))
            fallback.assert_called_once()


class EngineTests(TestCase):
    def setUp(self):
        self.device = Mock()
        with patch.object(bot_engine, "load_config", return_value=BotConfig()):
            self.engine = bot_engine.CoopBotEngine(Mock(), Mock(), self.device)
        self.engine._live = Mock()

    def test_no_commands_without_image(self):
        self.engine._execute_autonomous_lane_cycle(RECT, Mock(team="ORDER"), None)
        self.assertFalse(self.device.mock_calls)

    def test_stop_during_hotkey_check(self):
        self.engine._poll_hotkeys = self.engine._stop_ev.set
        self.engine._run_loop_step()
        self.engine._live.poll.assert_not_called()

    def test_pause_during_request(self):
        def pause():
            self.engine._paused = True
            return Mock()
        self.engine._live.poll.side_effect = pause
        self.engine._poll_hotkeys = Mock()
        self.engine._tick_in_game = Mock()
        self.engine._run_loop_step()
        self.engine._tick_in_game.assert_not_called()

    def test_no_extra_target_switch_after_tower_action(self):
        f = tower()
        for x in (275, 360):
            bar(f, x, 350, 45, 6, (220, 180, 20))
        for x in (435, 730):
            bar(f, x, 230, 40, 6, RED)
        engine = self.engine
        engine._try_cast_tower_spell = Mock()
        engine._maybe_cast_lane_spell = Mock()
        engine._autonomous_wait = Mock(return_value=False)
        engine._current_champ_id = Mock(return_value=51)
        state = Mock(team="ORDER", hp_ratio=1.0, attack_range=550, enemy_dead_count=0)
        with patch.object(bot_engine, "append_action_trace"):
            engine._execute_autonomous_lane_cycle(RECT, state, f)
        engine._try_cast_tower_spell.assert_called_once()
        engine._maybe_cast_lane_spell.assert_not_called()
        self.device.click.assert_called_once()
