"""Official local Live Client Data API reader (https://127.0.0.1:2999)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ALL_GAME_DATA_URL = "https://127.0.0.1:2999/liveclientdata/allgamedata"


@dataclass(frozen=True)
class AllyInfo:
    """Allied teammate snapshot mapped 1:1 to LoL native camera hotkeys F2..F5."""

    f_key: str  # "F2", "F3", "F4", "F5"
    champion_name: str
    level: int
    kills: int
    deaths: int
    assists: int
    cs: int
    is_dead: bool
    has_smite: bool
    position: str


@dataclass(frozen=True)
class ConsumableItem:
    """Active inventory consumable in slots 0..5 (excludes slot 6 trinket)."""

    slot: int  # 0..5 -> LoL default keys ("1","2","3","5","6","7")
    item_id: int
    display_name: str
    can_use: bool = True


@dataclass
class LiveGameState:
    game_time: float
    game_mode: str
    team: str  # "ORDER" (Blue, bottom-left) or "CHAOS" (Red, top-right)
    champion_name: str
    hp: float
    max_hp: float
    mana: float
    max_mana: float
    level: int
    gold: float
    is_dead: bool
    ability_levels: dict[str, int]
    item_count: int
    owned_item_ids: tuple[int, ...] = ()
    consumables: tuple[ConsumableItem, ...] = ()
    allies: tuple[AllyInfo, ...] = ()
    killed_turrets: tuple[str, ...] = ()
    attack_range: float = 550.0
    attack_speed: float = 0.70
    move_speed: float = 330.0
    enemy_dead_count: int = 0
    enemy_alive_count: int = 5
    cs: int = 0
    kills: int = 0
    assists: int = 0

    @property
    def hp_ratio(self) -> float:
        return self.hp / self.max_hp if self.max_hp > 0 else 1.0

    @property
    def unspent_skill_points(self) -> int:
        spent = sum(self.ability_levels.values())
        return max(0, self.level - spent)


def pick_strongest_ally(
    allies: tuple[AllyInfo, ...], current_f_key: Optional[str] = None
) -> Optional[AllyInfo]:
    """Choose the strongest living lane teammate (deprioritizes junglers carrying Smite)."""
    living = [a for a in allies if not a.is_dead]
    if not living:
        return None

    def _score(a: AllyInfo) -> float:
        s = a.level * 10.0 + a.kills * 4.5 + a.assists * 2.0 + a.cs * 0.35 - a.deaths * 2.0
        if a.has_smite or a.position.upper() == "JUNGLE":
            s -= 55.0
        if current_f_key and a.f_key == current_f_key:
            s += 12.0  # hysteresis so we don't bounce between teammates every tick
        return s

    return max(living, key=_score)


class LiveDataReader:
    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.trust_env = False
        self._session.verify = False

    def poll(self) -> Optional[LiveGameState]:
        try:
            resp = self._session.get(ALL_GAME_DATA_URL, timeout=1.5)
            if not resp.ok:
                return None
            data = resp.json()
        except (requests.RequestException, ValueError):
            return None

        active = data.get("activePlayer") or {}
        stats = active.get("championStats") or {}
        abilities = active.get("abilities") or {}
        game_data = data.get("gameData") or {}
        all_players = data.get("allPlayers") or []

        my_name = active.get("riotId") or active.get("summonerName") or ""
        team = "ORDER"
        champ_name = ""
        is_dead = False
        item_count = 0
        owned_ids: list[int] = []
        consumables: list[ConsumableItem] = []

        for p in all_players:
            p_id = p.get("riotId") or ""
            p_sum = p.get("summonerName") or ""
            if my_name and (p_id == my_name or p_sum == my_name):
                team = str(p.get("team") or "ORDER")
                champ_name = str(p.get("championName") or "")
                is_dead = bool(p.get("isDead", False))
                items = p.get("items") or []
                for it in items:
                    slot = int(it.get("slot", 6))
                    iid = int(it.get("itemID", 0))
                    if slot < 6 and iid > 0:
                        item_count += 1
                        owned_ids.append(iid)
                        if bool(it.get("consumable", False)):
                            consumables.append(
                                ConsumableItem(
                                    slot=slot,
                                    item_id=iid,
                                    display_name=str(it.get("displayName") or ""),
                                    can_use=bool(it.get("canUse", True)),
                                )
                            )
                break

        # Build same-team allies list in scoreboard order -> maps 1:1 to F2, F3, F4, F5
        own_cs = 0
        own_kills = 0
        own_assists = 0
        allies: list[AllyInfo] = []
        f_keys = ("F2", "F3", "F4", "F5")
        for p in all_players:
            if str(p.get("team") or "") != team:
                continue
            p_id = p.get("riotId") or ""
            p_sum = p.get("summonerName") or ""
            if my_name and (p_id == my_name or p_sum == my_name):
                my_sc = p.get("scores") or {}
                own_cs = int(my_sc.get("creepScore") or 0)
                own_kills = int(my_sc.get("kills") or 0)
                own_assists = int(my_sc.get("assists") or 0)
                continue
            if len(allies) >= 4:
                break
            sc = p.get("scores") or {}
            sp = p.get("summonerSpells") or {}
            sp1 = str((sp.get("summonerSpellOne") or {}).get("displayName") or "")
            sp2 = str((sp.get("summonerSpellTwo") or {}).get("displayName") or "")
            has_smite = any("smite" in s.lower() or "惩戒" in s for s in (sp1, sp2))
            allies.append(
                AllyInfo(
                    f_key=f_keys[len(allies)],
                    champion_name=str(p.get("championName") or ""),
                    level=int(p.get("level") or 1),
                    kills=int(sc.get("kills") or 0),
                    deaths=int(sc.get("deaths") or 0),
                    assists=int(sc.get("assists") or 0),
                    cs=int(sc.get("creepScore") or 0),
                    is_dead=bool(p.get("isDead", False)),
                    has_smite=has_smite,
                    position=str(p.get("position") or ""),
                )
            )

        enemy_dead_count = 0
        enemy_alive_count = 0
        for p in all_players:
            p_team = str(p.get("team") or "")
            if p_team and p_team != team:
                if bool(p.get("isDead", False)):
                    enemy_dead_count += 1
                else:
                    enemy_alive_count += 1
        if enemy_dead_count + enemy_alive_count == 0:
            enemy_alive_count = 5

        ability_levels = {
            k: int((abilities.get(k) or {}).get("abilityLevel") or 0)
            for k in ("Q", "W", "E", "R")
        }

        raw_events = (data.get("events") or {}).get("Events") or []
        killed_turrets: list[str] = []
        for ev in raw_events:
            if ev.get("EventName") == "TurretKilled":
                t_name = str(ev.get("TurretKilled") or "")
                if t_name:
                    killed_turrets.append(t_name)

        return LiveGameState(
            game_time=float(game_data.get("gameTime") or 0.0),
            game_mode=str(game_data.get("gameMode") or ""),
            team=team,
            champion_name=champ_name,
            hp=float(stats.get("currentHealth") or 0.0),
            max_hp=float(stats.get("maxHealth") or 1.0),
            mana=float(stats.get("resourceValue") or 0.0),
            max_mana=float(stats.get("resourceMax") or 0.0),
            level=int(active.get("level") or 1),
            gold=float(active.get("currentGold") or 0.0),
            is_dead=is_dead,
            ability_levels=ability_levels,
            item_count=item_count,
            owned_item_ids=tuple(owned_ids),
            consumables=tuple(consumables),
            allies=tuple(allies),
            killed_turrets=tuple(killed_turrets),
            attack_range=float(stats.get("attackRange") or 550.0),
            attack_speed=float(stats.get("attackSpeed") or 0.70),
            move_speed=float(stats.get("moveSpeed") or 330.0),
            enemy_dead_count=enemy_dead_count,
            enemy_alive_count=enemy_alive_count,
            cs=own_cs,
            kills=own_kills,
            assists=own_assists,
        )
