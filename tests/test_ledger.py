"""Replay de-identified durations and BXP deltas from the two supplied reports."""
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ops import rift_monitor
from ops.xp_tracker import XPTracker


def snapshot(bxp, gid, duration=600, start=0):
    return {
        "ts": "2026-12-17 04:01:02",
        "epoch": start,
        "pass": {"level": bxp // 500, "xp": bxp % 500, "abs_bxp": bxp, "total_xp": 500},
        "summoner": {"level": 70, "xp": 220, "xp_cap": 3000},
        "latest_match": {"game_id": gid, "duration_sec": duration, "win": True},
    }


class LedgerTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.ledger = XPTracker(self.root, {}, {})
        self.ledger.day_baseline = snapshot(500, 10)
        self.ledger.latest_snap = self.ledger.day_baseline

    def test_attachment_rows_reconcile(self):
        with Path(__file__).with_name("ledger_rows.csv").open(encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 83)
        for day, n, delta, pure, missions, difference, rate in (
            ("2026-12-16", 61, 2328, 1591, 600, 137, 1.565),
            ("2026-12-17", 22, 2148, 703, 1400, 45, 1.555),
        ):
            self.ledger.matches = [
                {"win": row["win"] == "1", "duration_sec": int(row["duration_sec"]),
                 "pure_match_bxp": int(row["pure"]), "delta_bxp_total": int(row["total"]),
                 "mission_bxp": int(row["mission"])}
                for row in rows if row["day"] == day
            ]
            self.ledger.latest_snap = snapshot(500 + delta, 100)
            s = self.ledger.build_summary()
            self.assertEqual(s["matches_recorded"], n)
            self.assertEqual(s["total_bxp_day"], delta)
            self.assertEqual(s["pure_match_bxp_day"], pure)
            self.assertEqual(s["mission_bxp_day"], missions)
            self.assertEqual(s["unattributed_bxp_day"], difference)
            self.assertEqual(s["overall_pure_bxp_per_min"], rate)
            self.assertLessEqual(min(s["win_pure_bxp_per_min"], s["loss_pure_bxp_per_min"]), rate)
            self.assertGreaterEqual(max(s["win_pure_bxp_per_min"], s["loss_pure_bxp_per_min"]), rate)

    def test_delayed_or_missing_duration_not_counted_in_rates(self):
        self.ledger.latest_snap = snapshot(552, 13)
        self.ledger.matches = [
            dict(win=True, duration_sec=600, pure_match_bxp=20, delta_bxp_total=20, wall_sec=720),
            dict(win=False, duration_sec=600, pure_match_bxp=-5, delta_bxp_total=15,
                 mission_bxp=20, delayed_sync=True, wall_sec=610),
            dict(win=True, duration_sec=0, pure_match_bxp=17, delta_bxp_total=17, wall_sec=300)
        ]
        s = self.ledger.snapshot_api()["summary"]
        self.assertEqual(s["pure_match_bxp_day"], 20)
        self.assertEqual(s["unattributed_bxp_day"], 12)
        self.assertEqual(s["overall_pure_bxp_per_min"], 2.0)
        self.assertEqual(s["wins_clean"], 1)
        self.assertIsNone(s["loss_pure_bxp_per_min"])
        self.assertEqual(s["pure_bxp_per_wall_hr"], 100.0)

    def test_skip_missing_or_stale_id(self):
        for gid in (0, 10):
            self.assertIsNone(self.ledger._record_match_diff(
                self.ledger.day_baseline, snapshot(530, gid, start=660), 1))
        self.assertEqual(self.ledger.matches, [])

    def test_disk_error_is_retryable(self):
        after = snapshot(530, 11, start=660)
        with patch.object(self.ledger, "_append_jsonl", side_effect=OSError):
            with self.assertRaises(OSError):
                self.ledger._record_match_diff(self.ledger.day_baseline, after, 1)
        self.assertEqual(self.ledger.matches, [])
        self.assertIsNotNone(self.ledger._record_match_diff(self.ledger.day_baseline, after, 1))

    def test_torn_record_and_duplicates_survive_restart(self):
        first = self.ledger.day_baseline
        self.ledger._append_jsonl({"kind": "baseline", "snapshot": {"pass": {}}})
        self.ledger._append_jsonl({"kind": "baseline", "snapshot": first})
        after = snapshot(530, 11, start=660)
        rec = self.ledger._record_match_diff(first, after, 1)
        self.ledger._append_jsonl(rec)
        with open(self.ledger._ledger_path(), "ab") as f:
            f.write(b'\n{"invalid":2}\n{"kind":"match"}\n{"torn":')
        self.ledger._record_match_diff(after, snapshot(550, 12, start=1300), 2)
        reloaded = XPTracker(self.root, {}, {})
        self.assertEqual([m["game_id"] for m in reloaded.matches], [11, 12])
        s = reloaded.build_summary()
        self.assertEqual(s["pure_match_bxp_day"], 50)
        self.assertEqual(s["unattributed_bxp_day"], 0)
        self.assertIn("未归因差额", Path(reloaded.write_summary_md()).read_text(encoding="utf-8"))

    def test_monitor_snapshot_preserves_vm_push_inheritance(self):
        with patch.object(rift_monitor, "DATA_ROOT", self.root), patch.object(
            rift_monitor, "load_settings", return_value=dict(rift_monitor.DEFAULT_SETTINGS,
                                                            push_channel="", push_target="")
        ), patch.object(rift_monitor, "load_vm_config", return_value={}):
            daemon = rift_monitor.RiftMonitorDaemon()
            daemon.vm_push_channel = "pushplus"
            daemon.vm_push_target = "vm-inherited-token"
            self.assertEqual(daemon._effective_push(), ("pushplus", "vm-inherited-token"))
            snapshot_data = daemon.snapshot_state()
            self.assertTrue(snapshot_data["vm_push_configured"])
            self.assertEqual(snapshot_data["vm_push_channel"], "pushplus")
