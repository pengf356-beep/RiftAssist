"""Modern dark-mode Tkinter control panel for LoLBot-Coop v3.0 (PyInstaller single-EXE ready)."""

from __future__ import annotations

from dataclasses import asdict, replace
import ctypes
import datetime
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import webbrowser

from config_manager import (
    BotConfig,
    get_app_dir,
    get_system_free_ram_mb,
    load_config,
    restore_game_cfg,
)

# Anchor working directory to the EXE / script directory so config.json & logs/ stay portable
APP_DIR = get_app_dir()
try:
    os.chdir(APP_DIR)
except OSError:
    pass

from bot_engine import BotSnapshot, CoopBotEngine, NAME_TO_ID, PRESET_CHAMPIONS
from game_config import apply_optimal_settings
from input_driver import SendInputBackend, find_game_window, focus_window, get_client_rect, is_admin

ID_TO_NAME = {cid: name for name, cid in PRESET_CHAMPIONS}

DIFF_TO_LABEL = {"intro": "入门人机", "beginner": "新手人机", "intermediate": "一般人机"}
LABEL_TO_DIFF = {v: k for k, v in DIFF_TO_LABEL.items()}
LANE_TO_LABEL = {"mid": "中路", "bot": "下路", "top": "上路"}
LABEL_TO_LANE = {v: k for k, v in LANE_TO_LABEL.items()}
PUSH_LABELS = {"": "关闭推送", "pushplus": "PushPlus (微信卡片)", "feishu": "飞书 Webhook", "wecom": "企业微信 Webhook", "dingtalk": "钉钉 Webhook"}
LABEL_TO_PUSH = {v: k for k, v in PUSH_LABELS.items()}

# Refined Obsidian + Hextech Gold dark palette
C_BG = "#0B0F17"
C_CARD = "#121826"
C_CARD_ALT = "#161E2E"
C_BORDER = "#1F2937"
C_INPUT = "#0D1320"
C_INPUT_BORDER = "#2A3548"
C_TEXT = "#F1F5F9"
C_MUTED = "#94A3B8"
C_SUBTLE = "#64748B"

C_GOLD = "#C89B3C"
C_GOLD_HOVER = "#DCB04F"
C_BLUE = "#2563EB"
C_BLUE_HOVER = "#3B82F6"
C_GREEN = "#059669"
C_GREEN_HOVER = "#10B981"
C_RED = "#DC2626"
C_RED_HOVER = "#EF4444"
C_AMBER = "#D97706"
C_BTN = "#1E2638"
C_BTN_HOVER = "#2A354D"

FONT_UI = "Microsoft YaHei UI"
FONT_MONO = "Consolas"


def _enable_dpi_awareness() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _apply_dark_titlebar(root: tk.Tk) -> None:
    """Use Win10/11 immersive dark titlebar so the window frame matches the obsidian theme."""
    try:
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
        val = ctypes.c_int(1)
        # Attribute 20 = Win10 2004+ / Win11, 19 = older Win10 builds
        for attr in (20, 19):
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)
            )
            if res == 0:
                break
    except Exception:
        pass


class FlatButton(tk.Button):
    """Clean flat button with smooth hover color feedback."""

    def __init__(
        self,
        master: tk.Misc,
        text: str,
        command,
        bg: str = C_BTN,
        hover_bg: str = C_BTN_HOVER,
        fg: str = C_TEXT,
        font=(FONT_UI, 9),
        padx: int = 14,
        pady: int = 7,
        **kwargs,
    ) -> None:
        super().__init__(
            master,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover_bg,
            activeforeground=fg,
            font=font,
            relief="flat",
            bd=0,
            highlightthickness=0,
            padx=padx,
            pady=pady,
            cursor="hand2",
            **kwargs,
        )
        self._bg = bg
        self._hover_bg = hover_bg
        self.bind("<Enter>", lambda _e: self.configure(bg=self._hover_bg))
        self.bind("<Leave>", lambda _e: self.configure(bg=self._bg))

    def set_colors(self, bg: str, hover_bg: str, fg: str = C_TEXT) -> None:
        self._bg = bg
        self._hover_bg = hover_bg
        self.configure(bg=bg, fg=fg, activebackground=hover_bg, activeforeground=fg)


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("RiftAssist v1.0")
        self.geometry("920x700")
        self.minsize(850, 620)
        self.configure(bg=C_BG)

        self._load_window_icon()
        self._style_ttk()

        self._ui_queue: queue.SimpleQueue[tuple[str, object]] = queue.SimpleQueue()
        self._cfg = load_config()
        self._engine = CoopBotEngine(
            on_log=self._post_log,
            on_status=self._post_status,
        )
        self._active_tab = "main"

        self._build_ui()
        self._populate_from_config(self._cfg)
        self.after(20, lambda: _apply_dark_titlebar(self))
        self._refresh_sys_metrics()
        self._drain_ui_queue()

        if not is_admin():
            self._append_log(
                "[警告] 当前未以管理员权限运行！国服游戏为高权限进程，请右键以管理员身份运行本程序。"
            )
        else:
            self._append_log("[通过] 已获取管理员权限，可正常向国服游戏窗口发送局内键鼠输入。")
        self._append_log(f"[提示] 工作目录：{APP_DIR}（config.json 与 logs/ 保存在同级目录）")

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        if "--autostart" in __import__("sys").argv:
            self._append_log("[自动启动] 检测到 --autostart 参数，将在 1.2 秒后自动启动引擎。")
            self.after(1200, self._on_toggle)

    def _load_window_icon(self) -> None:
        candidates = []
        if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
            candidates.append(os.path.join(sys._MEIPASS, "app_icon.ico"))
        candidates.append(os.path.join(APP_DIR, "app_icon.ico"))
        for p in candidates:
            if os.path.isfile(p):
                try:
                    self.iconbitmap(p)
                    return
                except Exception:
                    pass

    def _style_ttk(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("TFrame", background=C_BG)
        style.configure("Card.TFrame", background=C_CARD)
        style.configure(
            "Dark.TCombobox",
            fieldbackground=C_INPUT,
            background=C_BTN,
            foreground=C_TEXT,
            arrowcolor=C_MUTED,
            bordercolor=C_INPUT_BORDER,
            lightcolor=C_INPUT_BORDER,
            darkcolor=C_INPUT_BORDER,
            padding=(6, 4),
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", C_INPUT)],
            selectbackground=[("readonly", C_INPUT)],
            selectforeground=[("readonly", C_TEXT)],
            background=[("active", C_BTN_HOVER)],
        )
        style.configure(
            "Dark.Vertical.TScrollbar",
            background=C_BTN,
            troughcolor=C_INPUT,
            bordercolor=C_INPUT,
            arrowcolor=C_MUTED,
            relief="flat",
        )
        style.map("Dark.Vertical.TScrollbar", background=[("active", C_BTN_HOVER)])
        self.option_add("*TCombobox*Listbox.background", C_CARD)
        self.option_add("*TCombobox*Listbox.foreground", C_TEXT)
        self.option_add("*TCombobox*Listbox.selectBackground", C_GOLD)
        self.option_add("*TCombobox*Listbox.selectForeground", C_BG)
        self.option_add("*TCombobox*Listbox.font", (FONT_UI, 9))

    def _make_card(self, parent: tk.Misc, title: str | None = None, right_widget_cb=None) -> tk.Frame:
        outer = tk.Frame(parent, bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1)
        outer.pack(fill="x", pady=(0, 10))
        if title:
            hdr = tk.Frame(outer, bg=C_CARD)
            hdr.pack(fill="x", padx=14, pady=(10, 4))
            tk.Label(
                hdr,
                text=title,
                bg=C_CARD,
                fg=C_TEXT,
                font=(FONT_UI, 9, "bold"),
            ).pack(side="left")
            if right_widget_cb:
                right_widget_cb(hdr)
        return outer

    def _make_entry(self, parent: tk.Misc, var: tk.StringVar, width: int = 12) -> tk.Entry:
        ent = tk.Entry(
            parent,
            textvariable=var,
            width=width,
            bg=C_INPUT,
            fg=C_TEXT,
            insertbackground=C_GOLD,
            font=(FONT_UI, 9),
            relief="flat",
            highlightbackground=C_INPUT_BORDER,
            highlightcolor=C_GOLD,
            highlightthickness=1,
        )
        return ent

    def _make_check(self, parent: tk.Misc, text: str, var: tk.BooleanVar) -> tk.Checkbutton:
        return tk.Checkbutton(
            parent,
            text=text,
            variable=var,
            bg=C_CARD,
            fg=C_TEXT,
            activebackground=C_CARD,
            activeforeground=C_TEXT,
            selectcolor=C_INPUT,
            font=(FONT_UI, 9),
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )

    def _build_ui(self) -> None:
        container = tk.Frame(self, bg=C_BG)
        container.pack(fill="both", expand=True, padx=16, pady=14)

        # ── Header Banner ──
        header = tk.Frame(container, bg=C_BG)
        header.pack(fill="x", pady=(0, 10))

        title_left = tk.Frame(header, bg=C_BG)
        title_left.pack(side="left")

        brand_row = tk.Frame(title_left, bg=C_BG)
        brand_row.pack(anchor="w")
        tk.Label(
            brand_row,
            text="RiftAssist",
            bg=C_BG,
            fg=C_TEXT,
            font=(FONT_UI, 15, "bold"),
        ).pack(side="left")
        tk.Label(
            brand_row,
            text=" v1.0 ",
            bg="#262012",
            fg=C_GOLD,
            font=(FONT_MONO, 8, "bold"),
            padx=4,
            pady=1,
        ).pack(side="left", padx=(8, 0), pady=(3, 0))
        tk.Label(
            title_left,
            text="国服峡谷人机自动助手 · 低负载 GPU-P 虚拟机专用",
            bg=C_BG,
            fg=C_MUTED,
            font=(FONT_UI, 8),
        ).pack(anchor="w", pady=(1, 0))

        badges = tk.Frame(header, bg=C_BG)
        badges.pack(side="right", anchor="center")

        self._pill_state = tk.Label(
            badges,
            text="● 已停止",
            bg=C_CARD_ALT,
            fg=C_MUTED,
            font=(FONT_UI, 9, "bold"),
            padx=10,
            pady=4,
        )
        self._pill_state.pack(side="left", padx=(0, 6))

        admin_ok = is_admin()
        tk.Label(
            badges,
            text="管理员 ✓" if admin_ok else "非管理员 !",
            bg="#0D281E" if admin_ok else "#2E1215",
            fg="#34D399" if admin_ok else "#F87171",
            font=(FONT_UI, 8, "bold"),
            padx=8,
            pady=4,
        ).pack(side="left", padx=(0, 6))

        self._pill_games = tk.Label(
            badges,
            text="已完成 0 局",
            bg=C_CARD_ALT,
            fg=C_GOLD,
            font=(FONT_UI, 9, "bold"),
            padx=10,
            pady=4,
        )
        self._pill_games.pack(side="left")

        # ── Live Telemetry Strip ──
        tele = tk.Frame(container, bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1)
        tele.pack(fill="x", pady=(0, 10))
        tele_inner = tk.Frame(tele, bg=C_CARD)
        tele_inner.pack(fill="x", padx=14, pady=8)

        self._lbl_lcu = tk.Label(
            tele_inner,
            text="LCU：未连接",
            bg=C_CARD,
            fg=C_MUTED,
            font=(FONT_UI, 9, "bold"),
        )
        self._lbl_lcu.pack(side="left")

        tk.Label(tele_inner, text="  |  ", bg=C_CARD, fg=C_BORDER).pack(side="left")

        self._lbl_ingame = tk.Label(
            tele_inner,
            text="局内：等待对局（支持一键设 1280×720 无边框 + 100% 缩放）",
            bg=C_CARD,
            fg=C_MUTED,
            font=(FONT_UI, 9),
        )
        self._lbl_ingame.pack(side="left", fill="x", expand=True)

        self._lbl_ram = tk.Label(
            tele_inner,
            text="可用内存：- MB",
            bg=C_CARD,
            fg=C_SUBTLE,
            font=(FONT_MONO, 8),
        )
        self._lbl_ram.pack(side="right")

        # ── Segmented Tab Bar ──
        tab_bar = tk.Frame(container, bg=C_BG)
        tab_bar.pack(fill="x", pady=(0, 10))

        self._btn_tab_main = FlatButton(
            tab_bar,
            text="控制台与日志",
            command=lambda: self._switch_tab("main"),
            bg=C_CARD_ALT,
            hover_bg=C_BTN_HOVER,
            fg=C_GOLD,
            font=(FONT_UI, 9, "bold"),
            padx=14,
            pady=5,
        )
        self._btn_tab_main.pack(side="left", padx=(0, 6))

        self._btn_tab_adv = FlatButton(
            tab_bar,
            text="进阶参数与推送设置",
            command=lambda: self._switch_tab("adv"),
            bg=C_BG,
            hover_bg=C_CARD_ALT,
            fg=C_MUTED,
            font=(FONT_UI, 9),
            padx=14,
            pady=5,
        )
        self._btn_tab_adv.pack(side="left")

        tk.Label(
            tab_bar,
            text="全局热键：F9 暂停/继续  ·  F10 紧急停止",
            bg=C_BG,
            fg=C_SUBTLE,
            font=(FONT_UI, 8),
        ).pack(side="right", pady=(4, 0))

        # ── Content Stack ──
        self._stack = tk.Frame(container, bg=C_BG)
        self._stack.pack(fill="both", expand=True)

        self._page_main = tk.Frame(self._stack, bg=C_BG)
        self._page_adv = tk.Frame(self._stack, bg=C_BG)

        self._build_main_tab(self._page_main)
        self._build_adv_tab(self._page_adv)

        self._page_main.pack(fill="both", expand=True)

    def _build_main_tab(self, parent: tk.Frame) -> None:
        # Card 1: Match Config
        cfg_card = self._make_card(parent, "对局与策略配置")

        row1 = tk.Frame(cfg_card, bg=C_CARD)
        row1.pack(fill="x", padx=14, pady=(4, 8))

        tk.Label(row1, text="人机难度", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).pack(side="left")
        self._diff_var = tk.StringVar(value="入门人机")
        ttk.Combobox(
            row1,
            textvariable=self._diff_var,
            values=list(LABEL_TO_DIFF.keys()),
            state="readonly",
            width=10,
            style="Dark.TCombobox",
        ).pack(side="left", padx=(6, 16))

        tk.Label(row1, text="推进分路", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).pack(side="left")
        self._lane_var = tk.StringVar(value="下路")
        ttk.Combobox(
            row1,
            textvariable=self._lane_var,
            values=list(LABEL_TO_LANE.keys()),
            state="readonly",
            width=7,
            style="Dark.TCombobox",
        ).pack(side="left", padx=(6, 16))

        tk.Label(row1, text="目标局数(0无限)", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).pack(side="left")
        self._max_games_var = tk.StringVar(value="0")
        self._make_entry(row1, self._max_games_var, width=6).pack(side="left", padx=(6, 16), ipady=3)

        tk.Label(row1, text="通行证目标级(0不限)", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).pack(side="left")
        self._pass_lv_var = tk.StringVar(value="0")
        self._make_entry(row1, self._pass_lv_var, width=6).pack(side="left", padx=(6, 0), ipady=3)

        row2 = tk.Frame(cfg_card, bg=C_CARD)
        row2.pack(fill="x", padx=14, pady=(0, 8))

        tk.Label(row2, text="首选英雄", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).pack(side="left")
        self._champs_var = tk.StringVar()
        self._make_entry(row2, self._champs_var, width=40).pack(
            side="left", fill="x", expand=True, padx=(6, 8), ipady=3
        )
        FlatButton(
            row2,
            text="默认远程池",
            command=self._reset_default_champs,
            bg=C_BTN,
            hover_bg=C_BTN_HOVER,
            fg=C_MUTED,
            font=(FONT_UI, 8),
            padx=9,
            pady=4,
        ).pack(side="right")

        row3 = tk.Frame(cfg_card, bg=C_CARD)
        row3.pack(fill="x", padx=14, pady=(0, 10))

        self._auto_buy_var = tk.BooleanVar(value=True)
        self._auto_skill_var = tk.BooleanVar(value=True)
        self._ranged_kite_var = tk.BooleanVar(value=True)
        self._auto_opt_cfg_var = tk.BooleanVar(value=True)
        self._human_rest_var = tk.BooleanVar(value=True)
        self._enable_monitor_var = tk.BooleanVar(value=True)
        self._auto_shutdown_var = tk.BooleanVar(value=False)

        for label, var in (
            ("自动买装", self._auto_buy_var),
            ("自动加点", self._auto_skill_var),
            ("远程走A", self._ranged_kite_var),
            ("自动优化画质", self._auto_opt_cfg_var),
            ("同步诊断监控", self._enable_monitor_var),
            ("拟真休眠", self._human_rest_var),
            ("达标关机", self._auto_shutdown_var),
        ):
            self._make_check(row3, label, var).pack(side="left", padx=(0, 10))

        # Primary Action Bar
        act_row = tk.Frame(parent, bg=C_BG)
        act_row.pack(fill="x", pady=(0, 8))

        self._btn_toggle = FlatButton(
            act_row,
            text="▶  开始人机挂机",
            command=self._on_toggle,
            bg=C_GOLD,
            hover_bg=C_GOLD_HOVER,
            fg=C_BG,
            font=(FONT_UI, 10, "bold"),
            padx=20,
            pady=8,
        )
        self._btn_toggle.pack(side="left", padx=(0, 8))

        self._btn_pause = FlatButton(
            act_row,
            text="⏸ 暂停/继续",
            command=self._engine.toggle_pause,
            bg=C_BTN,
            hover_bg=C_BTN_HOVER,
            fg=C_TEXT,
            font=(FONT_UI, 9),
            padx=11,
            pady=8,
        )
        self._btn_pause.pack(side="left", padx=(0, 6))

        self._btn_pause_after = FlatButton(
            act_row,
            text="⏳ 打完本局暂停",
            command=self._engine.toggle_pause_after_game,
            bg=C_BTN,
            hover_bg=C_BTN_HOVER,
            fg=C_TEXT,
            font=(FONT_UI, 9),
            padx=11,
            pady=8,
        )
        self._btn_pause_after.pack(side="left", padx=(0, 6))

        FlatButton(
            act_row,
            text="⚡ 一键优化画质/缩放",
            command=self._on_optimize_game_cfg,
            bg=C_GREEN,
            hover_bg=C_GREEN_HOVER,
            fg="#FFFFFF",
            font=(FONT_UI, 9, "bold"),
            padx=11,
            pady=8,
        ).pack(side="left", padx=(0, 6))

        FlatButton(
            act_row,
            text="↺ 还原画质",
            command=self._on_restore_game_cfg,
            bg=C_BTN,
            hover_bg=C_BTN_HOVER,
            fg=C_TEXT,
            font=(FONT_UI, 9),
            padx=10,
            pady=8,
        ).pack(side="left", padx=(0, 6))

        FlatButton(
            act_row,
            text="🌐 Web 控制台",
            command=self._on_open_web,
            bg=C_BLUE,
            hover_bg=C_BLUE_HOVER,
            fg="#FFFFFF",
            font=(FONT_UI, 9, "bold"),
            padx=11,
            pady=8,
        ).pack(side="right")

        # Secondary Diagnostics Strip
        util_row = tk.Frame(parent, bg=C_BG)
        util_row.pack(fill="x", pady=(0, 10))

        for txt, cb in (
            ("检测 LCU 连接", self._on_test_lcu),
            ("测试局内键鼠", self._on_test_input),
            ("打开监控报告目录", self._on_open_monitor_dir),
            ("导出 AI 5局诊断包", self._on_export_ai),
            ("打开程序目录", self._on_open_dir),
        ):
            FlatButton(
                util_row,
                text=txt,
                command=cb,
                bg=C_CARD,
                hover_bg=C_BTN,
                fg=C_MUTED,
                font=(FONT_UI, 8),
                padx=10,
                pady=4,
            ).pack(side="left", padx=(0, 6))

        # Log Console Card
        log_card = tk.Frame(parent, bg=C_CARD, highlightbackground=C_BORDER, highlightthickness=1)
        log_card.pack(fill="both", expand=True)

        log_hdr = tk.Frame(log_card, bg=C_CARD)
        log_hdr.pack(fill="x", padx=12, pady=(8, 4))
        tk.Label(
            log_hdr,
            text="实时运行日志",
            bg=C_CARD,
            fg=C_TEXT,
            font=(FONT_UI, 9, "bold"),
        ).pack(side="left")
        FlatButton(
            log_hdr,
            text="清空日志",
            command=self._clear_log,
            bg=C_CARD,
            hover_bg=C_BTN,
            fg=C_SUBTLE,
            font=(FONT_UI, 8),
            padx=8,
            pady=2,
        ).pack(side="right")

        log_body = tk.Frame(log_card, bg=C_INPUT)
        log_body.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        self._log_box = tk.Text(
            log_body,
            bg=C_INPUT,
            fg="#CBD5E1",
            font=(FONT_MONO, 9),
            relief="flat",
            state="disabled",
            wrap="word",
            padx=10,
            pady=8,
            bd=0,
            highlightthickness=0,
        )
        self._log_box.tag_configure("ts", foreground=C_SUBTLE)
        self._log_box.tag_configure("ok", foreground="#34D399")
        self._log_box.tag_configure("warn", foreground="#FBBF24")
        self._log_box.tag_configure("err", foreground="#F87171")
        self._log_box.tag_configure("info", foreground="#38BDF8")

        scroll = ttk.Scrollbar(
            log_body,
            orient="vertical",
            command=self._log_box.yview,
            style="Dark.Vertical.TScrollbar",
        )
        self._log_box.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self._log_box.pack(side="left", fill="both", expand=True)

    def _build_adv_tab(self, parent: tk.Frame) -> None:
        # Card A: In-Game Thresholds & Web Port
        c1 = self._make_card(parent, "局内生存阈值与 Web 远程监控")
        g1 = tk.Frame(c1, bg=C_CARD)
        g1.pack(fill="x", padx=14, pady=(4, 12))

        self._retreat_hp_var = tk.StringVar()
        self._potion_hp_var = tk.StringVar()
        self._buy_gold_var = tk.StringVar()
        self._web_port_var = tk.StringVar()

        fields = [
            ("残血撤退比例 (0~1)", self._retreat_hp_var, 8),
            ("自动喝药比例 (0~1)", self._potion_hp_var, 8),
            ("主动回城买装金币", self._buy_gold_var, 8),
            ("Web 控制台端口", self._web_port_var, 8),
        ]
        for idx, (lbl, var, w) in enumerate(fields):
            col = tk.Frame(g1, bg=C_CARD)
            col.grid(row=0, column=idx, sticky="w", padx=(0, 20))
            tk.Label(col, text=lbl, bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 8)).pack(anchor="w")
            self._make_entry(col, var, width=w).pack(anchor="w", pady=(4, 0), ipady=3)

        # Card B: VM 6GB OOM Guard
        c2 = self._make_card(parent, "6GB 虚拟机客户端防内存泄漏 (OOM)")
        r2a = tk.Frame(c2, bg=C_CARD)
        r2a.pack(fill="x", padx=14, pady=(4, 8))

        tk.Label(r2a, text="客户端内存重启阈值 (MB，0关闭)", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).pack(side="left")
        self._oom_mb_var = tk.StringVar()
        self._make_entry(r2a, self._oom_mb_var, width=8).pack(side="left", padx=(8, 0), ipady=3)

        r2b = tk.Frame(c2, bg=C_CARD)
        r2b.pack(fill="x", padx=14, pady=(0, 12))
        tk.Label(r2b, text="客户端启动路径（留空则仅告警不强杀）", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).pack(anchor="w")
        path_row = tk.Frame(r2b, bg=C_CARD)
        path_row.pack(fill="x", pady=(4, 0))
        self._client_path_var = tk.StringVar()
        self._make_entry(path_row, self._client_path_var, width=50).pack(
            side="left", fill="x", expand=True, padx=(0, 8), ipady=3
        )
        FlatButton(
            path_row,
            text="浏览...",
            command=self._browse_client_exe,
            bg=C_BTN,
            hover_bg=C_BTN_HOVER,
            fg=C_TEXT,
            font=(FONT_UI, 8),
            padx=12,
            pady=4,
        ).pack(side="right")

        # Card C: Push Notifications
        c3 = self._make_card(parent, "战绩与通行证进度推送（对局结束后自动发送）")
        r3a = tk.Frame(c3, bg=C_CARD)
        r3a.pack(fill="x", padx=14, pady=(4, 8))
        tk.Label(r3a, text="推送渠道", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).pack(side="left")
        self._push_chan_var = tk.StringVar(value="关闭推送")
        ttk.Combobox(
            r3a,
            textvariable=self._push_chan_var,
            values=list(LABEL_TO_PUSH.keys()),
            state="readonly",
            width=22,
            style="Dark.TCombobox",
        ).pack(side="left", padx=(8, 0))
        FlatButton(
            r3a,
            text="测试推送",
            command=self._on_test_push,
            bg=C_BTN,
            hover_bg=C_BTN_HOVER,
            fg=C_TEXT,
            font=(FONT_UI, 8),
            padx=12,
            pady=3,
        ).pack(side="right")

        r3b = tk.Frame(c3, bg=C_CARD)
        r3b.pack(fill="x", padx=14, pady=(0, 12))
        tk.Label(r3b, text="PushPlus Token 或群机器人 Webhook 地址", bg=C_CARD, fg=C_MUTED, font=(FONT_UI, 9)).pack(anchor="w")
        self._push_target_var = tk.StringVar()
        self._make_entry(r3b, self._push_target_var, width=60).pack(
            fill="x", pady=(4, 0), ipady=3
        )

        # Save Bar
        save_bar = tk.Frame(parent, bg=C_BG)
        save_bar.pack(fill="x", pady=(4, 0))
        FlatButton(
            save_bar,
            text="💾 保存全部配置并热生效",
            command=self._on_save_all_config,
            bg=C_GOLD,
            hover_bg=C_GOLD_HOVER,
            fg=C_BG,
            font=(FONT_UI, 9, "bold"),
            padx=18,
            pady=8,
        ).pack(side="left")
        self._lbl_save_hint = tk.Label(save_bar, text="", bg=C_BG, fg="#34D399", font=(FONT_UI, 9))
        self._lbl_save_hint.pack(side="left", padx=(12, 0))

    def _switch_tab(self, name: str) -> None:
        if name == self._active_tab:
            return
        self._active_tab = name
        self._page_main.pack_forget()
        self._page_adv.pack_forget()
        if name == "main":
            self._page_main.pack(fill="both", expand=True)
            self._btn_tab_main.set_colors(C_CARD_ALT, C_BTN_HOVER, C_GOLD)
            self._btn_tab_main.configure(font=(FONT_UI, 9, "bold"))
            self._btn_tab_adv.set_colors(C_BG, C_CARD_ALT, C_MUTED)
            self._btn_tab_adv.configure(font=(FONT_UI, 9))
        else:
            self._page_adv.pack(fill="both", expand=True)
            self._btn_tab_adv.set_colors(C_CARD_ALT, C_BTN_HOVER, C_GOLD)
            self._btn_tab_adv.configure(font=(FONT_UI, 9, "bold"))
            self._btn_tab_main.set_colors(C_BG, C_CARD_ALT, C_MUTED)
            self._btn_tab_main.configure(font=(FONT_UI, 9))

    def _populate_from_config(self, cfg: BotConfig) -> None:
        self._diff_var.set(DIFF_TO_LABEL.get(cfg.difficulty, "入门人机"))
        self._lane_var.set(LANE_TO_LABEL.get(cfg.lane, "下路"))
        self._max_games_var.set(str(cfg.max_games))
        self._pass_lv_var.set(str(cfg.target_pass_level))
        names = [ID_TO_NAME.get(cid, str(cid)) for cid in cfg.preferred_champions]
        self._champs_var.set(",".join(names))

        self._auto_buy_var.set(cfg.auto_buy)
        self._auto_skill_var.set(cfg.auto_skill)
        self._ranged_kite_var.set(cfg.ranged_kiting)
        self._auto_opt_cfg_var.set(cfg.auto_optimize_game_cfg)
        self._human_rest_var.set(cfg.enable_human_rest)
        self._enable_monitor_var.set(cfg.enable_monitor)
        self._auto_shutdown_var.set(cfg.auto_shutdown_on_done)

        self._retreat_hp_var.set(str(cfg.retreat_hp_ratio))
        self._potion_hp_var.set(str(cfg.potion_hp_ratio))
        self._buy_gold_var.set(str(cfg.proactive_buy_gold))
        self._web_port_var.set(str(cfg.web_console_port))
        self._oom_mb_var.set(str(cfg.client_oom_limit_mb))
        self._client_path_var.set(cfg.client_launch_path)
        self._push_chan_var.set(PUSH_LABELS.get(cfg.push_channel.lower(), "关闭推送"))
        self._push_target_var.set(cfg.push_target)

    def _reset_default_champs(self) -> None:
        self._champs_var.set(",".join(name for name, _ in PRESET_CHAMPIONS[:10]))

    def _browse_client_exe(self) -> None:
        path = filedialog.askopenfilename(
            title="选择英雄联盟 / WeGame 启动程序",
            filetypes=[("可执行文件", "*.exe"), ("所有文件", "*.*")],
        )
        if path:
            self._client_path_var.set(path)

    def _collect_config(self) -> BotConfig:
        base = replace(self._cfg)
        base.difficulty = LABEL_TO_DIFF.get(self._diff_var.get(), "intro")
        base.lane = LABEL_TO_LANE.get(self._lane_var.get(), "bot")

        def number(raw: str, label: str, convert=int):
            try:
                return convert(raw.strip())
            except ValueError as exc:
                raise ValueError(f"请检查{label}的数值") from exc

        base.max_games = number(self._max_games_var.get(), "目标局数")
        base.target_pass_level = number(self._pass_lv_var.get(), "通行证等级")

        champ_ids: list[int] = []
        for raw in self._champs_var.get().replace("，", ",").split(","):
            token = raw.strip()
            if not token:
                continue
            if token.isdigit():
                champ_ids.append(int(token))
            elif token in NAME_TO_ID:
                champ_ids.append(NAME_TO_ID[token])
            else:
                raise ValueError(f"无法识别英雄名称 {token}")
        base.preferred_champions = champ_ids

        base.auto_buy = self._auto_buy_var.get()
        base.auto_skill = self._auto_skill_var.get()
        base.ranged_kiting = self._ranged_kite_var.get()
        base.auto_optimize_game_cfg = self._auto_opt_cfg_var.get()
        base.enable_human_rest = self._human_rest_var.get()
        base.enable_monitor = self._enable_monitor_var.get()
        base.auto_shutdown_on_done = self._auto_shutdown_var.get()

        base.retreat_hp_ratio = number(self._retreat_hp_var.get(), "撤退比例", float)
        base.potion_hp_ratio = number(self._potion_hp_var.get(), "药水比例", float)
        base.proactive_buy_gold = number(self._buy_gold_var.get(), "回城金币")
        base.web_console_port = number(self._web_port_var.get(), "控制台端口")
        base.client_oom_limit_mb = number(self._oom_mb_var.get(), "内存上限")
        base.client_launch_path = self._client_path_var.get().strip()
        base.push_channel = LABEL_TO_PUSH.get(self._push_chan_var.get(), "")
        base.push_target = self._push_target_var.get().strip()

        # The web console may have changed other fields since the GUI was drawn.
        changes = {k: v for k, v in asdict(base).items() if v != getattr(self._cfg, k)}
        self._cfg = self._engine.update_config(changes)
        self._populate_from_config(self._cfg)
        return self._cfg

    def report_callback_exception(self, exc, value, traceback) -> None:
        if issubclass(exc, (ValueError, OSError)):
            messagebox.showerror("操作未完成", str(value), parent=self)
            return
        super().report_callback_exception(exc, value, traceback)

    def _on_save_all_config(self) -> None:
        self._collect_config()
        self._lbl_save_hint.configure(text="✓ 已写入 config.json 并生效")
        self._append_log("[通过] 已保存 config.json，端口变更需重启，分路设置下局生效。")
        self.after(3000, lambda: self._lbl_save_hint.configure(text=""))

    def _on_toggle(self) -> None:
        if self._engine.is_running():
            self._engine.stop()
        else:
            self._engine.start(self._collect_config())

    def _on_optimize_game_cfg(self) -> None:
        cfg = self._collect_config()

        def work() -> None:
            apply_optimal_settings(
                self._engine._lcu,
                log_fn=self._post_log,
                extra_hint=cfg.client_launch_path,
            )

        threading.Thread(target=work, daemon=True).start()

    def _on_restore_game_cfg(self) -> None:
        cfg = self._collect_config()

        def work() -> None:
            self._engine._lcu.connect()
            ok = restore_game_cfg(self._engine._lcu.get_client_dir(), cfg.client_launch_path)
            if ok:
                msg = "[通过] 已从 game.cfg.bot_bak 还原原版游戏画质与分辨率设置。"
            else:
                msg = "[警告] 未找到 game.cfg.bot_bak 备份文件（可能尚未优化过，或未找到游戏目录）。"
            self._post_log(msg)

        threading.Thread(target=work, daemon=True).start()

    def _on_open_web(self) -> None:
        port = self._collect_config().web_console_port
        webbrowser.open(f"http://127.0.0.1:{port}")

    def _on_test_push(self) -> None:
        cfg = self._collect_config()
        if not cfg.push_channel or not cfg.push_target:
            self._append_log("[警告] 请先选择推送渠道并填写 Token / Webhook 地址后再测试。")
            return
        self._lbl_save_hint.configure(text="正在发送测试推送…")

        def work() -> None:
            ok, detail = self._engine.send_test_push()
            hint = f"✓ 测试推送成功 ({detail})" if ok else f"✗ 推送失败: {detail[:60]}"
            self._post_ui(lambda: self._lbl_save_hint.configure(text=hint))

        threading.Thread(target=work, daemon=True).start()

    def _on_test_lcu(self) -> None:
        def work() -> None:
            msg = self._engine.test_lcu()
            tag = "[通过] " if "成功" in msg else "[警告] "
            self._post_log(tag + msg)

        threading.Thread(target=work, daemon=True).start()

    def _on_test_input(self) -> None:
        def work() -> None:
            hwnd = find_game_window()
            if not hwnd:
                self._post_log("[警告] 未检测到运行中的 League of Legends.exe（请先进入训练营或人机对局）。")
                return
            rect = get_client_rect(hwnd)
            if not rect:
                self._post_log("[失败] 无法获取游戏窗口客户区坐标。")
                return
            self._post_log("[提示] 2 秒后将在游戏画面中心发送右键移动 + 空格居中...")
            time.sleep(2.0)
            focus_window(hwnd)
            time.sleep(0.2)
            inp = SendInputBackend()
            cx, cy = rect.rel(0.56, 0.45)
            inp.click(cx, cy, button="right", jitter=0)
            time.sleep(0.2)
            inp.tap_key("SPACE")
            self._post_log("[通过] 测试键鼠已发送：若英雄移动则说明软件输入正常，否则需要硬件键鼠。")

        threading.Thread(target=work, daemon=True).start()

    def _on_export_ai(self) -> None:
        cfg = self._collect_config()
        path = self._engine._tel.export_ai_review_bundle(last_n=5, current_params=asdict(cfg))
        if path:
            self._append_log(f"[通过] 已导出 AI 复盘诊断包：{os.path.abspath(path)}")
        else:
            self._append_log("[提示] 暂无已完成对局的遥测记录，完成至少 1 局后可导出。")

    def _on_open_monitor_dir(self) -> None:
        mon_dir = os.path.join(APP_DIR, "logs", "monitor")
        os.makedirs(mon_dir, exist_ok=True)
        try:
            os.startfile(mon_dir)
        except OSError:
            pass

    def _on_open_dir(self) -> None:
        try:
            os.startfile(APP_DIR)
        except OSError:
            pass

    def _clear_log(self) -> None:
        self._log_box.configure(state="normal")
        self._log_box.delete("1.0", "end")
        self._log_box.configure(state="disabled")

    def _refresh_sys_metrics(self) -> None:
        ram = get_system_free_ram_mb()
        if ram > 0:
            fg = "#34D399" if ram >= 1200 else "#FBBF24"
            self._lbl_ram.configure(text=f"可用内存：{ram} MB", fg=fg)
        self.after(5000, self._refresh_sys_metrics)

    def _update_status(self, snap: BotSnapshot) -> None:
        if snap.running and snap.paused:
            self._pill_state.configure(text="● 已暂停", bg="#2B2110", fg="#FBBF24")
        elif snap.running and snap.pause_after_game:
            self._pill_state.configure(text="● 运行中(完局暂停)", bg="#2B2110", fg="#FBBF24")
        elif snap.running:
            self._pill_state.configure(text="● 运行中", bg="#0D281E", fg="#34D399")
        else:
            self._pill_state.configure(text="● 已停止", bg=C_CARD_ALT, fg=C_MUTED)

        if snap.pause_after_game:
            self._btn_pause_after.configure(text="⏳ 已预约:完局暂停")
            self._btn_pause_after.set_colors(C_AMBER, "#F59E0B", C_BG)
        else:
            self._btn_pause_after.configure(text="⏳ 打完本局暂停")
            self._btn_pause_after.set_colors(C_BTN, C_BTN_HOVER, C_TEXT)

        self._pill_games.configure(text=f"已完成 {snap.games_done} 局")

        if snap.lcu_connected:
            self._lbl_lcu.configure(text=f"LCU：已连接（{snap.phase}）", fg="#34D399")
        else:
            self._lbl_lcu.configure(text=f"LCU：{snap.phase}", fg=C_MUTED)

        if snap.in_game_info and snap.in_game_info != "-":
            self._lbl_ingame.configure(text=f"局内：{snap.in_game_info}", fg=C_TEXT)
        else:
            self._lbl_ingame.configure(text="局内：等待对局（1280×720 无边框 + 100% 缩放）", fg=C_MUTED)

        if snap.running:
            self._btn_toggle.configure(text="■  停止挂机")
            self._btn_toggle.set_colors(C_RED, C_RED_HOVER, "#FFFFFF")
        else:
            self._btn_toggle.configure(text="▶  开始人机挂机")
            self._btn_toggle.set_colors(C_GOLD, C_GOLD_HOVER, C_BG)

    def _post_log(self, msg: str) -> None:
        """Thread-safe non-blocking UI log dispatch (avoids cross-thread Tk after() deadlock)."""
        self._ui_queue.put(("log", msg))

    def _post_status(self, snap: BotSnapshot) -> None:
        """Thread-safe non-blocking UI status dispatch."""
        self._ui_queue.put(("status", snap))

    def _post_ui(self, fn: object) -> None:
        """Thread-safe non-blocking UI callback dispatch."""
        self._ui_queue.put(("fn", fn))

    def _drain_ui_queue(self) -> None:
        """Main-thread Tk timer that drains queued events from worker threads."""
        latest_snap: BotSnapshot | None = None
        processed = 0
        try:
            while processed < 120:
                try:
                    kind, payload = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                processed += 1
                if kind == "log":
                    self._append_log(str(payload))
                elif kind == "status":
                    latest_snap = payload  # type: ignore[assignment]
                elif kind == "fn" and callable(payload):
                    try:
                        payload()
                    except Exception:
                        pass
            if latest_snap is not None:
                self._update_status(latest_snap)
        except tk.TclError:
            return
        self.after(60, self._drain_ui_queue)

    def _append_log(self, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        tag = None
        if any(k in msg for k in ("[通过]", "成功", "已启动")):
            tag = "ok"
        elif any(k in msg for k in ("[失败]", "错误", "急停", "紧急停止", "强杀")):
            tag = "err"
        elif any(k in msg for k in ("[警告]", "[防OOM", "超时", "卡死")):
            tag = "warn"
        elif any(k in msg for k in ("[画质优化]", "[推送]", "[拟真作息]", "[自动省电]")):
            tag = "info"

        self._log_box.configure(state="normal")
        self._log_box.insert("end", f"[{ts}] ", "ts")
        if tag:
            self._log_box.insert("end", msg + "\n", tag)
        else:
            self._log_box.insert("end", msg + "\n")
        try:
            lines = int(self._log_box.index("end-1c").split(".")[0])
            if lines > 1200:
                self._log_box.delete("1.0", "401.0")
        except Exception:
            pass
        self._log_box.see("end")
        self._log_box.configure(state="disabled")

    def _on_close(self) -> None:
        if self._engine.is_running():
            self._engine.stop()
        self.destroy()


_INSTANCE_MUTEX_HANDLE = None


def _acquire_single_instance_mutex(name: str = "Global\\RiftAssist_SingleInstance_Mutex") -> bool:
    """Prevent accidental duplicate GUI/bot instances fighting over keyboard & mouse."""
    global _INSTANCE_MUTEX_HANDLE
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateMutexW(None, True, name)
        if not handle:
            return True
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return False
        _INSTANCE_MUTEX_HANDLE = handle
    except Exception:
        return True
    return True


def main() -> None:
    if not _acquire_single_instance_mutex():
        return
    _enable_dpi_awareness()
    try:
        app = App()
    except (ValueError, OSError) as exc:
        messagebox.showerror("RiftAssist 启动失败", f"请检查 config.json 及其访问权限。\n{exc}")
        return
    app.mainloop()


if __name__ == "__main__":
    main()
