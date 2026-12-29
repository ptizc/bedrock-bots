# -*- coding: utf-8 -*-
"""
gui.py — удобное тёмное Windows-окно для управления Bedrock-ботами.
Плавное обновление таблицы без мерцания, равное распределение по портам,
управление чатом/командами/follow/авто-циклами и синхронизация /stats.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import os
import queue
import random
import re
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import main as bot_main
from bot import BedrockBot, BotStats, LeaderTracker, STATE_DONE, STATE_ERROR, STATE_OFFLINE
from bot_repl import BotMenu, DEFAULT_SMART_DELAY, MIN_LOOP_DELAY
import happ_proxy
import skins_fetcher

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)

# Цветовая палитра (тёмная тема)
BG = "#11151d"
PANEL = "#181e2a"
CARD = "#202838"
INPUT_BG = "#252e40"
BORDER = "#2d374c"
FG = "#e6edf3"
FG_DIM = "#8b949e"
ACCENT = "#4f8cff"
ACCENT_HOVER = "#6aa0ff"
GREEN = "#2ea043"
RED = "#da3633"
YELLOW = "#d29922"


def _fmt_time(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


class BotApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Bedrock Bots — Панель управления")
        self.geometry("1160x720")
        self.minsize(960, 620)
        self.configure(bg=BG)

        self.cfg = bot_main.load_config()
        self.event_q: queue.Queue[str] = queue.Queue()

        # Состояние запущенной сессии
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._bots: list[BedrockBot] = []
        self._stats: list[BotStats] = []
        self._ports: list[int] = []
        self._controller: BotMenu | None = None
        self._singbox: happ_proxy.SingBoxManager | None = None
        self._log_path: str | None = None
        self._running = False
        self._start_ts = 0.0
        self._row_ids: dict[int, str] = {}

        self._setup_style()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(250, self._tick_ui)

    # ------------------------------------------------------------ стили
    def _setup_style(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure(
            "Dark.Treeview",
            background=PANEL,
            foreground=FG,
            fieldbackground=PANEL,
            bordercolor=BORDER,
            borderwidth=0,
            rowheight=26,
            font=("Segoe UI", 10),
        )
        style.configure(
            "Dark.Treeview.Heading",
            background=CARD,
            foreground=FG,
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padding=(6, 6),
        )
        style.map(
            "Dark.Treeview",
            background=[("selected", "#29416d")],
            foreground=[("selected", "#ffffff")],
        )
        style.map(
            "Dark.Treeview.Heading",
            background=[("active", "#2a354a")],
        )
        style.configure(
            "Dark.TCombobox",
            fieldbackground=INPUT_BG,
            background=CARD,
            foreground=FG,
            arrowcolor=FG,
            bordercolor=BORDER,
        )
        style.configure(
            "Vertical.TScrollbar",
            background=CARD,
            troughcolor=PANEL,
            bordercolor=PANEL,
            arrowcolor=FG_DIM,
        )

    def _entry(self, parent, var: tk.StringVar, width: int = 16) -> tk.Entry:
        return tk.Entry(
            parent, textvariable=var, width=width,
            bg=INPUT_BG, fg=FG, insertbackground=FG,
            relief="flat", highlightthickness=1,
            highlightbackground=BORDER, highlightcolor=ACCENT,
            font=("Segoe UI", 10),
        )

    def _btn(self, parent, text: str, cmd, bg=CARD, fg=FG, padx=12, pady=5) -> tk.Button:
        return tk.Button(
            parent, text=text, command=cmd,
            bg=bg, fg=fg, activebackground=ACCENT, activeforeground="#ffffff",
            relief="flat", bd=0, padx=padx, pady=pady, cursor="hand2",
            font=("Segoe UI", 9, "bold"),
        )

    # ------------------------------------------------------------ разметка
    def _build_ui(self):
        # Верхняя панель запуска
        top = tk.Frame(self, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        top.pack(fill="x", padx=10, pady=(10, 6))

        row1 = tk.Frame(top, bg=PANEL)
        row1.pack(fill="x", padx=10, pady=(8, 6))

        self.var_host = tk.StringVar(value="")
        self.var_ports = tk.StringVar(value="19129, 19131")
        self.var_count = tk.StringVar(value="10")
        self.var_follow = tk.StringVar(value=str(self.cfg.get("FOLLOW_TARGET", "") or ""))
        self.var_hours = tk.StringVar(value=str(self.cfg.get("RUN_HOURS", 3.0)))

        for label, var, w in (
            ("IP сервера:", self.var_host, 20),
            ("Порты:", self.var_ports, 18),
            ("Ботов:", self.var_count, 5),
            ("Follow:", self.var_follow, 14),
            ("Часов:", self.var_hours, 5),
        ):
            tk.Label(row1, text=label, bg=PANEL, fg=FG_DIM, font=("Segoe UI", 9)).pack(side="left", padx=(0, 4))
            self._entry(row1, var, width=w).pack(side="left", padx=(0, 12), ipady=3)

        self.btn_start = self._btn(row1, "▶ Запустить", self._on_start, bg=GREEN, fg="#ffffff", padx=14, pady=5)
        self.btn_start.pack(side="right", padx=(6, 0))
        self.btn_stop = self._btn(row1, "■ Стоп", self._on_stop, bg=RED, fg="#ffffff", padx=14, pady=5)
        self.btn_stop.pack(side="right")
        self.btn_stop.configure(state="disabled")

        # Строка узлов (нейтральные подписи, источник скрыт по умолчанию)
        row_sub = tk.Frame(top, bg=PANEL)
        row_sub.pack(fill="x", padx=10, pady=(0, 6))
        self.var_use_happ = tk.BooleanVar(value=bool(self.cfg.get("HAPP_USE_PROXY", False)))
        self.var_happ_url = tk.StringVar(value=str(self.cfg.get("HAPP_SUB_URL", "") or ""))
        tk.Checkbutton(
            row_sub, text="Изоляция узлов (1:1)", variable=self.var_use_happ,
            bg=PANEL, fg=FG, selectcolor=INPUT_BG, activebackground=PANEL, activeforeground=FG,
            font=("Segoe UI", 9, "bold"),
        ).pack(side="left", padx=(0, 8))
        tk.Label(row_sub, text="Источник:", bg=PANEL, fg=FG_DIM, font=("Segoe UI", 9)).pack(side="left", padx=(0, 4))
        self._happ_hidden = True
        self.ent_happ_url = self._entry(row_sub, self.var_happ_url, width=38)
        self.ent_happ_url.configure(show="•")
        self.ent_happ_url.pack(side="left", fill="x", expand=True, padx=(0, 4), ipady=2)
        self.btn_toggle_happ = self._btn(row_sub, "👁", self._on_toggle_happ_visibility, bg=CARD, padx=8, pady=3)
        self.btn_toggle_happ.pack(side="left", padx=(0, 8))
        self._btn(row_sub, "⬇ Скачать скины", self._on_download_skins, bg="#2c3e66", padx=10, pady=3).pack(side="right", padx=(6, 0))
        self._btn(row_sub, "📁 Скины", self._on_open_skins, bg=CARD, padx=10, pady=3).pack(side="right", padx=(6, 0))
        self._btn(row_sub, "↻ Обновить узлы", self._on_refresh_happ, bg=CARD, padx=10, pady=3).pack(side="right")

        # Строка сводки
        row2 = tk.Frame(top, bg=CARD)
        row2.pack(fill="x")
        self.lbl_summary = tk.Label(
            row2, text=f"Готов к запуску · протокол {self.cfg['PROTOCOL']} ({self.cfg['GAME_VERSION']})",
            bg=CARD, fg=FG, anchor="w", font=("Segoe UI", 9), padx=10, pady=5,
        )
        self.lbl_summary.pack(fill="x")

        # Основной сплит: слева таблица, справа управление
        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True, padx=10, pady=4)

        left = tk.Frame(body, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        left.pack(side="left", fill="both", expand=True, padx=(0, 8))

        cols = ("id", "nick", "port", "proxy", "time", "ping", "pw", "status")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", style="Dark.Treeview", selectmode="extended")
        headings = [
            ("id", "ID", 42, "center"),
            ("nick", "Ник", 142, "w"),
            ("port", "Порт", 64, "e"),
            ("proxy", "Узел", 88, "center"),
            ("time", "Время (вайп)", 92, "e"),
            ("ping", "Пинг", 62, "e"),
            ("pw", "Пароль", 58, "center"),
            ("status", "Статус", 180, "w"),
        ]
        for cid, title, w, anc in headings:
            self.tree.heading(cid, text=title)
            self.tree.column(cid, width=w, minwidth=40, anchor=anc)

        self.tree.tag_configure("online", foreground="#56d364")
        self.tree.tag_configure("wait", foreground="#e3b341")
        self.tree.tag_configure("error", foreground="#ff7b72")

        sb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        # Правая колонка: управление + авто-циклы
        right = tk.Frame(body, bg=BG, width=360)
        right.pack(side="right", fill="y")
        right.pack_propagate(False)

        # Карточка 1: Выбор цели и Чат/Команды
        c1 = tk.Frame(right, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        c1.pack(fill="x", pady=(0, 8))
        tk.Label(c1, text="Управление ботами", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=10, pady=(8, 4))

        tr = tk.Frame(c1, bg=PANEL)
        tr.pack(fill="x", padx=10, pady=3)
        tk.Label(tr, text="Цель:", bg=PANEL, fg=FG_DIM, font=("Segoe UI", 9)).pack(side="left", padx=(0, 6))
        self.var_target = tk.StringVar(value="Все (@)")
        self.cmb_target = ttk.Combobox(
            tr, textvariable=self.var_target, state="readonly",
            values=["Все (@)", "Онлайн", "Выбранные в таблице"],
            style="Dark.TCombobox", width=24,
        )
        self.cmb_target.pack(side="left", fill="x", expand=True)

        tk.Label(c1, text="Сообщение или /команда:", bg=PANEL, fg=FG_DIM,
                 font=("Segoe UI", 9)).pack(anchor="w", padx=10, pady=(6, 2))
        self.var_chat = tk.StringVar()
        ent_chat = self._entry(c1, self.var_chat, width=30)
        ent_chat.pack(fill="x", padx=10, ipady=4)
        ent_chat.bind("<Return>", lambda _e: self._send_chat_or_cmd())

        br1 = tk.Frame(c1, bg=PANEL)
        br1.pack(fill="x", padx=10, pady=(6, 8))
        self._btn(br1, "Написать в чат", self._do_say, bg=ACCENT, fg="#ffffff").pack(side="left", fill="x", expand=True, padx=(0, 4))
        self._btn(br1, "Выполнить /cmd", self._do_cmd, bg=CARD).pack(side="left", fill="x", expand=True, padx=(4, 0))

        # Карточка 2: Follow и /stats
        c2 = tk.Frame(right, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        c2.pack(fill="x", pady=(0, 8))
        tk.Label(c2, text="Следование и синхронизация", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=10, pady=(8, 4))

        fr = tk.Frame(c2, bg=PANEL)
        fr.pack(fill="x", padx=10, pady=3)
        self.var_new_follow = tk.StringVar(value=str(self.cfg.get("FOLLOW_TARGET", "") or ""))
        self._entry(fr, self.var_new_follow, width=18).pack(side="left", fill="x", expand=True, ipady=3, padx=(0, 6))
        self._btn(fr, "Задать", self._do_follow, bg=ACCENT, fg="#ffffff").pack(side="right")

        br2 = tk.Frame(c2, bg=PANEL)
        br2.pack(fill="x", padx=10, pady=(6, 8))
        self._btn(br2, "⏸ Стоп", self._do_pause).pack(side="left", fill="x", expand=True, padx=(0, 3))
        self._btn(br2, "▶ Идти", self._do_resume).pack(side="left", fill="x", expand=True, padx=3)
        self._btn(br2, "↻ /stats", self._do_stats_now, bg="#2c3e66").pack(side="left", fill="x", expand=True, padx=(3, 0))

        # Карточка 3: Авто-повтор (циклы)
        c3 = tk.Frame(right, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        c3.pack(fill="both", expand=True)
        tk.Label(c3, text="Авто-повтор (циклы)", bg=PANEL, fg=ACCENT,
                 font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=10, pady=(8, 4))

        self.var_loop_text = tk.StringVar()
        self._entry(c3, self.var_loop_text, width=28).pack(fill="x", padx=10, ipady=3)

        lr = tk.Frame(c3, bg=PANEL)
        lr.pack(fill="x", padx=10, pady=6)
        tk.Label(lr, text="Каждые (сек):", bg=PANEL, fg=FG_DIM, font=("Segoe UI", 9)).pack(side="left")
        self.var_loop_sec = tk.StringVar(value=str(int(DEFAULT_SMART_DELAY)))
        self._entry(lr, self.var_loop_sec, width=6).pack(side="left", padx=6, ipady=2)
        self._btn(lr, "+ Запустить", self._do_add_loop, bg=GREEN, fg="#ffffff").pack(side="left", fill="x", expand=True, padx=(0, 4))
        self._btn(lr, "Стоп все", self._do_kill_loops, bg=RED, fg="#ffffff").pack(side="right")

        self.lst_loops = tk.Listbox(
            c3, bg=INPUT_BG, fg=FG, selectbackground="#29416d",
            relief="flat", highlightthickness=1, highlightbackground=BORDER,
            font=("Consolas", 9), height=5,
        )
        self.lst_loops.pack(fill="both", expand=True, padx=10, pady=(0, 8))

        # Нижняя панель: живой лог событий
        log_frame = tk.Frame(self, bg=PANEL, highlightthickness=1, highlightbackground=BORDER)
        log_frame.pack(fill="x", padx=10, pady=(4, 10))
        log_hdr = tk.Frame(log_frame, bg=PANEL)
        log_hdr.pack(fill="x", padx=8, pady=(4, 0))
        tk.Label(log_hdr, text="События", bg=PANEL, fg=FG_DIM,
                 font=("Segoe UI", 9, "bold")).pack(side="left")
        self._btn(log_hdr, "📋 Копировать лог", self._on_copy_log, bg=CARD, padx=10, pady=2).pack(side="right")
        self.txt_log = tk.Text(
            log_frame, height=7, bg=PANEL, fg=FG, relief="flat",
            font=("Consolas", 9), state="disabled", wrap="none",
        )
        self.txt_log.pack(fill="x", padx=8, pady=(2, 6))

    # ------------------------------------------------------------ лог
    def _on_copy_log(self):
        text = ""
        if self._log_path and os.path.isfile(self._log_path):
            try:
                with open(self._log_path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception:
                text = ""
        if not text:
            text = self.txt_log.get("1.0", "end-1c")
        if not text.strip():
            self._push_log("Лог пока пуст")
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self.update()
        lines = text.count("\n") + 1
        self._push_log(f"Полный лог скопирован в буфер обмена ({lines} строк)")
    def _push_log(self, text: str):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self.event_q.put(f"[{ts}] {text}")

    def _append_log_ui(self, line: str):
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", line + "\n")
        # Держим не более 300 строк
        lines = int(self.txt_log.index("end-1c").split(".")[0])
        if lines > 300:
            self.txt_log.delete("1.0", f"{lines - 300}.0")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    # ------------------------------------------------------------ цели
    def _selected_bots(self) -> list[BedrockBot]:
        mode = self.var_target.get()
        if mode == "Онлайн":
            return [b for b in self._bots if b.stats.joined]
        if mode == "Выбранные в таблице":
            sel = set(self.tree.selection())
            return [b for i, b in enumerate(self._bots) if self._row_ids.get(i) in sel]
        if mode.startswith("Порт "):
            p = int(mode.split()[1])
            return [b for b in self._bots if b.port == p]
        return list(self._bots)

    def _run_in_loop(self, fn):
        if self._loop and self._running:
            self._loop.call_soon_threadsafe(fn)
        else:
            self._push_log("Сначала запусти ботов")

    # ------------------------------------------------------------ действия
    def _send_chat_or_cmd(self):
        txt = self.var_chat.get().strip()
        if not txt:
            return
        if txt.startswith("/"):
            self._do_cmd()
        else:
            self._do_say()

    def _do_say(self):
        msg = self.var_chat.get().strip()
        if not msg:
            return
        targets = self._selected_bots()
        self.var_chat.set("")
        def work():
            sent = sum(1 for b in targets if b.say(msg))
            self._push_log(f"Чат '{msg[:40]}' -> {sent}/{len(targets)} ботов")
        self._run_in_loop(work)

    def _do_cmd(self):
        cmd = self.var_chat.get().strip()
        if not cmd:
            return
        targets = self._selected_bots()
        self.var_chat.set("")
        def work():
            sent = sum(1 for b in targets if b.cmd(cmd))
            self._push_log(f"Команда '{cmd[:40]}' -> {sent}/{len(targets)} ботов")
        self._run_in_loop(work)

    def _do_follow(self):
        nick = self.var_new_follow.get().strip()
        targets = self._selected_bots()
        def work():
            for b in targets:
                b.set_follow_target(nick)
            self._push_log(f"Follow '{nick or 'выкл'}' задан для {len(targets)} ботов")
        self._run_in_loop(work)

    def _do_pause(self):
        targets = self._selected_bots()
        def work():
            for b in targets:
                b.pause_follow()
            self._push_log(f"Пауза следования: {len(targets)} ботов")
        self._run_in_loop(work)

    def _do_resume(self):
        targets = self._selected_bots()
        def work():
            for b in targets:
                b.resume_follow()
            self._push_log(f"Следование возобновлено: {len(targets)} ботов")
        self._run_in_loop(work)

    def _do_stats_now(self):
        targets = self._selected_bots()
        def work():
            async def staggered():
                for b in targets:
                    if self._stop_event and self._stop_event.is_set():
                        break
                    if b.stats.joined:
                        b.cmd("/stats")
                    await asyncio.sleep(random.uniform(1.2, 2.8))
            asyncio.create_task(staggered())
            self._push_log(f"Запущена сверка /stats для {len(targets)} ботов (по очереди)")
        self._run_in_loop(work)

    def _do_add_loop(self):
        text = self.var_loop_text.get().strip()
        if not text:
            return
        try:
            sec = max(MIN_LOOP_DELAY, float(self.var_loop_sec.get().replace(",", ".")))
        except ValueError:
            sec = DEFAULT_SMART_DELAY
        targets = self._selected_bots()
        is_cmd = text.startswith("/")
        self.var_loop_text.set("")

        def work():
            if not self._controller:
                return
            def body():
                for b in targets:
                    if is_cmd:
                        b.cmd(text)
                    else:
                        b.say(text)
            self._controller._spawn_loop(f"{text} ({len(targets)} шт)", body, sec)
            self._push_log(f"Авто-цикл каждые {sec:g}с: {text}")
        self._run_in_loop(work)

    def _do_kill_loops(self):
        def work():
            if self._controller:
                n = self._controller.kill_all()
                self._push_log(f"Остановлено авто-циклов: {n}")
        self._run_in_loop(work)

    # ------------------------------------------------------------ старт/стоп
    def _on_toggle_happ_visibility(self):
        self._happ_hidden = not self._happ_hidden
        self.ent_happ_url.configure(show="•" if self._happ_hidden else "")

    def _on_download_skins(self):
        self._push_log("Скачиваю случайные скины (NameMC / зеркала) в папку skins/...")
        def work():
            try:
                n = skins_fetcher.download_random_skins(count=25, on_log=self._push_log)
                self._push_log(f"Готово! В папке skins/ доступно {n} скинов.")
            except Exception as e:
                self._push_log(f"Ошибка загрузки скинов: {e}")
        threading.Thread(target=work, daemon=True).start()

    def _on_open_skins(self):
        skins_dir = os.path.join(HERE, "skins")
        os.makedirs(skins_dir, exist_ok=True)
        try:
            os.startfile(skins_dir)
        except Exception as e:
            self._push_log(f"Папка скинов: {skins_dir} ({e})")

    def _format_node_label(self, raw_name: str, idx: int) -> str:
        if not raw_name or raw_name == "прямое":
            return "Direct"
        if self._happ_hidden:
            # Нейтральный номер узла без имён провайдеров
            h = abs(hash(raw_name)) % 99 + 1
            return f"Node #{h:02d}"
        return raw_name[:18]

    def _on_refresh_happ(self):
        url = self.var_happ_url.get().strip()
        if not url:
            messagebox.showwarning("Узлы", "Укажи источник узлов")
            return
        try:
            nodes = happ_proxy.fetch_subscription(url, self.cfg, force=True)
            self._push_log(f"Узлы обновлены: доступно {len(nodes)} шт.")
        except Exception as e:
            messagebox.showerror("Ошибка узлов", str(e))

    def _on_start(self):
        if self._running:
            return
        host = self.var_host.get().strip()
        if not host:
            messagebox.showwarning("Нет IP", "Введи IP сервера")
            return
        try:
            ports = bot_main.parse_ports(self.var_ports.get())
        except ValueError as e:
            messagebox.showerror("Ошибка портов", str(e))
            return
        try:
            count = int(self.var_count.get())
            if not (1 <= count <= 500):
                raise ValueError
        except ValueError:
            messagebox.showerror("Ошибка", "Количество ботов должно быть от 1 до 500")
            return
        try:
            hours = float(self.var_hours.get().replace(",", "."))
        except ValueError:
            hours = float(self.cfg.get("RUN_HOURS", 3.0))

        self.cfg["FOLLOW_TARGET"] = self.var_follow.get().strip()
        self.cfg["RUN_HOURS"] = hours
        self.var_new_follow.set(self.cfg["FOLLOW_TARGET"])

        # Изоляция узлов (1 узел = 1 аккаунт)
        proxy_assignments: list[tuple[tuple[str, int] | None, str]] = [(None, "прямое")] * count
        if self.var_use_happ.get():
            sub_url = self.var_happ_url.get().strip()
            try:
                nodes = happ_proxy.fetch_subscription(sub_url, self.cfg, force=False)
                if len(nodes) < count:
                    self._push_log(
                        f"[!] Доступно {len(nodes)} узлов на {count} ботов — часть будет по кругу."
                    )
                sb = happ_proxy.SingBoxManager(nodes)
                assigned = sb.start(count)
                self._singbox = sb
                proxy_assignments = [(addr, name) for addr, name in assigned]
                self._push_log(f"Маршрутизация готова: {min(len(nodes), count)} уникальных узлов")
            except Exception as e:
                messagebox.showerror("Ошибка сети", str(e))
                return

        # Обновляем выпадающий список целей (добавляем порты)
        self.cmb_target["values"] = ["Все (@)", "Онлайн", "Выбранные в таблице"] + [f"Порт {p}" for p in ports]
        self.var_target.set("Все (@)")

        # Подготавливаем ботов и таблицу
        bot_ports = bot_main.split_ports_evenly(count, ports)
        stats = bot_main.select_bots_for_run(count, self.cfg)
        for i, s in enumerate(stats):
            s.port = bot_ports[i]
            s.proxy = proxy_assignments[i][1]
        bot_main.save_bots(stats, quiet=True)

        self._stats = stats
        self._ports = ports
        self._row_ids.clear()
        for item in self.tree.get_children():
            self.tree.delete(item)
        for i, s in enumerate(stats):
            iid = self.tree.insert(
                "", "end",
                values=(f"b{i}", s.nick, s.port, self._format_node_label(s.proxy, i),
                        _fmt_time(s.playtime_sec), "—", "—", s.state),
                tags=("wait",),
            )
            self._row_ids[i] = iid

        self._running = True
        self._start_ts = time.monotonic()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")

        dist_str = ", ".join(f"{p}: {bot_ports.count(p)} шт" for p in ports)
        self._push_log(f"Запуск {count} ботов -> {host}:{bot_main.fmt_ports(ports)} ({dist_str})")

        socks_list = [addr for addr, _name in proxy_assignments]
        self._thread = threading.Thread(
            target=self._worker_thread,
            args=(host, ports, bot_ports, stats, dict(self.cfg), socks_list),
            daemon=True,
        )
        self._thread.start()

    def _on_stop(self):
        if not self._running:
            return
        self._push_log("Остановка ботов...")
        if self._loop and self._stop_event:
            self._loop.call_soon_threadsafe(self._stop_event.set)
        self.btn_stop.configure(state="disabled")

    def _worker_thread(self, host: str, ports: list[int], bot_ports: list[int],
                       stats: list[BotStats], cfg: dict,
                       socks_list: list[tuple[str, int] | None]):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._async_session(host, ports, bot_ports, stats, cfg, socks_list))
        except Exception as e:
            self._push_log(f"Критическая ошибка: {e}")
        finally:
            try:
                loop.close()
            except Exception:
                pass
            if self._singbox is not None:
                self._singbox.stop()
                self._singbox = None
            self._loop = None
            self._running = False
            self.after(0, self._on_worker_finished)

    async def _async_session(self, host: str, ports: list[int], bot_ports: list[int],
                             stats: list[BotStats], cfg: dict,
                             socks_list: list[tuple[str, int] | None]):
        stop_event = asyncio.Event()
        self._stop_event = stop_event

        log_path = os.path.join("logs", f"session_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
        self._log_path = os.path.abspath(log_path)
        os.makedirs("logs", exist_ok=True)
        root_log = logging.getLogger()
        for h in list(root_log.handlers):
            root_log.removeHandler(h)
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
        root_log.setLevel(logging.INFO)
        root_log.addHandler(fh)

        leaders = {p: LeaderTracker() for p in ports}
        bots: list[BedrockBot] = []

        def on_event(bot_obj, msg: str):
            logging.getLogger("bot.event").info("[%s] %s", bot_obj.nick, msg)
            self._push_log(f"{bot_obj.nick}: {msg}")

        controller = BotMenu(
            get_bots=lambda: bots,
            stop_event=stop_event,
            host=host,
            ports=ports,
            protocol=cfg["PROTOCOL"],
            hours=cfg["RUN_HOURS"],
            printer=self._push_log,
        )
        self._controller = controller

        for i, s in enumerate(stats):
            bots.append(BedrockBot(
                i, s.nick, host, bot_ports[i], cfg, s,
                on_event=on_event, leader=leaders[bot_ports[i]], repl=controller,
                socks5=socks_list[i], proxy_pool=self._singbox,
            ))
        self._bots = bots

        # Отдельная очередь задержек на каждый порт (почти одновременный старт)
        stagger = cfg.get("STAGGER_START", [0.2, 0.6])
        per_port_next: dict[int, float] = {p: idx * 0.25 for idx, p in enumerate(ports)}
        delays: list[float] = []
        for p in bot_ports:
            delays.append(per_port_next[p])
            if isinstance(stagger, (list, tuple)) and len(stagger) >= 2:
                step = random.uniform(float(stagger[0]), float(stagger[1]))
            else:
                step = float(stagger)
            per_port_next[p] += step

        async def spawn(i: int):
            if delays[i] > 0:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=delays[i])
                    return
                except asyncio.TimeoutError:
                    pass
            await bots[i].run(cfg["RUN_HOURS"], stop_event)

        async def saver():
            last_total = sum(int(s.playtime_sec) for s in stats)
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=10.0)
                    break
                except asyncio.TimeoutError:
                    pass
                cur_total = sum(int(s.playtime_sec) for s in stats)
                if cur_total != last_total:
                    bot_main.save_bots(stats, quiet=True)
                    last_total = cur_total

        saver_task = asyncio.create_task(saver())
        tasks = [asyncio.create_task(spawn(i)) for i in range(len(bots))]
        try:
            await asyncio.gather(*tasks)
        finally:
            controller.kill_all()
            saver_task.cancel()
            try:
                await saver_task
            except asyncio.CancelledError:
                pass
            bot_main.save_bots(stats, quiet=True)
            csv_path = bot_main.save_results(stats, host, ports)
            self._push_log(f"Сессия завершена. CSV: {csv_path}")

    def _on_worker_finished(self):
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")

    # ------------------------------------------------------------ плавный апдейт UI
    def _tick_ui(self):
        # 1) Очередь логов
        for _ in range(40):
            try:
                line = self.event_q.get_nowait()
            except queue.Empty:
                break
            self._append_log_ui(line)

        # 2) Плавное обновление строк таблицы на месте (без пересоздания и мигания)
        if self._stats:
            online = 0
            for i, s in enumerate(self._stats):
                iid = self._row_ids.get(i)
                if not iid:
                    continue
                if s.joined:
                    online += 1
                ping = f"{s.ping_ms}мс" if s.ping_ms is not None else "—"
                pw = {True: "Да", False: "Нет", None: "—"}[s.password_ok]
                st_text = s.state
                if s.state in (STATE_ERROR, STATE_OFFLINE) and s.last_error:
                    err = re.sub(r"§.", "", s.last_error).replace("\n", " ").strip()[:28]
                    st_text = f"{s.state}: {err}"
                tag = "online" if s.joined else ("error" if s.state in (STATE_ERROR, STATE_DONE, STATE_OFFLINE) else "wait")
                self.tree.item(
                    iid,
                    values=(f"b{i}", s.nick, s.port, self._format_node_label(s.proxy, i),
                            _fmt_time(s.playtime_sec), ping, pw, st_text),
                    tags=(tag,),
                )

            port_sum = "  |  ".join(
                f"{p}: {sum(1 for s in self._stats if s.port == p and s.joined)}/{sum(1 for s in self._stats if s.port == p)}"
                for p in self._ports
            )
            uptime = _fmt_time(time.monotonic() - self._start_ts) if self._running else "остановлен"
            self.lbl_summary.configure(
                text=f"Онлайн: {online}/{len(self._stats)}   ·   Порты: {port_sum}   ·   Аптайм: {uptime}"
            )

        # 3) Список активных авто-циклов
        if self._controller is not None:
            items = [
                f"#{info.tid} ({info.interval:g}с, x{info.iterations}) {info.label}"
                for info in sorted(self._controller._tasks.values(), key=lambda x: x.tid)
            ]
            if list(self.lst_loops.get(0, "end")) != items:
                self.lst_loops.delete(0, "end")
                for it in items:
                    self.lst_loops.insert("end", it)

        self.after(400, self._tick_ui)

    def _on_close(self):
        if self._running and self._loop and self._stop_event:
            self._loop.call_soon_threadsafe(self._stop_event.set)
        if self._singbox is not None:
            self._singbox.stop()
            self._singbox = None
        self.destroy()


if __name__ == "__main__":
    app = BotApp()
    app.mainloop()
