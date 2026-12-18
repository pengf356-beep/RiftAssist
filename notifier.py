"""Match stats persistence & multi-channel push notifier (Webhook / PushPlus HTML card)."""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Optional

import requests

DDRAGON_VER = "14.24.1"
DDRAGON_ITEM_URL = f"https://ddragon.leagueoflegends.com/cdn/{DDRAGON_VER}/img/item/{{item_id}}.png"


def save_match_stats(record: dict[str, Any], path: str = "logs/match_stats.json") -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        history: list[dict[str, Any]] = []
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                history = json.load(f)
        history.insert(0, record)
        history = history[:200]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def build_markdown_report(
    games_done: int,
    mode_name: str,
    passes: list[dict[str, Any]],
    matches: list[dict[str, Any]],
) -> str:
    lines = [f"### 🎮 人机挂机战报（累计第 {games_done} 局 | {mode_name}）"]

    if passes:
        lines.append("\n**📊 通行证/活动进度**")
        for p in passes[:3]:
            lines.append(
                f"- **{p['name']}**：`{p['level']} / {p['max_level']} 级` "
                f"（本级 {p['cur_xp']}/{p['next_xp']}，累计 {p['total_xp']:,} XP）"
            )

    if matches:
        lines.append("\n**⚔️ 近期战绩**")
        for m in matches[:5]:
            res = "✅ 胜利" if m["win"] else "❌ 失败"
            dur_min = m["duration"] // 60
            lines.append(
                f"- {res} | **{m['champ_name']}** | `{m['kills']} / {m['deaths']} / {m['assists']}` "
                f"| {dur_min}分钟"
            )

    return "\n".join(lines)


def build_html_card(
    games_done: int,
    mode_name: str,
    passes: list[dict[str, Any]],
    matches: list[dict[str, Any]],
) -> str:
    pass_cards_html = ""
    for p in passes[:3]:
        pct = int(min(100, (p["cur_xp"] / max(1, p["next_xp"])) * 100))
        pass_cards_html += f"""
        <div style="flex:1;min-width:100px;background:#fff;border:1px solid #e5e7eb;
                    border-radius:8px;padding:10px;text-align:center;box-shadow:0 1px 2px rgba(0,0,0,.04);">
          <div style="font-size:12px;color:#374151;height:32px;overflow:hidden;">{p['name']}</div>
          <div style="font-size:17px;font-weight:700;color:#111827;margin:4px 0;">
            {p['level']} / {p['max_level']} 级
          </div>
          <div style="height:6px;background:#e5e7eb;border-radius:3px;overflow:hidden;margin:6px 0;">
            <div style="width:{pct}%;height:100%;background:#3b82f6;"></div>
          </div>
          <div style="font-size:11px;color:#6b7280;">本级 {p['cur_xp']} / {p['next_xp']}</div>
          <div style="font-size:11px;color:#9ca3af;">累计 {p['total_xp']:,} XP</div>
        </div>
        """

    match_rows_html = ""
    for m in matches[:5]:
        bg = "#ecfdf5" if m["win"] else "#fef2f2"
        border = "#a7f3d0" if m["win"] else "#fecaca"
        color = "#059669" if m["win"] else "#dc2626"
        res_txt = "胜利" if m["win"] else "失败"

        items_html = ""
        for iid in m.get("items", []):
            if iid and iid > 0:
                url = DDRAGON_ITEM_URL.format(item_id=iid)
                items_html += (
                    f'<img src="{url}" style="width:22px;height:22px;border-radius:3px;'
                    f'margin-left:2px;vertical-align:middle;" />'
                )

        match_rows_html += f"""
        <div style="display:flex;align-items:center;justify-content:space-between;
                    background:{bg};border:1px solid {border};border-radius:6px;
                    padding:6px 10px;margin-top:6px;">
          <div style="font-size:13px;font-weight:600;color:{color};">
            {m['champ_name']} · {res_txt} {m['kills']} / {m['deaths']} / {m['assists']}
          </div>
          <div>{items_html}</div>
        </div>
        """

    return f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
                max-width:460px;margin:0 auto;padding:10px;background:#f9fafb;border-radius:10px;">
      <div style="display:flex;gap:8px;margin-bottom:10px;">{pass_cards_html}</div>
      <div>{match_rows_html}</div>
      <div style="display:flex;justify-content:space-between;font-size:12px;color:#6b7280;
                  margin-top:10px;padding-top:8px;border-top:1px solid #e5e7eb;">
        <span>对局 {games_done}</span>
        <span>模式 {mode_name}</span>
      </div>
    </div>
    """


def parse_provider_response(channel: str, resp: Any) -> tuple[bool, str]:
    """Validate provider-level JSON status code (PushPlus/Feishu/WeCom/DingTalk often return HTTP 200 on failure)."""
    ch = channel.strip().lower()
    status_code = getattr(resp, "status_code", 0)
    http_ok = bool(getattr(resp, "ok", 200 <= status_code < 300))
    data: Optional[dict[str, Any]] = None
    raw_snippet = ""
    try:
        parsed = resp.json()
        if isinstance(parsed, dict):
            data = parsed
    except Exception:
        pass
    if data is None:
        raw_snippet = str(getattr(resp, "text", "") or "").strip().replace("\n", " ")[:160]

    if not http_ok:
        detail = json.dumps(data, ensure_ascii=False)[:160] if data is not None else raw_snippet
        return False, f"HTTP {status_code}: {detail or 'request failed'}"

    if data is None:
        return True, f"HTTP {status_code}"

    if ch == "pushplus":
        code = data.get("code")
        msg = str(data.get("msg") or "").strip()
        if code is None:
            return True, f"HTTP {status_code}"
        return code == 200, f"code={code} msg={msg}"
    if ch == "feishu":
        code = data.get("code") if "code" in data else data.get("StatusCode", 0)
        msg = str(data.get("msg") or data.get("StatusMessage") or "").strip()
        return code == 0, f"code={code} msg={msg}"
    if ch in ("wecom", "dingtalk"):
        err = data.get("errcode", 0)
        msg = str(data.get("errmsg") or "").strip()
        return err == 0, f"errcode={err} errmsg={msg}"
    return True, f"HTTP {status_code}"


class PushNotifier:
    """Supports PushPlus (HTML), Feishu, WeCom, DingTalk webhooks."""

    def __init__(self, channel: str = "", webhook_or_token: str = "") -> None:
        self.channel = channel.strip().lower()
        self.target = webhook_or_token.strip()

    def is_enabled(self) -> bool:
        return bool(self.channel and self.target)

    def _post(
        self,
        title: str,
        md: str,
        html: str,
        log_fn: Optional[Callable[[str], None]] = None,
        meta: str = "",
    ) -> tuple[bool, str]:
        if not self.is_enabled():
            msg = "未启用推送（渠道或 Token/Webhook 为空）"
            return False, msg

        try:
            if self.channel == "pushplus":
                resp = requests.post(
                    "https://www.pushplus.plus/send",
                    json={"token": self.target, "title": title, "content": html, "template": "html"},
                    timeout=10,
                )
            elif self.channel == "feishu":
                resp = requests.post(
                    self.target, json={"msg_type": "text", "content": {"text": md}}, timeout=10
                )
            elif self.channel == "wecom":
                resp = requests.post(
                    self.target, json={"msg_type": "markdown", "markdown": {"content": md}}, timeout=10
                )
            elif self.channel == "dingtalk":
                resp = requests.post(
                    self.target,
                    json={"msgtype": "markdown", "markdown": {"title": title, "text": md}},
                    timeout=10,
                )
            else:
                msg = f"不支持的推送渠道: {self.channel}"
                if log_fn:
                    log_fn(f"[推送] {msg}")
                return False, msg

            ok, detail = parse_provider_response(self.channel, resp)
            prefix = f"{meta}, " if meta else ""
            if log_fn:
                if ok:
                    log_fn(f"[推送] 已发送至 {self.channel}（{prefix}成功: {detail}）")
                else:
                    log_fn(f"[推送] 发送被拒绝 ({self.channel})（{prefix}{detail}）")
            return ok, detail
        except Exception as e:
            detail = f"请求失败 ({type(e).__name__})"
            if log_fn:
                log_fn(f"[推送] 发送异常 ({self.channel}): {detail}")
            return False, detail

    def send_test_message(self, log_fn: Optional[Callable[[str], None]] = None) -> tuple[bool, str]:
        title = "RiftAssist 推送连通性测试"
        md = "### RiftAssist 推送测试\n如果你看到这条消息，说明当前通道与 Token/Webhook 配置生效。"
        html = (
            "<div style='font-family:sans-serif;padding:12px;border:1px solid #e5e7eb;border-radius:8px;'>"
            "<b>RiftAssist 推送测试</b><p style='margin:6px 0 0;color:#374151;'>"
            "如果你看到这条消息，说明当前通道与 Token/Webhook 配置已生效。</p></div>"
        )
        return self._post(title, md, html, log_fn=log_fn, meta="测试")

    def send_match_report(
        self,
        games_done: int,
        mode_name: str,
        passes: list[dict[str, Any]],
        matches: list[dict[str, Any]],
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> bool:
        if not self.is_enabled():
            return False

        title = f"人机战报：第 {games_done} 局完成 ({mode_name})"
        md = build_markdown_report(games_done, mode_name, passes, matches)
        html = build_html_card(games_done, mode_name, passes, matches) if self.channel == "pushplus" else ""
        meta = f"matches={len(matches)}, passes={len(passes)}"
        ok, _ = self._post(title, md, html, log_fn=log_fn, meta=meta)
        return ok
