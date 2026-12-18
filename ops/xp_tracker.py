"""Exact Battle Pass (BXP) & Summoner Account XP ledger via read-only VM LCU API.

Runs on the host machine inside ops/rift_monitor.py (or standalone CLI).
Zero modifications to RiftAssist.exe or game memory.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import math
import os
import subprocess
import threading
import time
from typing import Any, Callable

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_SEP_SUMMONER = "<<<RIFT_XP_SUMMONER>>>"
_SEP_EVENTS = "<<<RIFT_XP_EVENTS>>>"
_SEP_PASS_XP = "<<<RIFT_XP_PASS>>>"
_SEP_MATCHES = "<<<RIFT_XP_MATCHES>>>"
_SEP_MISSIONS = "<<<RIFT_XP_MISSIONS>>>"


def _now_dt() -> dt.datetime:
    return dt.datetime.now()


def _now_str() -> str:
    return _now_dt().strftime("%Y-%m-%d %H:%M:%S")


def _safe_json(raw: str) -> Any:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _calc_account_xp_delta(before: dict[str, Any], after: dict[str, Any]) -> int:
    lvl_b = int(before.get("level", 0) or 0)
    lvl_a = int(after.get("level", 0) or 0)
    xp_b = int(before.get("xp", 0) or 0)
    xp_a = int(after.get("xp", 0) or 0)
    cap_b = int(before.get("xp_cap", 0) or 0)
    if lvl_a == lvl_b:
        return xp_a - xp_b
    if lvl_a == lvl_b + 1 and cap_b > 0:
        return max(0, cap_b - xp_b) + xp_a
    if lvl_a > lvl_b and cap_b > 0:
        return max(0, cap_b - xp_b) + (lvl_a - lvl_b - 1) * cap_b + xp_a
    return 0


def _extract_completed_bxp_missions(missions_raw: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(missions_raw, list):
        return out
    for m in missions_raw:
        if not isinstance(m, dict) or m.get("status") != "COMPLETED":
            continue
        bxp = 0
        for r in m.get("rewards") or []:
            if not isinstance(r, dict):
                continue
            desc = str(r.get("description") or "")
            if "通行证经验" in desc or "BXP" in desc.upper():
                bxp += int(r.get("quantity", 0) or 0)
        if bxp <= 0:
            continue
        mid = str(m.get("id") or "")
        cdate = int(m.get("completedDate", 0) or 0)
        key = f"{mid}:{cdate}"
        title = str(m.get("title") or "").strip()
        if not title:
            objs = m.get("objectives") or []
            if objs and isinstance(objs[0], dict):
                title = str(objs[0].get("description") or "").strip()[:48]
        out[key] = {
            "id": mid,
            "title": title or "通行证任务",
            "bxp": bxp,
            "completed_date": cdate,
        }
    return out


def _pick_active_pass_event(events_raw: Any) -> tuple[str, str]:
    if not isinstance(events_raw, list):
        return "", ""
    # Prefer standard season battle pass with battleExpIcon and non-DemaciaPass type
    for ev in events_raw:
        if not isinstance(ev, dict):
            continue
        info = ev.get("eventInfo") or {}
        eid = str(ev.get("eventId") or info.get("eventId") or "")
        etype = str(info.get("eventType") or "")
        icon = str(info.get("battleExpIcon") or "")
        name = str(info.get("eventName") or "")
        if eid and icon and etype != "kDemaciaPass":
            return eid, name
    for ev in events_raw:
        if not isinstance(ev, dict):
            continue
        info = ev.get("eventInfo") or {}
        eid = str(ev.get("eventId") or info.get("eventId") or "")
        name = str(info.get("eventName") or "")
        if eid and info.get("eventType") != "kDemaciaPass":
            return eid, name
    return "", ""


def _parse_latest_match(hist_raw: Any) -> dict[str, Any] | None:
    if not isinstance(hist_raw, dict):
        return None
    games = (hist_raw.get("games") or {}).get("games") or []
    if not games:
        return None
    # Sort newest first by gameCreation
    games_sorted = sorted(games, key=lambda g: int(g.get("gameCreation", 0) or 0), reverse=True)
    g = games_sorted[0]
    parts = g.get("participants") or []
    my_p = parts[0] if parts else {}
    stp = my_p.get("stats") or {}
    return {
        "game_id": int(g.get("gameId", 0) or 0),
        "game_creation": int(g.get("gameCreation", 0) or 0),
        "duration_sec": int(g.get("gameDuration", 0) or 0),
        "queue_id": int(g.get("queueId", 0) or 0),
        "champion_id": int(my_p.get("championId", 0) or 0),
        "win": bool(stp.get("win", False)),
        "kills": int(stp.get("kills", 0) or 0),
        "deaths": int(stp.get("deaths", 0) or 0),
        "assists": int(stp.get("assists", 0) or 0),
        "cs": int(stp.get("totalMinionsKilled", 0) or 0) + int(stp.get("neutralMinionsKilled", 0) or 0),
    }


def _valid_snapshot(snap: Any) -> bool:
    if not isinstance(snap, dict):
        return False
    for section, keys in (("pass", ("level", "xp", "total_xp", "abs_bxp")),
                          ("summoner", ("level", "xp", "xp_cap"))):
        data = snap.get(section)
        if not isinstance(data, dict) or any(type(data.get(k)) is not int for k in keys):
            return False
    return snap["pass"]["total_xp"] > 0


class XPTracker:
    """Tracks per-match & daily exact Battle Pass BXP and Summoner Account XP."""

    def __init__(
        self,
        data_root: str,
        vm_cfg: dict[str, Any],
        champion_names: dict[int, str],
        event_cb: Callable[[str, str], None] | None = None,
        auto_claim_cb: Callable[[], bool] | None = None,
    ) -> None:
        self.data_root = data_root
        self.vm_cfg = vm_cfg
        self.champion_names = champion_names
        self._event_cb = event_cb
        self._auto_claim_cb = auto_claim_cb
        self._lock = threading.RLock()

        self._lcu_port = ""
        self._lcu_tok = ""
        self._pass_event_id = ""
        self._pass_event_name = ""

        self._current_day = ""
        self.day_baseline: dict[str, Any] | None = None
        self.pre_match_snap: dict[str, Any] | None = None
        self.latest_snap: dict[str, Any] | None = None
        self.matches: list[dict[str, Any]] = []
        self._recorded_game_ids: set[int] = set()
        self._capture_busy = False
        self._last_end_trigger_mono = 0.0
        self.claimed_count_today = 0
        self.claimed_be_today = 0
        self.last_be_balance: int | None = None

        self._ensure_day_loaded()

    def _emit(self, level: str, msg: str) -> None:
        if self._event_cb:
            try:
                self._event_cb(level, msg)
            except Exception:
                pass

    def _day_dir(self, day_str: str | None = None) -> str:
        d = os.path.join(self.data_root, day_str or _now_dt().strftime("%Y-%m-%d"))
        os.makedirs(d, exist_ok=True)
        return d

    def _ledger_path(self, day_str: str | None = None) -> str:
        return os.path.join(self._day_dir(day_str), "xp_ledger.jsonl")

    def _summary_path(self, day_str: str | None = None) -> str:
        return os.path.join(self._day_dir(day_str), "xp_summary.md")

    def _ensure_day_loaded(self) -> None:
        today = _now_dt().strftime("%Y-%m-%d")
        with self._lock:
            if self._current_day == today:
                return
            self._current_day = today
            self.day_baseline = None
            self.pre_match_snap = None
            self.latest_snap = None
            self.matches = []
            self._recorded_game_ids = set()
            self.claimed_count_today = 0
            self.claimed_be_today = 0

            lp = self._ledger_path(today)
            if not os.path.isfile(lp):
                return
            try:
                with open(lp, "r", encoding="utf-8", errors="ignore") as f:
                    for lineno, raw in enumerate(f, 1):
                        if not raw.strip():
                            continue
                        try:
                            rec = json.loads(raw)
                            if not isinstance(rec, dict):
                                raise ValueError()
                            kind = rec.get("kind")
                            if kind == "baseline" and not _valid_snapshot(rec.get("snapshot")):
                                raise ValueError()
                            if kind == "match":
                                gid = int(rec.get("game_id", 0) or 0)
                                if gid > 0 and gid in self._recorded_game_ids:
                                    continue
                                for key in ("duration_sec", "pure_match_bxp", "delta_bxp_total",
                                            "mission_bxp", "delta_acc_xp", "idx"):
                                    if type(rec.get(key)) is not int:
                                        raise ValueError()
                                for key in ("ts", "duration_str", "champion", "pass_before", "pass_after"):
                                    if not isinstance(rec.get(key), str):
                                        raise ValueError()
                                if type(rec.get("win")) is not bool:
                                    raise ValueError()
                                rec["wall_sec"] = float(rec.get("wall_sec") or 0)
                                rec["pure_bxp_per_min"] = float(rec.get("pure_bxp_per_min") or 0)
                                if not all(math.isfinite(rec[k]) for k in ("wall_sec", "pure_bxp_per_min")):
                                    raise ValueError()
                                names = rec.get("mission_names") or []
                                if not isinstance(names, list) or any(not isinstance(n, str) for n in names):
                                    raise ValueError()
                        except (ValueError, TypeError, OverflowError):
                            self._emit("WARN", f"[经验账本] 跳过损坏的第 {lineno} 行")
                            continue
                        if kind == "baseline" and self.day_baseline is None:
                            self.day_baseline = rec.get("snapshot")
                            self.latest_snap = rec.get("snapshot")
                        elif kind == "match":
                            self.matches.append(rec)
                            if gid > 0:
                                self._recorded_game_ids.add(gid)
                            if _valid_snapshot(rec.get("after_snapshot")):
                                self.latest_snap = rec["after_snapshot"]
            except Exception as exc:
                self._emit("WARN", f"[经验账本] 读取当日账本失败: {exc}")

    # ---------------- SSH + LCU Single-Shot Reader ----------------

    def _ssh_run(self, remote_cmd: str, timeout: int = 22) -> tuple[int, str, str]:
        key = self.vm_cfg.get("key_path", os.path.expanduser("~/.ssh/rift_vm_ed25519"))
        user = self.vm_cfg.get("vm_user", "Administrator")
        ip = self.vm_cfg.get("vm_ip", "192.168.1.8")
        port = str(self.vm_cfg.get("ssh_port", 22))
        p = subprocess.run(
            [
                "ssh.exe", "-i", key, "-p", port,
                "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=8",
                f"{user}@{ip}",
                remote_cmd,
            ],
            capture_output=True,
            timeout=timeout,
            creationflags=_NO_WINDOW,
        )
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("gbk", "replace")

    def _ssh_ps(self, ps_code: str, timeout: int = 22) -> tuple[int, str, str]:
        enc = base64.b64encode(ps_code.encode("utf-16le")).decode("ascii")
        return self._ssh_run(f"powershell.exe -NoProfile -EncodedCommand {enc}", timeout=timeout)

    def _refresh_lcu_creds(self) -> bool:
        rc, out, _ = self._ssh_ps(
            "$ux=Get-CimInstance Win32_Process -Filter \"Name='LeagueClientUx.exe'\";"
            "$p=if($ux -and $ux.CommandLine -match '--app-port=(\\d+)'){$Matches[1]}else{''};"
            "$t=if($ux -and $ux.CommandLine -match '--remoting-auth-token=([^\\s\"]+)'){$Matches[1]}else{''};"
            "Write-Output \"$p|$t\"",
            timeout=15,
        )
        if rc != 0 or "|" not in out:
            return False
        line = out.strip().splitlines()[-1]
        port, tok = line.split("|", 1)
        if port.strip() and tok.strip():
            self._lcu_port = port.strip()
            self._lcu_tok = tok.strip()
            return True
        return False

    def _lcu_curl_batch(self, endpoints: list[tuple[str, str]], timeout: int = 22) -> dict[str, str]:
        if not self._lcu_port or not self._lcu_tok:
            if not self._refresh_lcu_creds():
                return {}
        auth = base64.b64encode(f"riot:{self._lcu_tok}".encode()).decode("ascii")
        ps_parts = [
            f"$h = 'Authorization: Basic {auth}';",
            f"$b = 'https://127.0.0.1:{self._lcu_port}';",
        ]
        for sep, ep in endpoints:
            ps_parts.append(f"Write-Output '{sep}';")
            ps_parts.append(f"& curl.exe --noproxy * --ssl-no-revoke --max-time 6 -sk -H $h ($b + '{ep}');")
            ps_parts.append("Write-Output '';")
        rc, out, _ = self._ssh_ps(" ".join(ps_parts), timeout=timeout)
        if rc != 0 or not out:
            return {}
        res: dict[str, str] = {}
        seps = [s for s, _ in endpoints]
        for i, sep in enumerate(seps):
            idx = out.find(sep)
            if idx < 0:
                res[sep] = ""
                continue
            start = idx + len(sep)
            end = len(out)
            if i + 1 < len(seps):
                nxt = out.find(seps[i + 1], start)
                if nxt >= 0:
                    end = nxt
            res[sep] = out[start:end].strip()
        return res

    def fetch_lcu_snapshot(self) -> dict[str, Any] | None:
        """Fetch live Battle Pass XP, Summoner XP, latest match, and completed BXP missions."""
        # Phase 1: summoner + events (refresh creds once on failure)
        ep1 = [(_SEP_SUMMONER, "/lol-summoner/v1/current-summoner")]
        if not self._pass_event_id:
            ep1.append((_SEP_EVENTS, "/lol-event-hub/v1/events"))
        raw1 = self._lcu_curl_batch(ep1, timeout=18)
        me = _safe_json(raw1.get(_SEP_SUMMONER, ""))
        if not isinstance(me, dict) or not me.get("puuid"):
            if not self._refresh_lcu_creds():
                return None
            self._pass_event_id = ""
            ep1 = [
                (_SEP_SUMMONER, "/lol-summoner/v1/current-summoner"),
                (_SEP_EVENTS, "/lol-event-hub/v1/events"),
            ]
            raw1 = self._lcu_curl_batch(ep1, timeout=18)
            me = _safe_json(raw1.get(_SEP_SUMMONER, ""))
            if not isinstance(me, dict) or not me.get("puuid"):
                return None

        if _SEP_EVENTS in raw1:
            eid, ename = _pick_active_pass_event(_safe_json(raw1.get(_SEP_EVENTS, "")))
            if eid:
                self._pass_event_id = eid
                self._pass_event_name = ename

        puuid = str(me.get("puuid") or "")
        # Phase 2: battle pass XP + latest matches + missions (parsed in host Python 3.14!)
        ep2: list[tuple[str, str]] = [
            (_SEP_MATCHES, f"/lol-match-history/v1/products/lol/{puuid}/matches?begIndex=0&endIndex=4"),
            (_SEP_MISSIONS, "/lol-missions/v1/missions"),
        ]
        if self._pass_event_id:
            ep2.insert(0, (_SEP_PASS_XP, f"/lol-event-hub/v1/events/{self._pass_event_id}/reward-track/xp"))

        raw2 = self._lcu_curl_batch(ep2, timeout=25)
        pass_xp = _safe_json(raw2.get(_SEP_PASS_XP, "")) if self._pass_event_id else None
        matches_raw = _safe_json(raw2.get(_SEP_MATCHES, ""))
        missions_raw = _safe_json(raw2.get(_SEP_MISSIONS, ""))

        if not isinstance(pass_xp, dict) or int(pass_xp.get("totalLevelXP", 0) or 0) <= 0:
            # Event ID may have expired/changed; retry discovery once
            ev_batch = self._lcu_curl_batch([(_SEP_EVENTS, "/lol-event-hub/v1/events")], timeout=15)
            eid, ename = _pick_active_pass_event(_safe_json(ev_batch.get(_SEP_EVENTS, "")))
            if eid:
                self._pass_event_id = eid
                self._pass_event_name = ename
                xp_batch = self._lcu_curl_batch(
                    [(_SEP_PASS_XP, f"/lol-event-hub/v1/events/{eid}/reward-track/xp")],
                    timeout=15,
                )
                pass_xp = _safe_json(xp_batch.get(_SEP_PASS_XP, ""))

        if not isinstance(pass_xp, dict) or int(pass_xp.get("totalLevelXP", 0) or 0) <= 0:
            return None

        lvl = int(pass_xp.get("currentLevel", 0) or 0)
        cur_xp = int(pass_xp.get("currentLevelXP", 0) or 0)
        tot_xp = int(pass_xp.get("totalLevelXP", 500) or 500)

        snap = {
            "ts": _now_str(),
            "epoch": round(time.time(), 2),
            "pass": {
                "event_id": self._pass_event_id,
                "event_name": self._pass_event_name,
                "level": lvl,
                "xp": cur_xp,
                "total_xp": tot_xp,
                "abs_bxp": lvl * tot_xp + cur_xp,
                "is_bonus_phase": bool(pass_xp.get("isBonusPhase", False)),
                "iteration": int(pass_xp.get("iteration", 0) or 0),
            },
            "summoner": {
                "name": str(me.get("gameName") or me.get("displayName") or ""),
                "level": int(me.get("summonerLevel", 0) or 0),
                "xp": int(me.get("xpSinceLastLevel", 0) or 0),
                "xp_cap": int(me.get("xpUntilNextLevel", 0) or 0),
                "xp_pct": int(me.get("percentCompleteForNextLevel", 0) or 0),
            },
            "latest_match": _parse_latest_match(matches_raw),
            "completed_bxp_missions": _extract_completed_bxp_missions(missions_raw),
        }
        return snap

    def claim_pass_rewards(self, reason: str = "auto") -> dict[str, Any]:
        """Check unclaimed Battle Pass rewards via LCU and invoke claim-all if > 0."""
        self._ensure_day_loaded()
        if not self._lcu_port or not self._lcu_tok:
            if not self._refresh_lcu_creds():
                return {"ok": False, "error": "LCU credentials unavailable"}
        if not self._pass_event_id:
            ev_raw = self._lcu_curl_batch([(_SEP_EVENTS, "/lol-event-hub/v1/events")], timeout=15)
            eid, ename = _pick_active_pass_event(_safe_json(ev_raw.get(_SEP_EVENTS, "")))
            if eid:
                self._pass_event_id = eid
                self._pass_event_name = ename
        if not self._pass_event_id:
            return {"ok": False, "error": "Active Battle Pass event not found"}

        eid = self._pass_event_id
        sep_u, sep_be = "<<<RIFT_UNCLAIMED>>>", "<<<RIFT_BE>>>"
        ep_check = [
            (sep_u, f"/lol-event-hub/v1/events/{eid}/reward-track/unclaimed-rewards"),
            (sep_be, "/lol-loot/v1/player-loot/CURRENCY_champion"),
        ]
        b1 = self._lcu_curl_batch(ep_check, timeout=15)
        u1 = _safe_json(b1.get(sep_u, ""))
        if not isinstance(u1, dict):
            if not self._refresh_lcu_creds():
                return {"ok": False, "error": "Failed to query unclaimed rewards"}
            b1 = self._lcu_curl_batch(ep_check, timeout=15)
            u1 = _safe_json(b1.get(sep_u, ""))
            if not isinstance(u1, dict):
                return {"ok": False, "error": "Failed to query unclaimed rewards"}

        be1_obj = _safe_json(b1.get(sep_be, ""))
        be1 = int(be1_obj.get("count", 0) or 0) if isinstance(be1_obj, dict) else 0
        unclaimed_before = int(u1.get("rewardsCount", 0) or 0)
        with self._lock:
            self.last_be_balance = be1
        if unclaimed_before <= 0:
            return {"ok": True, "claimed": 0, "unclaimed_after": 0, "before_be": be1, "after_be": be1, "delta_be": 0}

        auth = base64.b64encode(f"riot:{self._lcu_tok}".encode()).decode("ascii")
        rc, out, err = self._ssh_ps(
            f"$h = 'Authorization: Basic {auth}';"
            f"$b = 'https://127.0.0.1:{self._lcu_port}';"
            f"& curl.exe --noproxy * --ssl-no-revoke --max-time 8 -sk -w 'HTTP_CODE:%{{http_code}}' -X POST -H $h -H 'Content-Length: 0' ($b + '/lol-event-hub/v1/events/{eid}/reward-track/claim-all')",
            timeout=18,
        )
        if rc != 0 or ("HTTP_CODE:20" not in out):
            msg = f"claim-all 失败: {(out or err).strip()[:160]}"
            self._emit("WARN", f"[自动领奖] {msg}")
            return {"ok": False, "error": msg, "before_be": be1}

        time.sleep(2.5)
        b2 = self._lcu_curl_batch(ep_check, timeout=15)
        u2 = _safe_json(b2.get(sep_u, "")) or {}
        be2_obj = _safe_json(b2.get(sep_be, "")) or {}
        unclaimed_after = int(u2.get("rewardsCount", 0) or 0)
        be2 = int(be2_obj.get("count", be1) or be1)
        claimed_cnt = max(0, unclaimed_before - unclaimed_after)
        delta_be = max(0, be2 - be1)

        with self._lock:
            self.claimed_count_today += claimed_cnt
            self.claimed_be_today += delta_be
            self.last_be_balance = be2
        self._emit(
            "INFO",
            f"[自动领奖] 已一键领取 {claimed_cnt} 项通行证奖励（{reason}，蓝色精萃 {be1:,} → {be2:,}，+{delta_be:,}）",
        )
        return {
            "ok": True,
            "claimed": claimed_cnt,
            "unclaimed_after": unclaimed_after,
            "before_be": be1,
            "after_be": be2,
            "delta_be": delta_be,
        }

    # ---------------- Lifecycle Hooks ----------------

    def _append_jsonl(self, rec: dict[str, Any]) -> None:
        lp = self._ledger_path()
        # Keep an incomplete last record separate from the next valid line after a crash.
        data = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
        with self._lock, open(lp, "a+b") as f:
            if f.tell() > 0:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    data = b"\n" + data
            f.write(data)

    def capture_baseline(self, reason: str = "startup", force_pre: bool = False) -> dict[str, Any] | None:
        self._ensure_day_loaded()
        snap = self.fetch_lcu_snapshot()
        if not snap:
            return None
        with self._lock:
            if self.day_baseline is None:
                self._append_jsonl({"kind": "baseline", "reason": reason, "ts": snap["ts"], "snapshot": snap})
                self.day_baseline = snap
                p = snap["pass"]
                s = snap["summoner"]
                self._emit(
                    "INFO",
                    f"[经验账本] 已建立今日基准（{reason}）：通行证 {p['level']}级 {p['xp']}/{p['total_xp']} BXP | "
                    f"账号 Lv.{s['level']} ({s['xp']}/{s['xp_cap']})",
                )
            self.latest_snap = snap
            if self.pre_match_snap is None or force_pre:
                self.pre_match_snap = snap
            self.write_summary_md()
        if self._auto_claim_cb and self._auto_claim_cb():
            try:
                self.claim_pass_rewards(reason=reason)
            except Exception:
                pass
        return snap

    def on_match_start_async(self) -> None:
        threading.Thread(target=self._on_match_start_worker, daemon=True).start()

    def _on_match_start_worker(self) -> None:
        self._ensure_day_loaded()
        with self._lock:
            pre = self.pre_match_snap
        # Refresh pre-match baseline if missing or stale (>35 min since last snapshot, e.g. user paused/resumed)
        need_refresh = pre is None or (time.time() - float(pre.get("epoch", 0) or 0) > 2100)
        if need_refresh:
            self.capture_baseline(reason="match_start", force_pre=True)

    def on_match_end_async(self, games_done: int = 0) -> None:
        mono = time.monotonic()
        with self._lock:
            # Debounce duplicate triggers from phase transition + games_done increment
            if mono - self._last_end_trigger_mono < 30.0:
                return
            self._last_end_trigger_mono = mono
            if self._capture_busy:
                return
            self._capture_busy = True
        threading.Thread(target=self._on_match_end_worker, args=(games_done,), daemon=True).start()

    def _on_match_end_worker(self, games_done: int) -> None:
        try:
            self._ensure_day_loaded()
            # Wait for Riot CN backend BXP & mission settlement
            time.sleep(22.0)
            after = self.fetch_lcu_snapshot()
            if not after:
                time.sleep(15.0)
                after = self.fetch_lcu_snapshot()
            if not after:
                self._emit("WARN", "[经验账本] 局后 LCU 经验采集失败，等待下一局补齐")
                return

            with self._lock:
                pre = self.pre_match_snap or self.latest_snap or self.day_baseline
                if pre is None:
                    self._append_jsonl({"kind": "baseline", "reason": "first_after", "ts": after["ts"], "snapshot": after})
                    self.day_baseline = after
                    self.pre_match_snap = after
                    self.latest_snap = after
                    self.write_summary_md()
                    return

            # Retry once if match history hasn't refreshed or BXP hasn't settled yet
            pre_gid = int((pre.get("latest_match") or {}).get("game_id", 0) or 0)
            aft_gid = int((after.get("latest_match") or {}).get("game_id", 0) or 0)
            delta_bxp_try = after["pass"]["abs_bxp"] - pre["pass"]["abs_bxp"]
            delta_acc_try = _calc_account_xp_delta(pre["summoner"], after["summoner"])
            if (aft_gid == pre_gid) or (delta_bxp_try == 0 and delta_acc_try == 0):
                time.sleep(18.0)
                retry_snap = self.fetch_lcu_snapshot()
                if retry_snap:
                    after = retry_snap

            self._record_match_diff(pre, after, games_done)
            if self._auto_claim_cb and self._auto_claim_cb():
                try:
                    self.claim_pass_rewards(reason="post_match")
                except Exception:
                    pass
        except Exception as exc:
            self._emit("WARN", f"[经验账本] 局后记录异常: {exc}")
        finally:
            with self._lock:
                self._capture_busy = False

    def _record_match_diff(self, pre: dict[str, Any], after: dict[str, Any], games_done: int) -> dict[str, Any] | None:
        lm = after.get("latest_match") or {}
        gid = int(lm.get("game_id", 0) or 0)
        with self._lock:
            pre_gid = int((pre.get("latest_match") or {}).get("game_id", 0) or 0)
            if gid <= 0 or gid == pre_gid:
                self._emit("WARN", "[经验账本] 暂无新的有效对局编号，保留原基准")
                return None
            if gid in self._recorded_game_ids:
                self.latest_snap = after
                self.pre_match_snap = after
                return None

            delta_bxp_total = int(after["pass"]["abs_bxp"]) - int(pre["pass"]["abs_bxp"])
            pre_m = pre.get("completed_bxp_missions") or {}
            aft_m = after.get("completed_bxp_missions") or {}
            new_missions = [v for k, v in aft_m.items() if k not in pre_m]
            mission_bxp = sum(int(m.get("bxp", 0) or 0) for m in new_missions)
            pure_match_bxp = delta_bxp_total - mission_bxp
            delayed_sync = pure_match_bxp < 0 or (delta_bxp_total == 0 and int(lm.get("duration_sec", 0) or 0) >= 180)

            delta_acc_xp = _calc_account_xp_delta(pre["summoner"], after["summoner"])
            dur_sec = int(lm.get("duration_sec", 0) or 0)
            dur_min = dur_sec / 60.0 if dur_sec > 0 else 0.0
            pure_bxp_per_min = round(pure_match_bxp / dur_min, 3) if dur_min > 0 else 0.0
            acc_xp_per_min = round(delta_acc_xp / dur_min, 2) if dur_min > 0 else 0.0
            wall_sec = max(1.0, float(after.get("epoch", 0) or 0) - float(pre.get("epoch", 0) or 0))
            cid = int(lm.get("champion_id", 0) or 0)

            rec = {
                "kind": "match",
                "idx": len(self.matches) + 1,
                "ts": after["ts"],
                "games_done": games_done,
                "game_id": gid,
                "queue_id": int(lm.get("queue_id", 0) or 0),
                "champion": self.champion_names.get(cid, f"英雄#{cid}" if cid else "-"),
                "win": bool(lm.get("win", False)),
                "duration_sec": dur_sec,
                "duration_str": f"{dur_sec // 60:02d}:{dur_sec % 60:02d}" if dur_sec > 0 else "-",
                "wall_sec": round(wall_sec, 1),
                "pass_before": f"{pre['pass']['level']}级 {pre['pass']['xp']}/{pre['pass']['total_xp']}",
                "pass_after": f"{after['pass']['level']}级 {after['pass']['xp']}/{after['pass']['total_xp']}",
                "abs_bxp_before": pre["pass"]["abs_bxp"],
                "abs_bxp_after": after["pass"]["abs_bxp"],
                "delta_bxp_total": delta_bxp_total,
                "mission_bxp": mission_bxp,
                "mission_names": [f"{m['title']}(+{m['bxp']})" for m in new_missions],
                "pure_match_bxp": pure_match_bxp,
                "pure_bxp_per_min": pure_bxp_per_min,
                "delayed_sync": delayed_sync,
                "delta_acc_xp": delta_acc_xp,
                "acc_xp_per_min": acc_xp_per_min,
                "summoner_after": f"Lv.{after['summoner']['level']} {after['summoner']['xp']}/{after['summoner']['xp_cap']}",
                "after_snapshot": {
                    "ts": after["ts"],
                    "epoch": after["epoch"],
                    "pass": after["pass"],
                    "summoner": after["summoner"],
                    "latest_match": after["latest_match"],
                },
            }

            self._append_jsonl(rec)
            self._recorded_game_ids.add(gid)
            self.matches.append(rec)
            self.latest_snap = after
            self.pre_match_snap = after
            self.write_summary_md()

            m_note = f" +任务 {mission_bxp}" if mission_bxp else ""
            self._emit(
                "INFO",
                f"[经验账本] M{rec['idx']:02d} {'胜' if rec['win'] else '负'} {rec['duration_str']} {rec['champion']} | "
                f"通行证 +{delta_bxp_total} BXP（纯对局 {pure_match_bxp:+d}, {pure_bxp_per_min:.2f}/分{m_note}）| "
                f"账号 +{delta_acc_xp} XP | 当前 {rec['pass_after']}",
            )
            return rec

    # ---------------- Summary & Markdown Export ----------------

    def build_summary(self) -> dict[str, Any]:
        self._ensure_day_loaded()
        with self._lock:
            base = self.day_baseline
            cur = self.latest_snap
            ms = list(self.matches)

        n = len(ms)
        total_dur_sec = sum(int(m.get("duration_sec", 0) or 0) for m in ms)
        total_dur_min = total_dur_sec / 60.0
        # Cap each match's wall time at 45m so manual pauses between sessions don't dilute active hourly rate
        active_wall_sec = sum(min(float(m.get("wall_sec", 0) or 0), 2700.0) for m in ms if float(m.get("wall_sec", 0) or 0) > 0)
        active_wall_hr = active_wall_sec / 3600.0

        sum_mission_bxp = sum(int(m.get("mission_bxp", 0) or 0) for m in ms)
        sum_delta_acc = sum(int(m.get("delta_acc_xp", 0) or 0) for m in ms)

        if base and cur:
            total_bxp_day = int(cur["pass"]["abs_bxp"]) - int(base["pass"]["abs_bxp"])
            total_xp_unit = int(cur["pass"].get("total_xp", 500) or 500)
        else:
            total_bxp_day = sum(int(m.get("delta_bxp_total", 0) or 0) for m in ms)
            total_xp_unit = 500

        # Daily snapshots may include unobserved games or late settlements.
        # Use the SAME set of observations for both sides of each rate.
        clean = [m for m in ms if not m.get("delayed_sync") and m["duration_sec"] > 0
                 and type(m.get("win")) is bool and m["pure_match_bxp"] >= 0]
        wins = [m for m in clean if m["win"]]
        losses = [m for m in clean if not m["win"]]
        total_pure_bxp = sum(m["pure_match_bxp"] for m in clean)
        unattributed_bxp = total_bxp_day - sum_mission_bxp - total_pure_bxp
        clean_sec = sum(m["duration_sec"] for m in clean)

        def per_minute(rows: list[dict[str, Any]]) -> float | None:
            seconds = sum(m["duration_sec"] for m in rows)
            if not seconds:
                return None
            return round(60 * sum(m["pure_match_bxp"] for m in rows) / seconds, 3)

        overall_pure_per_min = per_minute(clean) or 0.0
        win_per_min = per_minute(wins)
        loss_per_min = per_minute(losses)
        timed = [m for m in clean if float(m.get("wall_sec") or 0) > 0]
        timed_hr = sum(min(float(m["wall_sec"]), 2700.0) for m in timed) / 3600.0
        pure_per_wall_hr = (round(sum(m["pure_match_bxp"] for m in timed) / timed_hr, 1)
                            if timed_hr > 0.05 else 0.0)
        total_per_wall_hr = (round(sum(m["delta_bxp_total"] for m in timed) / timed_hr, 1)
                             if timed_hr > 0.05 else 0.0)
        hrs_per_lvl_pure = round(total_xp_unit / pure_per_wall_hr, 2) if pure_per_wall_hr > 0 else None
        lvls_24h_pure = round((pure_per_wall_hr * 24.0) / total_xp_unit, 2) if pure_per_wall_hr > 0 else None
        lvls_24h_with_daily = round(((pure_per_wall_hr * 24.0) + 100.0) / total_xp_unit, 2) if pure_per_wall_hr > 0 else None

        return {
            "date": self._current_day,
            "pass_name": (cur or base or {}).get("pass", {}).get("event_name", ""),
            "pass_unit_xp": total_xp_unit,
            "baseline_pass": (
                f"{base['pass']['level']}级 {base['pass']['xp']}/{base['pass']['total_xp']}"
                if base else "-"
            ),
            "current_pass": (
                f"{cur['pass']['level']}级 {cur['pass']['xp']}/{cur['pass']['total_xp']}"
                if cur else "-"
            ),
            "baseline_summoner": (
                f"Lv.{base['summoner']['level']} {base['summoner']['xp']}/{base['summoner']['xp_cap']}"
                if base else "-"
            ),
            "current_summoner": (
                f"Lv.{cur['summoner']['level']} {cur['summoner']['xp']}/{cur['summoner']['xp_cap']}"
                if cur else "-"
            ),
            "matches_recorded": n,
            "wins_clean": len(wins),
            "losses_clean": len(losses),
            "clean_dur_min": round(clean_sec / 60.0, 1),
            "timed_wall_hr": round(timed_hr, 2),
            "unattributed_bxp_day": unattributed_bxp,
            "total_dur_min": round(total_dur_min, 1),
            "active_wall_hr": round(active_wall_hr, 2),
            "total_bxp_day": total_bxp_day,
            "mission_bxp_day": sum_mission_bxp,
            "pure_match_bxp_day": total_pure_bxp,
            "total_acc_xp_day": sum_delta_acc,
            "overall_pure_bxp_per_min": overall_pure_per_min,
            "win_pure_bxp_per_min": win_per_min,
            "loss_pure_bxp_per_min": loss_per_min,
            "pure_bxp_per_wall_hr": pure_per_wall_hr,
            "total_bxp_per_wall_hr": total_per_wall_hr,
            "hours_per_level_pure": hrs_per_lvl_pure,
            "projected_levels_24h_pure": lvls_24h_pure,
            "projected_levels_24h_with_daily": lvls_24h_with_daily,
            "claimed_count_today": self.claimed_count_today,
            "claimed_be_today": self.claimed_be_today,
            "last_be_balance": self.last_be_balance,
            "summary_file": self._summary_path(),
            "ledger_file": self._ledger_path(),
        }

    def write_summary_md(self) -> str:
        with self._lock:
            s = self.build_summary()
            ms = list(self.matches)

        lines = [
            f"# 通行证与账号经验账本（{s['date']}）",
            "",
            f"- **通行证**：{s['pass_name'] or '-'}（每级 `{s['pass_unit_xp']} BXP`）",
            f"- **通行证进度**：`{s['baseline_pass']}` → **`{s['current_pass']}`**（全天净增 **`{s['total_bxp_day']:+d} BXP`** = 纯对局 `{s['pure_match_bxp_day']:+d}` + 任务 `{s['mission_bxp_day']:+d}` + 未归因差额 `{s['unattributed_bxp_day']:+d}`）",
            f"- **召唤师账号**：`{s['baseline_summoner']}` → `{s['current_summoner']}`（累计录得 `{s['total_acc_xp_day']:+d} XP`）",
            f"- **已记录对局**：`{s['matches_recorded']} 局` | 总局内时长 `{s['total_dur_min']} 分钟` | 连续挂机折算 `{s['active_wall_hr']} 小时`",
            "",
            "## 对局效率",
            f"- 可核对记录共 {s['wins_clean'] + s['losses_clean']} 局，局内 {s['clean_dur_min']} 分钟。未归因差额、延迟入账和无时长记录均不计入均速。",
            f"- **纯对局均速**：`{s['overall_pure_bxp_per_min']:.3f} BXP/分钟`"
            f"（胜局 `{s['win_pure_bxp_per_min'] if s['win_pure_bxp_per_min'] is not None else '-'} BXP/分` [{s['wins_clean']}局] / "
            f"负局 `{s['loss_pure_bxp_per_min'] if s['loss_pure_bxp_per_min'] is not None else '-'} BXP/分` [{s['losses_clean']}局]）",
            f"- **每小时产出（有效记录共 {s['timed_wall_hr']} 小时，每局最多计入 45 分钟）**：纯对局 `{s['pure_bxp_per_wall_hr']} BXP/小时` | 含任务 `{s['total_bxp_per_wall_hr']} BXP/小时`",
            f"- **升 1 级耗时（纯对局）**：`{s['hours_per_level_pure'] if s['hours_per_level_pure'] is not None else '-'} 小时/级`",
            f"- **24 小时推算升级数**：纯对局 **`{s['projected_levels_24h_pure'] if s['projected_levels_24h_pure'] is not None else '-'} 级/天`** | 含每日 100 BXP **`{s['projected_levels_24h_with_daily'] if s['projected_levels_24h_with_daily'] is not None else '-'} 级/天`**",
        ]

        if ms:
            lines += [
                "",
                "## 逐局明细",
                "",
                "| # | 时间 | 结果 | 局时 | 英雄 | 通行证变化 | 总ΔBXP | 任务BXP | 纯对局BXP | 纯BXP/分 | 账号ΔXP | 备注 |",
                "| :---: | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
            ]
            for m in ms:
                note_parts = list(m.get("mission_names") or [])
                if m.get("delayed_sync"):
                    note_parts.append("延迟入账")
                note = "；".join(note_parts) if note_parts else "-"
                lines.append(
                    f"| M{m['idx']:02d} | {m['ts'][11:16]} | {'胜' if m['win'] else '负'} | {m['duration_str']} | "
                    f"{m['champion']} | {m['pass_before']} → {m['pass_after']} | {m['delta_bxp_total']:+d} | "
                    f"{m['mission_bxp']:+d} | {m['pure_match_bxp']:+d} | {m['pure_bxp_per_min']:.2f} | "
                    f"{m['delta_acc_xp']:+d} | {note} |"
                )

        md_text = "\n".join(lines) + "\n"
        sp = s["summary_file"]
        tmp = sp + ".tmp"
        with self._lock:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(md_text)
            os.replace(tmp, sp)
        return sp

    def snapshot_api(self) -> dict[str, Any]:
        with self._lock:
            s = self.build_summary()
            return {
                "summary": s,
                "matches": list(self.matches)[-50:],
            }


def main() -> int:
    parser = argparse.ArgumentParser(description="RiftAssist Exact Battle Pass & Account XP Tracker CLI")
    parser.add_argument("--probe", action="store_true", help="Capture a live LCU XP baseline/snapshot now")
    parser.add_argument("--claim", action="store_true", help="Claim all unclaimed Battle Pass rewards via LCU")
    parser.add_argument("--summary", action="store_true", help="Print today's XP summary")
    args = parser.parse_args()

    ops_dir = os.path.dirname(os.path.abspath(__file__))
    cfg_path = os.path.join(ops_dir, "vm_config.json")
    vm_cfg = json.load(open(cfg_path, encoding="utf-8")) if os.path.isfile(cfg_path) else {}
    tracker = XPTracker(os.path.join(ops_dir, "monitor_data"), vm_cfg, {}, event_cb=lambda lv, msg: print(f"[{lv}] {msg}"))

    if args.probe:
        snap = tracker.capture_baseline(reason="cli_probe", force_pre=True)
        if not snap:
            print("PROBE_FAILED: LCU offline or SSH unreachable")
            return 1
        print(json.dumps({k: snap[k] for k in ("ts", "pass", "summoner", "latest_match")}, ensure_ascii=False, indent=2))
    if args.claim:
        print(json.dumps(tracker.claim_pass_rewards(reason="cli"), ensure_ascii=False, indent=2))
    if args.summary or (not args.probe and not args.claim):
        print(json.dumps(tracker.build_summary(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
