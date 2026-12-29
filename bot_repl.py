# -*- coding: utf-8 -*-
"""
bot_repl.py — красивое интерактивное меню управления ботами,
фоновые авто-задачи (умная задержка) и обработка команд из чата лидера.
"""
from __future__ import annotations

import asyncio
import dataclasses
import os
import platform
import re
import time
from typing import Callable

from bot import BedrockBot, STATE_DONE, STATE_ERROR

MIN_LOOP_DELAY = 0.5
DEFAULT_SMART_DELAY = 10.0

_UNIT_MULT = {
    "мс": 0.001, "ms": 0.001,
    "с": 1.0, "сек": 1.0, "секунд": 1.0, "секунду": 1.0, "секунды": 1.0, "s": 1.0, "sec": 1.0, "secs": 1.0,
    "м": 60.0, "мин": 60.0, "минут": 60.0, "минуту": 60.0, "минуты": 60.0, "m": 60.0, "min": 60.0, "mins": 60.0,
    "ч": 3600.0, "час": 3600.0, "часа": 3600.0, "часов": 3600.0, "h": 3600.0, "hr": 3600.0,
}


def _parse_duration(value_str: str, unit_str: str | None) -> float:
    val = float(value_str.replace(",", "."))
    unit = (unit_str or "с").strip().lower()
    mult = _UNIT_MULT.get(unit)
    if mult is None:
        raise ValueError(f"неизвестная единица времени: {unit}")
    return max(MIN_LOOP_DELAY, val * mult)


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _fmt_time(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


@dataclasses.dataclass
class LoopTaskInfo:
    tid: int
    label: str
    interval: float
    task: asyncio.Task
    started_at: float
    iterations: int = 0


class BotMenu:
    """Красивая консольная менюшка управления ботами + обработчик чат-команд."""

    def __init__(self, get_bots: Callable[[], list[BedrockBot]],
                 stop_event: asyncio.Event,
                 host: str,
                 ports: list[int],
                 protocol: int,
                 hours: float,
                 get_events: Callable[[], list[str]] | None = None,
                 printer: Callable[[str], None] = print):
        self._get_bots = get_bots
        self._stop_event = stop_event
        self._host = host
        self._ports = list(ports)
        self._protocol = protocol
        self._hours = hours
        self._get_events = get_events or (lambda: [])
        self._print = printer
        self._tasks: dict[int, LoopTaskInfo] = {}
        self._next_tid = 1
        self._recent_chat: dict[str, float] = {}
        self._start_ts = time.monotonic()
        self._last_msg = ""

        try:
            from rich.console import Console
            self._console = Console()
        except ImportError:
            self._console = None

    # --------------------------------------------------------- цели и задачи
    def _select_bots(self, selector: str) -> list[BedrockBot]:
        bots = self._get_bots()
        s = (selector or "@").strip().lower()
        if s in ("", "@", "all", "все", "*"):
            return bots
        if s in ("online", "онлайн"):
            return [b for b in bots if b.stats.joined]
        if s.startswith("p") and s[1:].isdigit():
            port = int(s[1:])
            return [b for b in bots if b.port == port]
        if s.isdigit() and len(s) >= 4:
            port = int(s)
            return [b for b in bots if b.port == port]
        if s.startswith("b") and s[1:].isdigit():
            idx = int(s[1:])
            if 0 <= idx < len(bots):
                return [bots[idx]]
            raise ValueError(f"бот b{idx} не найден")
        if s.isdigit():
            idx = int(s)
            if 0 <= idx < len(bots):
                return [bots[idx]]
        matches = [b for b in bots if b.nick.lower() == s]
        if matches:
            return matches
        raise ValueError(f"неизвестная цель: {selector}")

    def _spawn_loop(self, label: str, body_fn: Callable[[], None], interval: float):
        tid = self._next_tid
        self._next_tid += 1
        interval = max(MIN_LOOP_DELAY, float(interval))
        info = LoopTaskInfo(
            tid=tid, label=label, interval=interval,
            task=None, started_at=time.monotonic(),  # type: ignore[arg-type]
        )

        async def runner():
            try:
                while not self._stop_event.is_set():
                    try:
                        body_fn()
                    except Exception as e:
                        self._last_msg = f"[задача #{tid} ошибка] {e}"
                    info.iterations += 1
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                        break
                    except asyncio.TimeoutError:
                        pass
            except asyncio.CancelledError:
                pass
            finally:
                self._tasks.pop(tid, None)

        info.task = asyncio.create_task(runner())
        self._tasks[tid] = info
        self._last_msg = f"Запущена задача #{tid} (каждые {interval:g}с): {label}"

    def kill_all(self) -> int:
        n = len(self._tasks)
        for info in list(self._tasks.values()):
            info.task.cancel()
        self._tasks.clear()
        return n

    def kill_task(self, tid: int) -> bool:
        info = self._tasks.pop(tid, None)
        if info:
            info.task.cancel()
            return True
        return False

    # --------------------------------------------------------- чат-команды
    def _exec_simple_action(self, target_tok: str, action: str, arg: str) -> str:
        targets = self._select_bots(target_tok)
        act = action.lower()
        if act in ("пишет", "говорит", "чат", "say"):
            text = _unquote(arg)
            sent = sum(1 for b in targets if b.say(text))
            return f"чат '{text[:40]}' отправлен: {sent}/{len(targets)}"
        if act in ("команда", "выполняет", "cmd"):
            cmd = _unquote(arg)
            sent = sum(1 for b in targets if b.cmd(cmd))
            return f"команда '{cmd[:40]}' отправлена: {sent}/{len(targets)}"
        if act in ("следует", "идет", "идёт", "бежит", "follow"):
            nick = re.sub(r"^за\s+", "", _unquote(arg), flags=re.IGNORECASE).strip()
            for b in targets:
                b.set_follow_target(nick)
            return f"цель следования '{nick}' задана для {len(targets)} ботов"
        if act in ("стоп", "стой", "stop"):
            for b in targets:
                b.pause_follow()
            return f"пауза следования: {len(targets)} ботов"
        if act in ("иди", "продолжай", "go"):
            for b in targets:
                b.resume_follow()
            return f"следование возобновлено: {len(targets)} ботов"
        if act in ("тп", "goto", "pos"):
            parts = arg.split()
            if len(parts) != 3:
                raise ValueError("нужно 3 координаты: X Y Z")
            x, y, z = float(parts[0]), float(parts[1]), float(parts[2])
            for b in targets:
                b.goto(x, y, z)
            return f"точка {x:.1f}, {y:.1f}, {z:.1f} задана для {len(targets)} ботов"
        if act in ("машет", "удар", "swing"):
            sent = sum(1 for b in targets if b.swing())
            return f"удар выполнен: {sent}/{len(targets)}"
        raise ValueError(f"неизвестное действие: {action}")

    def _looks_like_chat_dsl(self, body: str) -> bool:
        s = body.strip()
        if not s:
            return False
        low = s.lower()
        if low.startswith(("пока правда", "пока true", "вечно ", "kill ", "стоп задачи")):
            return True
        if re.match(
            r"^(@|all|все|online|онлайн|b\d+)\s+"
            r"(пишет|говорит|чат|команда|выполняет|следует|идет|идёт|бежит|стоп|стой|иди|машет|удар|тп)\b",
            s, re.IGNORECASE,
        ):
            return True
        return False

    def handle_chat_command(self, body: str, sender: str = "") -> bool:
        """Обрабатывает команды из игрового чата лидера с дедупликацией между ботами."""
        s = body.strip()
        if not self._looks_like_chat_dsl(s):
            return False
        now = time.monotonic()
        for k in [k for k, ts in self._recent_chat.items() if now - ts > 5.0]:
            self._recent_chat.pop(k, None)
        key = s.lower()
        if key in self._recent_chat and (now - self._recent_chat[key]) < 2.0:
            return True
        self._recent_chat[key] = now

        low = s.lower()
        try:
            if low.startswith("kill ") or low == "стоп задачи":
                arg = low.split(None, 1)[1].strip() if " " in low else "all"
                if arg in ("all", "все", "@", "задачи"):
                    n = self.kill_all()
                    self._last_msg = f"[чат {sender}] остановлено задач: {n}"
                else:
                    tid = int(arg.lstrip("#"))
                    ok = self.kill_task(tid)
                    self._last_msg = f"[чат {sender}] задача #{tid} " + ("остановлена" if ok else "не найдена")
                return True

            m_loop = re.match(
                r"^(?:пока\s+правда|пока\s+true|вечно)\s+(.+?)\s+"
                r"(пишет|говорит|чат|команда|выполняет|следует|идет|идёт|бежит|стоп|стой|иди|машет|удар|тп)"
                r"(?:\s+(.*?))?"
                r"(?:\s+каждые\s+(\d+(?:[.,]\d+)?)\s*([а-яa-z]*))?$",
                s, re.IGNORECASE,
            )
            if m_loop:
                target_tok, action, arg, dur_val, dur_unit = m_loop.groups()
                interval = _parse_duration(dur_val, dur_unit) if dur_val else DEFAULT_SMART_DELAY
                arg_clean = (arg or "").strip()
                self._spawn_loop(
                    f"{target_tok} {action} {arg_clean}".strip(),
                    lambda: self._exec_simple_action(target_tok, action, arg_clean),
                    interval,
                )
                return True

            m_single = re.match(
                r"^(@|all|все|online|онлайн|b\d+|[A-Za-z0-9_]+)\s+"
                r"(пишет|говорит|чат|команда|выполняет|следует|идет|идёт|бежит|стоп|стой|иди|машет|удар|тп)"
                r"(?:\s+(.*))?$",
                s, re.IGNORECASE,
            )
            if m_single:
                target_tok, action, arg = m_single.groups()
                self._last_msg = f"[чат {sender}] " + self._exec_simple_action(
                    target_tok, action, (arg or "").strip()
                )
                return True
        except Exception as e:
            self._last_msg = f"[чат ошибка] {e}"
            return True
        return False

    # --------------------------------------------------------- отрисовка меню
    def _port_summary(self, bots: list[BedrockBot]) -> str:
        parts = []
        for p in self._ports:
            total = sum(1 for b in bots if b.port == p)
            on = sum(1 for b in bots if b.port == p and b.stats.joined)
            parts.append(f"{p}: {on}/{total}")
        return "  |  ".join(parts)

    def render_screen(self):
        bots = self._get_bots()
        online = sum(1 for b in bots if b.stats.joined)
        uptime = _fmt_time(time.monotonic() - self._start_ts)
        port_sum = self._port_summary(bots)
        follow = next((b.target_name for b in bots if getattr(b, "target_name", "")), "") or "—"

        if self._console is not None:
            from rich.panel import Panel
            from rich.table import Table
            from rich.text import Text
            from rich import box

            self._console.clear()

            header = Text()
            header.append("BEDROCK БОТЫ  ", style="bold cyan")
            header.append(f"{self._host}", style="bold white")
            header.append(f"  ·  протокол {self._protocol}", style="dim")
            header.append(f"  ·  аптайм {uptime}\n", style="dim")
            header.append("Онлайн: ", style="bold")
            header.append(f"{online}/{len(bots)}", style="bold green" if online else "bold yellow")
            header.append("   ·   Порты: ", style="bold")
            header.append(port_sum, style="magenta")
            header.append("   ·   Follow: ", style="bold")
            header.append(follow, style="cyan")
            if self._tasks:
                header.append(f"   ·   Циклы: {len(self._tasks)}", style="bold yellow")
            self._console.print(Panel(header, box=box.ROUNDED, border_style="cyan", padding=(0, 1)))

            tbl = Table(box=box.SIMPLE_HEAVY, show_header=True, header_style="bold white", expand=True)
            tbl.add_column("ID", style="dim", width=4)
            tbl.add_column("Ник", style="cyan", no_wrap=True)
            tbl.add_column("Порт", justify="right", style="magenta", width=6)
            tbl.add_column("Время", justify="right", width=9)
            tbl.add_column("Пинг", justify="right", width=7)
            tbl.add_column("Пароль", justify="center", width=7)
            tbl.add_column("Статус", no_wrap=True)
            for i, b in enumerate(bots):
                s = b.stats
                color = "green" if s.joined else ("yellow" if s.state not in (STATE_ERROR, STATE_DONE) else "red")
                pw = {True: ("Да", "green"), False: ("Нет", "red"), None: ("—", "dim")}[s.password_ok]
                ping = f"{s.ping_ms}мс" if s.ping_ms is not None else "—"
                st_text = s.state
                if s.state == STATE_ERROR and s.last_error:
                    err_short = re.sub(r"§.", "", s.last_error).replace("\n", " ").strip()[:28]
                    st_text = f"{s.state}: {err_short}"
                tbl.add_row(
                    f"b{i}", s.nick, str(b.port), _fmt_time(s.playtime_sec),
                    ping, Text(pw[0], style=pw[1]), Text(st_text, style=color),
                )
            self._console.print(Panel(tbl, title="[bold]Отряд ботов[/bold]", box=box.ROUNDED, border_style="blue"))

            if self._tasks:
                t_lines = [
                    f"[yellow]#{info.tid}[/yellow]  каждые [bold]{info.interval:g}с[/bold]  "
                    f"(итер: {info.iterations})  {info.label}"
                    for info in sorted(self._tasks.values(), key=lambda x: x.tid)
                ]
                self._console.print(Panel("\n".join(t_lines), title="[bold]Авто-задачи[/bold]",
                                          box=box.ROUNDED, border_style="yellow"))

            menu_text = (
                "[bold cyan][1][/bold cyan] Написать в чат     "
                "[bold cyan][2][/bold cyan] Выполнить /команду     "
                "[bold cyan][3][/bold cyan] Сменить Follow     "
                "[bold cyan][4][/bold cyan] Стоп / Иди\n"
                "[bold cyan][5][/bold cyan] Авто-повтор (цикл) "
                "[bold cyan][6][/bold cyan] Остановить циклы       "
                "[bold cyan][7][/bold cyan] Обновить экран     "
                "[bold red][0][/bold red] Выход"
            )
            self._console.print(Panel(menu_text, title="[bold]Меню управления[/bold]",
                                      box=box.ROUNDED, border_style="green", padding=(0, 1)))

            if self._last_msg:
                self._console.print(f"  [bold green]›[/bold green] {self._last_msg}")
            evs = self._get_events()[-5:]
            if evs:
                self._console.print("  [dim]" + "\n  ".join(evs) + "[/dim]")
        else:
            clear = "cls" if platform.system() == "Windows" else "clear"
            os.system(clear)
            self._print("═" * 68)
            self._print(f"  BEDROCK БОТЫ · {self._host} · онлайн {online}/{len(bots)} · аптайм {uptime}")
            self._print(f"  Порты: {port_sum}  |  Follow: {follow}")
            self._print("─" * 68)
            for i, b in enumerate(bots):
                s = b.stats
                ping = f"{s.ping_ms}мс" if s.ping_ms is not None else "—"
                self._print(f"  b{i:<2} {s.nick:<14} :{b.port:<6} {_fmt_time(s.playtime_sec):>8} {ping:>6}  {s.state}")
            self._print("─" * 68)
            self._print("  [1] Чат  [2] /команда  [3] Follow  [4] Стоп/Иди")
            self._print("  [5] Авто-повтор  [6] Остановить циклы  [7] Обновить  [0] Выход")
            if self._last_msg:
                self._print(f"  › {self._last_msg}")
            self._print("═" * 68)

    # --------------------------------------------------------- интерактив
    async def _ask(self, prompt: str) -> str:
        loop = asyncio.get_running_loop()
        return (await loop.run_in_executor(None, input, prompt)).strip()

    async def _ask_target(self) -> str:
        val = await self._ask("  Кому (@=все, online, b0, или порт 19132) [@]: ")
        return val or "@"

    async def _wait_menu_key(self, refresh_sec: float = 1.0) -> str | None:
        """Ждёт нажатия клавиши 0-7 до refresh_sec секунд (на Windows через msvcrt без блокировки).
        Возвращает None, если пора просто обновить экран."""
        if os.name == "nt":
            import msvcrt
            import sys
            sys.stdout.write("\nВыбор [0-7] (автообновление 1с): ")
            sys.stdout.flush()
            deadline = time.monotonic() + refresh_sec
            while not self._stop_event.is_set() and time.monotonic() < deadline:
                if msvcrt.kbhit():
                    ch = msvcrt.getwch()
                    if ch in ("\x00", "\xe0"):
                        if msvcrt.kbhit():
                            msvcrt.getwch()
                        continue
                    if ch == "\x03":  # Ctrl+C
                        return "0"
                    if ch in ("\r", "\n"):
                        return None
                    sys.stdout.write(ch + "\n")
                    sys.stdout.flush()
                    return ch.strip()
                await asyncio.sleep(0.05)
            return None
        return await self._ask("\nВыбор (0-7): ")

    async def run(self):
        while not self._stop_event.is_set():
            self.render_screen()
            try:
                choice = await self._wait_menu_key(refresh_sec=1.0)
            except (EOFError, KeyboardInterrupt):
                self._stop_event.set()
                break

            if choice is None:
                continue

            try:
                if choice in ("0", "exit", "quit", "q", "Q"):
                    self.kill_all()
                    self._stop_event.set()
                    break
                elif choice == "7" or choice == "":
                    continue
                elif choice == "1":
                    target = await self._ask_target()
                    msg = await self._ask("  Сообщение: ")
                    if msg:
                        self._last_msg = self._exec_simple_action(target, "пишет", msg)
                elif choice == "2":
                    target = await self._ask_target()
                    cmd = await self._ask("  Команда (напр. /spawn): ")
                    if cmd:
                        self._last_msg = self._exec_simple_action(target, "команда", cmd)
                elif choice == "3":
                    target = await self._ask_target()
                    nick = await self._ask("  Ник цели (пусто = отключить): ")
                    bots = self._select_bots(target)
                    for b in bots:
                        b.set_follow_target(nick)
                    self._last_msg = (f"Follow '{nick}' задан для {len(bots)} ботов"
                                      if nick else f"Follow отключён для {len(bots)} ботов")
                elif choice == "4":
                    target = await self._ask_target()
                    mode = await self._ask("  1 = пауза (стоп), 2 = идти за целью: ")
                    if mode == "1":
                        self._last_msg = self._exec_simple_action(target, "стоп", "")
                    elif mode == "2":
                        self._last_msg = self._exec_simple_action(target, "иди", "")
                elif choice == "5":
                    target = await self._ask_target()
                    kind = await self._ask("  1 = сообщение в чат, 2 = /команда: ")
                    text = await self._ask("  Текст / команда: ")
                    raw_int = await self._ask(f"  Интервал в секундах [{DEFAULT_SMART_DELAY:g}]: ")
                    interval = max(MIN_LOOP_DELAY, float(raw_int)) if raw_int else DEFAULT_SMART_DELAY
                    if text:
                        act = "команда" if kind == "2" else "пишет"
                        self._spawn_loop(
                            f"{target} {act} '{text}'",
                            lambda t=target, a=act, x=text: self._exec_simple_action(t, a, x),
                            interval,
                        )
                elif choice == "6":
                    if not self._tasks:
                        self._last_msg = "Активных авто-задач нет"
                    else:
                        raw = await self._ask("  Номер задачи или 'all' (все) [all]: ")
                        if not raw or raw.lower() in ("all", "все"):
                            n = self.kill_all()
                            self._last_msg = f"Остановлено задач: {n}"
                        else:
                            tid = int(raw.lstrip("#"))
                            ok = self.kill_task(tid)
                            self._last_msg = f"Задача #{tid} " + ("остановлена" if ok else "не найдена")
                else:
                    self._last_msg = "Введи цифру от 0 до 7"
            except Exception as e:
                self._last_msg = f"Ошибка: {e}"
        self.kill_all()
