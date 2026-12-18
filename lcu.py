"""Zero-injection CN LoL LCU (League Client Update) controller.

Prefers reading local `lockfile` next to LeagueClientUx.exe and falls back to
NtQueryInformationProcess(ProcessCommandLineInformation = 60).
Includes 3-tier ranged champion selection, match history, and Battle Pass progress.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import random
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_COMMAND_LINE_INFORMATION = 60

# Verified ranged champions suitable for Coop-vs-AI auto-attacking
# (excludes melee/hybrid/unsuitable IDs such as Kayle 10, Jayce 126, Ekko 245, Yuumi 350, Ivern 427, Rakan 497, Rell 526)
ALL_RANGED_CHAMPION_IDS: set[int] = {
    1, 4, 7, 8, 9, 13, 15, 16, 17, 18, 21, 22, 25, 26, 29, 30, 34, 37,
    40, 42, 43, 45, 50, 51, 61, 63, 67, 69, 74, 81, 85, 90, 96, 99, 101,
    103, 110, 112, 115, 117, 119, 127, 134, 136, 142, 143, 145, 147,
    161, 163, 202, 203, 221, 222, 235, 267, 268, 360, 429,
    432, 498, 518, 523, 711, 888, 901, 902, 910,
}

# AP ranged champions (mages / enchanters) that prefer Sorcery + Resolve(Demolish) over Precision
AP_RANGED_CHAMPION_IDS: set[int] = {
    1, 4, 7, 8, 9, 13, 16, 17, 25, 26, 30, 34, 37, 40, 43, 45, 50,
    61, 63, 69, 74, 85, 90, 99, 101, 103, 112, 115, 117, 127, 134,
    136, 142, 143, 147, 161, 163, 267, 268, 432, 518, 711, 888, 902, 910,
}

RUNE_PAGE_NAME = "RiftAssist-Auto"

# Live-verified 2026 CN LCU perk IDs (Precision=8000, Sorcery=8200, Resolve=8400)
# All presets take Resolve secondary (8446 Demolish + 8451 Overgrowth) to maximize turret push & survival.
RUNE_PRESETS: dict[str, dict[str, Any]] = {
    "adc_push": {
        "label": "远程物理·推塔续航(迅捷步法+爆破)",
        "primaryStyleId": 8000,
        "subStyleId": 8400,
        "selectedPerkIds": [8021, 9101, 9104, 8014, 8446, 8451, 5005, 5008, 5011],
    },
    "ap_push": {
        "label": "远程法系·推塔续航(奥术彗星+爆破)",
        "primaryStyleId": 8200,
        "subStyleId": 8400,
        "selectedPerkIds": [8229, 8226, 8210, 8236, 8446, 8451, 5005, 5008, 5011],
    },
    "melee_push": {
        "label": "近战战士·推塔续航(征服者+爆破)",
        "primaryStyleId": 8000,
        "subStyleId": 8400,
        "selectedPerkIds": [8010, 9111, 9104, 8299, 8446, 8451, 5005, 5008, 5011],
    },
}


def select_rune_preset(champ_id: int) -> tuple[str, dict[str, Any]]:
    """Select optimal turret-push + sustain rune preset by champion class."""
    if champ_id in AP_RANGED_CHAMPION_IDS:
        return "ap_push", RUNE_PRESETS["ap_push"]
    if champ_id in ALL_RANGED_CHAMPION_IDS:
        return "adc_push", RUNE_PRESETS["adc_push"]
    return "melee_push", RUNE_PRESETS["melee_push"]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", wintypes.USHORT),
        ("MaximumLength", wintypes.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


@dataclass(frozen=True)
class LcuEndpoint:
    pid: int
    port: int
    token: str
    client_dir: Optional[str] = None


def find_process_pid(exe_name: str) -> Optional[int]:
    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (-1, 0):
        return None
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return None
        target = exe_name.lower()
        while True:
            if entry.szExeFile.lower() == target:
                return int(entry.th32ProcessID)
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                break
        return None
    finally:
        kernel32.CloseHandle(snap)


def get_process_exe_path(pid: int) -> Optional[str]:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        kernel32.CloseHandle(handle)


def parse_lockfile_text(pid: int, text: str, client_dir: Optional[str] = None) -> Optional[LcuEndpoint]:
    parts = text.strip().split(":")
    if len(parts) < 5:
        return None
    try:
        port = int(parts[2])
    except ValueError:
        return None
    fourth, fifth = parts[3], parts[4]
    is_proto = lambda s: s.lower() in ("http", "https")
    token = fourth if is_proto(fifth) else (fifth if is_proto(fourth) else fourth)
    if not token:
        return None
    return LcuEndpoint(pid=pid, port=port, token=token, client_dir=client_dir)


def read_lockfile_endpoint(pid: int, client_dir: Optional[str]) -> Optional[LcuEndpoint]:
    if not client_dir:
        return None
    lock_path = os.path.join(client_dir, "lockfile")
    if not os.path.isfile(lock_path):
        return None
    try:
        with open(lock_path, "r", encoding="utf-8", errors="ignore") as f:
            return parse_lockfile_text(pid, f.read(), client_dir)
    except OSError:
        return None


def read_process_cmdline(pid: int) -> Optional[str]:
    kernel32 = ctypes.windll.kernel32
    ntdll = ctypes.windll.ntdll

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = 4096
        buf = ctypes.create_string_buffer(size)
        needed = wintypes.ULONG(0)
        status = ntdll.NtQueryInformationProcess(
            handle,
            PROCESS_COMMAND_LINE_INFORMATION,
            buf,
            size,
            ctypes.byref(needed),
        )
        if status < 0 and needed.value > size and needed.value <= 1024 * 1024:
            size = needed.value + 64
            buf = ctypes.create_string_buffer(size)
            status = ntdll.NtQueryInformationProcess(
                handle,
                PROCESS_COMMAND_LINE_INFORMATION,
                buf,
                size,
                ctypes.byref(needed),
            )
        if status < 0:
            return None

        us = UNICODE_STRING.from_buffer_copy(buf.raw[: ctypes.sizeof(UNICODE_STRING)])
        if not us.Buffer or us.Length == 0:
            return None
        base_addr = ctypes.addressof(buf)
        offset = us.Buffer - base_addr
        if offset < 0 or offset + us.Length > size:
            return None
        return buf.raw[offset : offset + us.Length].decode("utf-16-le", errors="ignore")
    finally:
        kernel32.CloseHandle(handle)


def parse_lcu_cmdline(pid: int, cmdline: str, client_dir: Optional[str] = None) -> Optional[LcuEndpoint]:
    port_m = re.search(r"--app-port=(\d+)", cmdline)
    tok_m = re.search(r"--remoting-auth-token=([^\s\"']+)", cmdline)
    if not port_m or not tok_m:
        return None
    return LcuEndpoint(pid=pid, port=int(port_m.group(1)), token=tok_m.group(1), client_dir=client_dir)


class LcuClient:
    """Thin zero-injection HTTP client for LeagueClientUx.exe."""

    DEFAULT_COOP_QUEUES = {
        "intro": 870,
        "beginner": 880,
        "intermediate": 890,
    }

    def __init__(self) -> None:
        self._ep: Optional[LcuEndpoint] = None
        self._session = requests.Session()
        self._session.trust_env = False
        self._session.verify = False
        self._resolved_queues: dict[str, int] = {}

    @property
    def endpoint(self) -> Optional[LcuEndpoint]:
        return self._ep

    def connect(self) -> Optional[LcuEndpoint]:
        pid = find_process_pid("LeagueClientUx.exe")
        if pid is None:
            self._ep = None
            return None
        if self._ep and self._ep.pid == pid:
            return self._ep

        exe_path = get_process_exe_path(pid)
        client_dir = os.path.dirname(exe_path) if exe_path else None

        ep = read_lockfile_endpoint(pid, client_dir)
        if ep is None:
            cmd = read_process_cmdline(pid)
            if cmd:
                ep = parse_lcu_cmdline(pid, cmd, client_dir)

        self._ep = ep
        return ep

    def get_client_dir(self) -> Optional[str]:
        ep = self.connect()
        return ep.client_dir if ep else None

    def request(
        self, method: str, path: str, json_body: Any = None, timeout: float = 4.0
    ) -> Optional[requests.Response]:
        ep = self.connect()
        if not ep:
            return None
        url = f"https://127.0.0.1:{ep.port}{path}"
        try:
            resp = self._session.request(
                method,
                url,
                auth=("riot", ep.token),
                json=json_body,
                timeout=timeout,
            )
            return resp
        except requests.RequestException:
            self._ep = None
            return None

    def get_json(self, path: str) -> Any:
        resp = self.request("GET", path)
        if resp is None or not resp.ok:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    def get_phase(self) -> Optional[str]:
        data = self.get_json("/lol-gameflow/v1/gameflow-phase")
        return data if isinstance(data, str) else None

    def resolve_coop_queue_id(self, difficulty: str = "intro") -> int:
        if difficulty in self._resolved_queues:
            return self._resolved_queues[difficulty]

        queues = self.get_json("/lol-game-queues/v1/queues")
        if isinstance(queues, list):
            coop: list[dict[str, Any]] = []
            for q in queues:
                if not isinstance(q, dict):
                    continue
                if q.get("queueAvailability") not in ("Available", None):
                    continue
                qtype = str(q.get("type", "")).upper()
                desc = str(q.get("description", "")) + " " + str(q.get("name", ""))
                if "BOT" in qtype or "人机" in desc:
                    coop.append(q)

            keyword_map = {
                "intro": ("INTRO", "入门"),
                "beginner": ("BEGINNER", "新手"),
                "intermediate": ("INTERMEDIATE", "一般", "中等"),
            }
            keys = keyword_map.get(difficulty, ("INTRO", "入门"))
            for q in coop:
                text = (
                    f"{q.get('type','')} {q.get('name','')} {q.get('description','')} "
                    f"{q.get('shortName','')}"
                ).upper()
                if any(k.upper() in text for k in keys):
                    qid = int(q["id"])
                    self._resolved_queues[difficulty] = qid
                    return qid

            if coop:
                qid = int(coop[0]["id"])
                self._resolved_queues[difficulty] = qid
                return qid

        return self.DEFAULT_COOP_QUEUES.get(difficulty, 870)

    def create_coop_lobby(self, difficulty: str = "intro") -> tuple[bool, int]:
        qid = self.resolve_coop_queue_id(difficulty)
        resp = self.request("POST", "/lol-lobby/v2/lobby", {"queueId": qid})
        if resp is not None and resp.ok:
            return True, qid
        for fallback in (870, 880, 890, 830, 840, 850):
            if fallback == qid:
                continue
            r2 = self.request("POST", "/lol-lobby/v2/lobby", {"queueId": fallback})
            if r2 is not None and r2.ok:
                self._resolved_queues[difficulty] = fallback
                return True, fallback
        return False, qid

    def force_recreate_lobby(self, difficulty: str = "intro") -> tuple[bool, int]:
        self.skip_honor()
        self.request("POST", "/lol-end-of-game/v1/state/dismiss-stats")
        self.request("DELETE", "/lol-lobby/v2/lobby")
        time.sleep(0.8)
        return self.create_coop_lobby(difficulty)

    def start_matchmaking(self) -> bool:
        resp = self.request("POST", "/lol-lobby/v2/lobby/matchmaking/search")
        return resp is not None and resp.ok

    def accept_ready_check(self) -> bool:
        resp = self.request("POST", "/lol-matchmaking/v1/ready-check/accept")
        return resp is not None and resp.ok

    def get_pickable_champions(self) -> list[int]:
        data = self.get_json("/lol-champ-select/v1/pickable-champion-ids")
        if isinstance(data, list):
            return [int(x) for x in data if isinstance(x, int)]
        return []

    def auto_pick_and_lock(
        self, preferred_ids: list[int], ranged_priority: bool = True
    ) -> Optional[int]:
        """3-tier champion selection: Preferred -> All Available Ranged -> Random Fallback."""
        session = self.get_json("/lol-champ-select/v1/session")
        if not isinstance(session, dict):
            return None
        local_cell = session.get("localPlayerCellId")
        if local_cell is None:
            return None

        taken: set[int] = set()
        for team_key in ("myTeam", "theirTeam"):
            for member in session.get(team_key) or []:
                cid = int(member.get("championId") or 0)
                if cid > 0 and member.get("cellId") != local_cell:
                    taken.add(cid)

        target_action: Optional[dict[str, Any]] = None
        for group in session.get("actions") or []:
            if not isinstance(group, list):
                continue
            for act in group:
                if (
                    act.get("actorCellId") == local_cell
                    and act.get("type") == "pick"
                    and not act.get("completed")
                ):
                    target_action = act
                    break
            if target_action:
                break

        if not target_action:
            return None

        pickable = self.get_pickable_champions()
        pickable_set = set(pickable)

        candidates = [
            c for c in preferred_ids
            if c not in taken and (not pickable_set or c in pickable_set)
        ]

        if not candidates and ranged_priority and pickable:
            ranged_avail = [
                c for c in pickable if c not in taken and c in ALL_RANGED_CHAMPION_IDS
            ]
            if ranged_avail:
                random.shuffle(ranged_avail)
                candidates = ranged_avail

        if not candidates and pickable:
            any_avail = [c for c in pickable if c not in taken]
            if any_avail:
                candidates = [random.choice(any_avail)]

        if not candidates:
            return None

        chosen = candidates[0]
        act_id = target_action["id"]
        self.request(
            "PATCH",
            f"/lol-champ-select/v1/session/actions/{act_id}",
            {"championId": chosen, "completed": False},
        )
        time.sleep(0.45)
        resp = self.request(
            "PATCH",
            f"/lol-champ-select/v1/session/actions/{act_id}",
            {"championId": chosen, "completed": True},
        )
        if resp is not None and resp.ok:
            return chosen
        return None

    def apply_auto_runes(self, champ_id: int) -> tuple[bool, str]:
        """Create/reuse a dedicated RiftAssist-Auto rune page matched to champ_id and set it active."""
        _, preset = select_rune_preset(champ_id)
        label = str(preset["label"])
        want_pri = int(preset["primaryStyleId"])
        want_sub = int(preset["subStyleId"])
        want_perks = [int(x) for x in preset["selectedPerkIds"]]

        pages = self.get_json("/lol-perks/v1/pages")
        if not isinstance(pages, list):
            return False, "无法读取符文页列表"

        managed_page: Optional[dict[str, Any]] = None
        editable_pages: list[dict[str, Any]] = []
        for pg in pages:
            if not isinstance(pg, dict):
                continue
            if pg.get("isEditable") and pg.get("isDeletable"):
                editable_pages.append(pg)
            if str(pg.get("name") or "") == RUNE_PAGE_NAME and pg.get("isEditable"):
                managed_page = pg

        if managed_page is not None:
            same_pri = int(managed_page.get("primaryStyleId") or 0) == want_pri
            same_sub = int(managed_page.get("subStyleId") or 0) == want_sub
            same_perks = [int(x) for x in (managed_page.get("selectedPerkIds") or [])] == want_perks
            is_valid = managed_page.get("isValid", True) is not False
            pid = int(managed_page.get("id") or 0)
            if same_pri and same_sub and same_perks and is_valid and pid > 0:
                if not managed_page.get("current"):
                    r_cur = self.request("PUT", "/lol-perks/v1/currentpage", pid)
                    if r_cur is None or not r_cur.ok:
                        return False, "切换复用符文页失败"
                return True, f"{label}（复用）"
            # Delete stale managed page before recreating with new champion preset
            if pid > 0 and managed_page.get("isDeletable"):
                self.request("DELETE", f"/lol-perks/v1/pages/{pid}")
        else:
            inv = self.get_json("/lol-perks/v1/inventory")
            can_add = True if not isinstance(inv, dict) else bool(inv.get("canAddCustomPage", True))
            if not can_add and editable_pages:
                victim_id = int(editable_pages[-1].get("id") or 0)
                if victim_id > 0:
                    self.request("DELETE", f"/lol-perks/v1/pages/{victim_id}")

        payload = {
            "name": RUNE_PAGE_NAME,
            "primaryStyleId": want_pri,
            "subStyleId": want_sub,
            "selectedPerkIds": want_perks,
            "current": True,
        }
        r_create = self.request("POST", "/lol-perks/v1/pages", payload)
        if r_create is None or not r_create.ok:
            code = getattr(r_create, "status_code", "ERR")
            return False, f"创建符文页失败({code})"

        try:
            created = r_create.json()
            new_id = int(created.get("id") or 0) if isinstance(created, dict) else 0
        except ValueError:
            new_id = 0
        if new_id > 0:
            self.request("PUT", "/lol-perks/v1/currentpage", new_id)
        return True, label

    def skip_honor(self) -> None:
        self.request(
            "POST",
            "/lol-honor-v2/v1/honor-player",
            {"gameId": 0, "honorCategory": "OPT_OUT"},
        )

    def play_again(self) -> bool:
        self.request("POST", "/lol-end-of-game/v1/state/dismiss-stats")
        time.sleep(0.4)
        resp = self.request("POST", "/lol-lobby/v2/play-again")
        return resp is not None and resp.ok

    def reconnect(self) -> bool:
        resp = self.request("POST", "/lol-gameflow/v1/reconnect")
        return resp is not None and resp.ok

    def get_recent_matches(self, count: int = 5) -> list[dict[str, Any]]:
        """Fetch recent match history (win/loss, KDA, championId, 7 item slots)."""
        summoner = self.get_json("/lol-summoner/v1/current-summoner")
        if not isinstance(summoner, dict) or not summoner.get("puuid"):
            return []
        puuid = summoner["puuid"]
        data = self.get_json(
            f"/lol-match-history/v1/products/lol/{puuid}/matches?begIndex=0&endIndex={count}"
        )
        games = (data or {}).get("games", {}).get("games", []) if isinstance(data, dict) else []
        results: list[dict[str, Any]] = []
        for g in games[:count]:
            parts = g.get("participants") or []
            if not parts:
                continue
            p = parts[0]
            st = p.get("stats") or {}
            items = [int(st.get(f"item{i}") or 0) for i in range(7)]
            results.append(
                {
                    "game_id": g.get("gameId"),
                    "champion_id": int(p.get("championId") or 0),
                    "win": bool(st.get("win")),
                    "kills": int(st.get("kills") or 0),
                    "deaths": int(st.get("deaths") or 0),
                    "assists": int(st.get("assists") or 0),
                    "items": items,
                    "duration": int(g.get("gameDuration") or 0),
                }
            )
        return results

    def get_pass_progress(self) -> list[dict[str, Any]]:
        """Fetch active Battle Pass / Event Hub track levels and XP."""
        passes: list[dict[str, Any]] = []
        events = self.get_json("/lol-event-hub/v1/events")
        if isinstance(events, list):
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                ev_id = ev.get("eventId")
                name = ev.get("eventName") or ev.get("title") or "赛季通行证"
                prog = self.get_json(f"/lol-event-hub/v1/events/{ev_id}/progress") if ev_id else None
                if isinstance(prog, dict):
                    passes.append(
                        {
                            "name": str(name),
                            "level": int(prog.get("currentLevel") or 0),
                            "max_level": int(prog.get("maxLevel") or 50),
                            "cur_xp": int(prog.get("currentXp") or 0),
                            "next_xp": int(prog.get("nextLevelXp") or 500),
                            "total_xp": int(prog.get("totalXp") or 0),
                        }
                    )
        return passes
