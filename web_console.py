"""Zero-dependency lightweight Web Console for host-machine remote monitoring."""

from __future__ import annotations

from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
import json
import os
import threading
import urllib.parse
from typing import Any

import cv2

from config_manager import get_system_free_ram_mb, restore_game_cfg
from input_driver import find_game_window, get_client_rect
from local_files import reverse_lines
from match_monitor import ACTION_TRACE_PATH, _annotate_frame, get_cursor_pos
from vision import (
    analyze_lane_frame,
    capture_window,
    is_own_champion_centered,
)

HTML_PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>RiftAssist 远程控制台</title>
<style>
body{font-family:-apple-system,Segoe UI,sans-serif;max-width:860px;margin:20px auto;padding:0 14px;background:#f3f4f6;color:#111827}
.card{background:#fff;border-radius:10px;padding:16px;margin-bottom:14px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
button{padding:8px 14px;border:0;border-radius:6px;cursor:pointer;font-weight:600;color:#fff;background:#2563eb}
button.warn{background:#d97706} button.danger{background:#dc2626} button.ok{background:#059669}
textarea{width:100%;height:190px;font-family:Consolas,monospace;font-size:12px;border:1px solid #d1d5db;border-radius:6px;padding:8px}
img.thumb{width:180px;border-radius:6px;border:1px solid #e5e7eb;cursor:pointer}
.tag{display:inline-block;padding:3px 8px;border-radius:99px;background:#e0e7ff;color:#1e40af;font-size:12px;font-weight:600}
</style></head><body>
<div class="card">
  <h2 style="margin:0 0 10px">🎮 RiftAssist v1.0 控制台 <span id="phase" class="tag">加载中</span></h2>
  <div id="info" style="font-size:14px;color:#374151;margin-bottom:12px">-</div>
  <div class="row">
    <button class="warn" onclick="act('toggle_pause')">暂停 / 继续</button>
    <button class="warn" id="btnPauseAfter" onclick="act('toggle_pause_after_game')">打完本局暂停</button>
    <button class="danger" onclick="act('stop')">紧急停止</button>
    <button class="ok" onclick="act('export_ai')">导出 AI 5局诊断包</button>
    <button onclick="act('restore_cfg')">还原原版画质</button>
  </div>
</div>
<div class="card">
  <h3 style="margin:0 0 8px">⚙️ config.json 热修改（下一局自动生效）</h3>
  <textarea id="cfg"></textarea>
  <div style="margin-top:8px"><button onclick="saveCfg()">保存配置</button> <span id="msg" style="font-size:13px;color:#059669"></span></div>
</div>
<div class="card">
  <h3 style="margin:0 0 8px">🎥 实时视觉诊断画面 <button style="margin-left:8px;padding:4px 10px;font-size:12px" onclick="refreshLive()">刷新画面</button></h3>
  <img id="liveImg" style="max-width:100%;border-radius:6px;border:1px solid #e5e7eb;display:none" alt="实时画面">
  <div id="liveHint" style="font-size:13px;color:#6b7280">点击“刷新画面”可实时查看脚本当前识别框（红框=英雄，橙框=小兵，紫框=屏蔽HUD，青框=小地图）</div>
</div>
<div class="card">
  <h3 style="margin:0 0 8px">📜 最近日志与监控报告</h3>
  <pre id="logs" style="max-height:200px;overflow:auto;background:#111827;color:#e5e7eb;padding:10px;border-radius:6px;font-size:12px;margin:0"></pre>
</div>
<div class="card">
  <h3 style="margin:0 0 8px">📸 最近异常现场截图 (logs/debug)</h3>
  <div id="imgs" class="row"></div>
</div>
<script>
async function refresh(){
  const s = await (await fetch('/api/status')).json();
  document.getElementById('phase').textContent = s.phase + (s.paused ? ' [已暂停]' : '') + (s.pause_after_game ? ' [预约完局暂停]' : '');
  const bp = document.getElementById('btnPauseAfter');
  if (bp) bp.textContent = s.pause_after_game ? '取消：打完本局暂停' : '打完本局暂停';
  document.getElementById('info').textContent = `已完成: ${s.games_done} 局 | 局内: ${s.in_game_info} | 虚拟机剩余内存: ${s.free_ram_mb} MB`;
  try {
    const lg = await (await fetch('/api/logs')).json();
    document.getElementById('logs').textContent = (lg.logs || []).slice(-25).join('\n') || '暂无日志';
  } catch (e) {}
  const imgs = await (await fetch('/api/debug')).json();
  document.getElementById('imgs').innerHTML = imgs.slice(-6).reverse().map(f =>
    `<a href="/debug/${f}" target="_blank"><img class="thumb" src="/debug/${f}" title="${f}"></a>`
  ).join('') || '<span style="color:#6b7280;font-size:13px">暂无异常截图</span>';
}
function refreshLive(){
  const img = document.getElementById('liveImg');
  img.onload = () => { img.style.display = 'block'; document.getElementById('liveHint').style.display = 'none'; };
  img.onerror = () => { img.style.display = 'none'; document.getElementById('liveHint').style.display = 'block'; document.getElementById('liveHint').textContent = '当前未在对局中或无法捕获游戏窗口'; };
  img.src = '/api/live_frame?t=' + Date.now();
}
async function loadCfg(){
  const c = await (await fetch('/api/config')).json();
  document.getElementById('cfg').value = JSON.stringify(c, null, 2);
}
async function saveCfg(){
  const res = await fetch('/api/config',{method:'POST',body:document.getElementById('cfg').value});
  const data = await res.json();
  document.getElementById('msg').textContent = res.ok ? '已保存并热重载！' : (data.message || '保存失败');
  if(res.ok) await loadCfg();
}
async function act(name){
  const r = await (await fetch('/api/control',{method:'POST',body:JSON.stringify({action:name})})).json();
  alert(r.message || '已执行');
  refresh();
}
loadCfg(); refresh(); setInterval(refresh, 3000);
</script></body></html>
"""


class WebConsoleServer:
    def __init__(self, engine: Any, port: int = 8080, *, host: str = "0.0.0.0") -> None:
        self._host = host
        self._engine = engine
        self._port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._server is not None:
            return
        engine = self._engine

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send_json(self, obj: Any, code: int = 200) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                path = urllib.parse.unquote(self.path.split("?", 1)[0])
                if path == "/":
                    body = HTML_PAGE.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(body)
                elif path == "/api/status":
                    snap = asdict(engine._snap)
                    snap["free_ram_mb"] = get_system_free_ram_mb()
                    self._send_json(snap)
                elif path == "/api/config":
                    self._send_json(asdict(engine._config))
                elif path == "/api/logs":
                    actions: list[str] = []
                    if os.path.isfile(ACTION_TRACE_PATH):
                        try:
                            actions = list(islice(reverse_lines(ACTION_TRACE_PATH), 30))
                            actions.reverse()
                        except OSError:
                            pass
                    self._send_json({
                        "logs": list(getattr(engine, "_recent_logs", [])),
                        "actions": actions,
                    })
                elif path == "/api/live_frame":
                    hwnd = find_game_window()
                    rect = get_client_rect(hwnd) if hwnd else None
                    frame = capture_window(rect) if rect else None
                    if frame is None or rect is None:
                        self.send_error(404)
                        return
                    mm_scale = float(getattr(engine, "_minimap_scale", 1.5))
                    view = analyze_lane_frame(frame, mm_scale)
                    ally = int(view.ally_count >= 2)
                    twr = int(view.tower_visible)
                    cam = int(is_own_champion_centered(frame))
                    shop = int(view.shop_open)
                    info = f"Live {rect.width}x{rect.height} Ally={ally} Twr={twr} Cam={cam} Shop={shop}"
                    vis = _annotate_frame(frame, rect, get_cursor_pos(), mm_scale, info, "LIVE", targets=view.targets)
                    ok_enc, buf = cv2.imencode(".jpg", vis, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
                    if not ok_enc:
                        self.send_error(500)
                        return
                    data = buf.tobytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                elif path == "/api/monitor/latest":
                    rep = os.path.join("logs", "monitor", "LATEST_REPORT.md")
                    if os.path.isfile(rep):
                        with open(rep, "r", encoding="utf-8", errors="ignore") as f:
                            body = f.read().encode("utf-8")
                    else:
                        body = "暂无已完成对局的监控报告（本局结束后自动生成）".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif path == "/api/monitor/reports":
                    root = os.path.join("logs", "monitor")
                    reps: list[dict[str, str]] = []
                    if os.path.isdir(root):
                        for mdir in sorted(os.listdir(root))[-30:]:
                            if os.path.isfile(os.path.join(root, mdir, "report.md")):
                                reps.append({"match": mdir, "url": f"/monitor_report/{mdir}"})
                    self._send_json(reps)
                elif path.startswith("/monitor_report/"):
                    mdir = os.path.basename(path[len("/monitor_report/"):].strip("/"))
                    rpath = os.path.join("logs", "monitor", mdir, "report.md")
                    if mdir and os.path.isfile(rpath):
                        with open(rpath, "rb") as f:
                            body = f.read()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    else:
                        self.send_error(404)
                elif path == "/api/monitor/shots":
                    root = os.path.join("logs", "monitor")
                    items: list[dict[str, str]] = []
                    if os.path.isdir(root):
                        dirs = sorted(
                            d for d in os.listdir(root)
                            if os.path.isdir(os.path.join(root, d, "shots"))
                        )
                        for mdir in dirs[-3:]:
                            sdir = os.path.join(root, mdir, "shots")
                            for fn in sorted(os.listdir(sdir)):
                                if fn.endswith(".jpg"):
                                    items.append({"match": mdir, "file": fn, "url": f"/monitor/{mdir}/{fn}"})
                    self._send_json(items)
                elif path.startswith("/monitor/"):
                    parts = path[len("/monitor/"):].split("/")
                    if len(parts) == 2:
                        mdir, fn = os.path.basename(parts[0]), os.path.basename(parts[1])
                        fpath = os.path.join("logs", "monitor", mdir, "shots", fn)
                        if os.path.isfile(fpath):
                            with open(fpath, "rb") as f:
                                data = f.read()
                            self.send_response(200)
                            self.send_header("Content-Type", "image/jpeg")
                            self.end_headers()
                            self.wfile.write(data)
                            return
                    self.send_error(404)
                elif path == "/api/debug":
                    d = "logs/debug"
                    files = sorted(f for f in os.listdir(d) if f.endswith(".jpg")) if os.path.isdir(d) else []
                    self._send_json(files)
                elif path.startswith("/debug/"):
                    fname = os.path.basename(path[len("/debug/"):])
                    fpath = os.path.join("logs/debug", fname)
                    if os.path.isfile(fpath):
                        with open(fpath, "rb") as f:
                            data = f.read()
                        self.send_response(200)
                        self.send_header("Content-Type", "image/jpeg")
                        self.end_headers()
                        self.wfile.write(data)
                    else:
                        self.send_error(404)
                else:
                    self.send_error(404)

            def do_POST(self) -> None:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 65536:
                        raise ValueError()
                    data = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError()
                except (ValueError, RecursionError):
                    self._send_json({"ok": False, "message": "请提交不超过 64 KiB 的 JSON 对象"}, 400)
                    return
                if self.path == "/api/config":
                    try:
                        engine.update_config(data)
                    except ValueError as exc:
                        self._send_json({"ok": False, "message": str(exc)}, 400)
                    except OSError:
                        self._send_json({"ok": False, "message": "配置写入失败，已保留原设置"}, 500)
                    else:
                        self._send_json({"ok": True})
                elif self.path == "/api/control":
                    action = data.get("action")
                    if action == "toggle_pause":
                        engine.toggle_pause()
                        self._send_json({"message": "已切换暂停/继续状态"})
                    elif action == "toggle_pause_after_game":
                        armed = engine.toggle_pause_after_game()
                        self._send_json({"message": "已预约：本局打完后自动暂停" if armed else "已取消本局完自动暂停"})
                    elif action == "stop":
                        engine.stop()
                        self._send_json({"message": "已发送停止指令"})
                    elif action == "export_ai":
                        p = engine._tel.export_ai_review_bundle(last_n=5, current_params=asdict(engine._config))
                        self._send_json({"message": f"已导出诊断包: {p or '暂无对局数据'}"})
                    elif action == "test_push":
                        ok, detail = engine.send_test_push()
                        self._send_json({"ok": ok, "message": detail})
                    elif action == "restore_cfg":
                        ok = restore_game_cfg(engine._lcu.get_client_dir(), engine._config.client_launch_path)
                        self._send_json({"message": "已还原原版画质" if ok else "未找到备份文件"})
                    else:
                        self._send_json({"message": "未知指令"}, 400)
                else:
                    self.send_error(404)

        self._server = ThreadingHTTPServer((self._host, self._port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
