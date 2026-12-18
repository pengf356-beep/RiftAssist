"""Structured match telemetry logger & AI auto-optimization report generator."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import os
import time

from local_files import atomic_write_text, reverse_lines
from typing import Any, Optional


@dataclass
class MatchTelemetry:
    timestamp: str = field(default_factory=lambda: time.strftime("%Y-%m-%d %H:%M:%S"))
    champion: str = ""
    is_ranged: bool = True
    lane: str = "mid"
    duration_sec: int = 0
    win: Optional[bool] = None
    kda: str = "-"
    deaths: int = 0
    stuck_count: int = 0
    tower_retreat_count: int = 0
    recall_attempt_count: int = 0
    recall_interrupt_count: int = 0
    buy_attempt_count: int = 0
    buy_failed_count: int = 0
    watchdog_triggers: int = 0
    anomalies: list[str] = field(default_factory=list)


class TelemetryRecorder:
    def __init__(
        self,
        log_path: str = "logs/telemetry.jsonl",
        bundle_path: str = "logs/ai_review_bundle.md",
    ) -> None:
        self.log_path = log_path
        self.bundle_path = bundle_path
        self.current = MatchTelemetry()

    def start_match(self, champion: str, is_ranged: bool, lane: str) -> None:
        self.current = MatchTelemetry(champion=champion, is_ranged=is_ranged, lane=lane)

    def add_anomaly(self, game_time: float, msg: str) -> None:
        mm, ss = int(game_time // 60), int(game_time % 60)
        if len(self.current.anomalies) < 30:
            self.current.anomalies.append(f"[{mm:02d}:{ss:02d}] {msg}")

    def finish_match(
        self,
        duration_sec: int,
        win: Optional[bool] = None,
        kda: str = "-",
        *,
        match: Optional[MatchTelemetry] = None,
    ) -> None:
        record = match if match is not None else self.current
        record.duration_sec = duration_sec
        record.win = win
        record.kda = kda
        os.makedirs(os.path.dirname(self.log_path) or ".", exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")

    def export_ai_review_bundle(
        self, last_n: int = 5, current_params: Optional[dict[str, Any]] = None
    ) -> str:
        if last_n <= 0 or not os.path.isfile(self.log_path):
            return ""
        recent = []
        for line in reverse_lines(self.log_path):
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or "duration_sec" not in row:
                    continue
                for key in ("duration_sec", "deaths", "stuck_count", "tower_retreat_count",
                            "recall_interrupt_count", "buy_failed_count"):
                    row[key] = int(row.get(key) or 0)
                if not isinstance(row.get("anomalies"), list):
                    row["anomalies"] = []
            except (ValueError, TypeError, OverflowError):
                continue
            recent.append(row)
            if len(recent) == last_n:
                break
        if not recent:
            return ""
        recent.reverse()
        # Only these ordinary tuning fields belong in a shareable report.
        allowed = {"difficulty", "lane", "preferred_champions", "retreat_hp_ratio",
                   "potion_hp_ratio", "proactive_buy_gold", "auto_buy", "auto_skill",
                   "auto_summoners", "auto_runes", "auto_potion", "ranged_priority",
                   "ranged_kiting", "enable_monitor", "client_oom_limit_mb"}
        params = {k: v for k, v in (current_params or {}).items() if k in allowed}
        n = len(recent)
        wins = sum(1 for r in recent if r.get("win") is True)
        known = sum(1 for r in recent if type(r.get("win")) is bool)
        result = f"{wins}/{known}" if known else "暂无已知结果"
        avg_dur = sum(r.get("duration_sec", 0) for r in recent) / n / 60.0
        avg_deaths = sum(r.get("deaths", 0) for r in recent) / n
        tot_stuck = sum(r.get("stuck_count", 0) for r in recent)
        tot_tower = sum(r.get("tower_retreat_count", 0) for r in recent)
        tot_rec_int = sum(r.get("recall_interrupt_count", 0) for r in recent)
        tot_buy_fail = sum(r.get("buy_failed_count", 0) for r in recent)

        lines = [
            f"# LoL 人机脚本最近 {n} 局诊断数据（AI 自动优化输入）",
            "",
            "## 1. 核心汇总指标",
            f"- 胜场/已知结果：{result}（未知 {n - known} 局） | 局均时长：{avg_dur:.1f} 分钟 | 局均死亡：{avg_deaths:.1f} 次",
            f"- 异常累计：卡死脱困 `{tot_stuck}` 次 | 防扛塔撤退 `{tot_tower}` 次 | "
            f"回城被打断 `{tot_rec_int}` 次 | 买装备无效 `{tot_buy_fail}` 次",
            "",
            "## 2. 当前运行参数",
            f"```json\n{json.dumps(params, ensure_ascii=False, indent=2)}\n```",
            "",
            "## 3. 逐局明细与异常时间线",
        ]
        for idx, r in enumerate(recent, 1):
            lines.append(
                f"### 第 {idx} 局：{r.get('champion')} | KDA={r.get('kda')} | "
                f"死亡={r.get('deaths')} | 卡死={r.get('stuck_count')} | "
                f"买装失败={r.get('buy_failed_count')}/{r.get('buy_attempt_count')}"
            )
            for a in r.get("anomalies", [])[:10]:
                lines.append(f"- {a}")

        lines.extend([
            "",
            "## 4. 请 AI 输出优化建议",
            "请结合以上遥测数据，指出最影响胜率/效率的 Top 3 瓶颈，并直接给出：",
            "1. 需要调整的参数建议（如 `retreat_hp_ratio`、拉扯距离、推线偏移）；",
            "2. 需要修改的具体代码位置（`bot_engine.py` / `vision.py`）与补丁。",
        ])

        content = "\n".join(lines)
        atomic_write_text(self.bundle_path, content)
        return self.bundle_path
