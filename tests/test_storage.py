import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import bot_engine
from config_manager import BotConfig, load_config, merge_config, save_config
from local_files import reverse_lines
import notifier
from telemetry import TelemetryRecorder
from web_console import WebConsoleServer, HTML_PAGE


class LocalFilesTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "config.json"

    def test_utf8_split_across_buffer_boundary(self):
        self.path.write_bytes("首行\r\n\n第二行\n\n结尾".encode())
        for size in (1, 3, 16, 16384):
            self.assertEqual(list(reverse_lines(self.path, size)), ["结尾", "第二行", "首行"])

    def test_unknown_and_invalid_setting_types(self):
        for data in ([], {"enable_monitor": 0}, {"lane": "left"}, {"difficulty": "hard"},
                     {"potion_hp_ratio": float("nan")}, {"retreat_hp_ratio": 1.1},
                     {"web_console_port": 66000}, {"max_games": True}, {"target_pass_level": -1},
                     {"preferred_champions": [True]}, {"preferred_champions": []}, {"unknown": 1}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                merge_config(BotConfig(), data)

    def test_bad_json_not_replaced_with_defaults(self):
        self.path.write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            load_config(self.path)
        self.assertEqual(self.path.read_bytes(), b"{")

    def test_atomic_save_rejects_failure_without_leftovers(self):
        original = BotConfig(max_games=7, client_launch_path="本地路径")
        save_config(original, self.path)
        with patch("local_files.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                save_config(BotConfig(max_games=9), self.path)
        self.assertEqual(load_config(self.path), original)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_recent_valid_rows_only_and_no_private_settings(self):
        log = self.root / "telemetry.jsonl"
        out = self.root / "report.md"
        rec = TelemetryRecorder(str(log), str(out))
        for name, win in (("skipthis", True), ("second", False), ("last", None)):
            rec.start_match(name, True, "bot")
            rec.finish_match(300, win)
        with log.open("a", encoding="utf-8") as fh:
            fh.write('42\n{"deaths": "oops", "duration_sec": 1}\n{"partial"')
        config = asdict(BotConfig(push_target="demo-private-value", client_launch_path="personal-path"))
        config["future_setting"] = "should-stay-private"
        rec.export_ai_review_bundle(2, config)
        report = out.read_text(encoding="utf-8")
        for value in ("skipthis", "demo-private-value", "personal-path", "should-stay-private"):
            self.assertNotIn(value, report)
        self.assertLess(report.index("second"), report.index("last"))
        self.assertIn("0/1", report)
        self.assertIn("未知 1 局", report)
        self.assertEqual(rec.export_ai_review_bundle(0), "")

    def test_delayed_finish_cannot_change_next_match(self):
        log = self.root / "telemetry.jsonl"
        rec = TelemetryRecorder(str(log))
        rec.start_match("first", True, "top")
        old = rec.current
        rec.start_match("second", True, "bot")
        rec.finish_match(405, False, match=old)
        self.assertEqual(json.loads(log.read_text(encoding="utf-8"))["champion"], "first")
        self.assertEqual(rec.current.duration_sec, 0)
        self.assertIsNone(rec.current.win)

    def test_network_failure_message_does_not_repeat_target(self):
        service = notifier.PushNotifier("feishu", "https://example.invalid/test-private")
        with patch.object(notifier.requests, "post", side_effect=OSError("test-private")):
            ok, detail = service.send_test_message()
        self.assertFalse(ok)
        self.assertNotIn("test-private", detail)


class ConsoleTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "config.json")
        app = patch("config_manager.get_app_dir", return_value=folder.name)
        app.start()
        self.addCleanup(app.stop)
        self.initial = BotConfig(push_target="local-only", push_channel="pushplus", max_games=8,
                                 auto_shutdown_on_done=True, client_launch_path="private-path")
        save_config(self.initial)
        self.engine = bot_engine.CoopBotEngine(Mock(), Mock(), Mock())
        server = WebConsoleServer(self.engine, 0, host="127.0.0.1")
        server.start()
        self.addCleanup(server.stop)
        self.port = server._server.server_port

    def request(self, payload=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            if payload is None:
                conn.request("GET", "/api/config")
            else:
                conn.request("POST", "/api/config", json.dumps(payload))
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def test_settings_output_and_patch(self):
        self.assertIn(r".join('\n')", HTML_PAGE)
        status, cfg = self.request()
        self.assertEqual(status, 200)
        for key in ("push_channel", "push_target", "client_launch_path", "auto_shutdown_on_done"):
            self.assertIn(key, cfg)
        self.assertEqual(self.request({"lane": "mid"})[0], 200)
        updated = load_config()
        self.assertEqual(updated, self.engine._config)
        self.assertEqual(updated.lane, "mid")
        self.assertEqual(updated.push_target, "local-only")
        self.assertTrue(updated.auto_shutdown_on_done)
        self.assertEqual(updated.max_games, 8)

    def test_invalid_payload_or_write_error_keeps_runtime_and_disk(self):
        for obj in ({"lane": "wrong"}, {"unknown_key": 1}, [1, 2], {"max_games": "2"}):
            self.assertEqual(self.request(obj)[0], 400)
        with patch("local_files.os.replace", side_effect=PermissionError):
            self.assertEqual(self.request({"lane": "top"})[0], 500)
        self.assertEqual(self.engine._config, self.initial)
        self.assertEqual(load_config(), self.initial)

    def test_concurrent_partial_saves(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            updates = ({"lane": "top"}, {"max_games": 4}, {"auto_buy": False})
            self.assertTrue(all(code == 200 for code, _ in pool.map(self.request, updates)))
        self.assertEqual(self.engine._config, load_config())
        self.assertEqual(self.engine._config.lane, "top")
        self.assertEqual(self.engine._config.max_games, 4)
        self.assertFalse(self.engine._config.auto_buy)
