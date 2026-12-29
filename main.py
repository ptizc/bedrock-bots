# -*- coding: utf-8 -*-
"""
main.py — запуск отряда ботов для теста прочности СВОЕГО Bedrock-сервера.

Использование:  python main.py            (интерактивный режим: спросит количество, IP, порт)
                python main.py --selftest (проверка внутренних модулей без сети)
                python main.py --count 10 --host 1.2.3.4 --port 19132   (без вопросов)

Ник-генерация:  префикс + 4 случайных буквоцифры (например PlayerK7bq)
Все ники сохраняются: nicknames/session_*.txt, nicknames/all_nicknames.txt, .json
Скриншоты окна пароля: screenshots/
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import datetime
import json
import logging
import os
import random
import string
import sys
import time

import protocol_core as pc
from bot import BedrockBot, BotStats, LeaderTracker, STATE_DONE, STATE_ERROR, STATE_IN_GAME
from bot_repl import BotMenu
from raknet_client import ping_motd, parse_motd, VersionIncompatible

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)

DEFAULT_CONFIG = {
    "PROTOCOL": 686,                # протокол сервера (1.20.80 = 686). Меняйте под ваш сервер!
    "GAME_VERSION": "1.20.80",
    "RUN_HOURS": 3.0,               # сколько ЧИСТОГО игрового времени должен отыграть каждый бот
    "PASSWORD": "ChangeMe123",
    "NICK_PREFIXES": ["Player", "Alex", "Steve", "Craft", "Miner", "Cube"],
    "NICK_SUFFIX_LEN": 4,
    "BOT_POOL_SIZE": 1000,
    "MTU": 1400,
    "CHUNK_RADIUS": 4,
    "DEVICE_OS": 1,                 # 1 = Android, 7 = Windows
    "CONNECT_TIMEOUT": 12,
    "RECONNECT_DELAY": 4,
    "STAGGER_START": 0.8,           # пауза между стартами ботов, сек
    "SCREENSHOTS_DIR": "screenshots",
    "FORM_SUBMIT_DELAY": [1.5, 3.5],
    "SPAWN_DELAY": 1.2,
}

CONFIG_PATH = "config.json"
BOTS_PATH = "bots.json"


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                user = json.load(f)
            cfg.update({k: v for k, v in user.items()})
            print(f"[i] Конфиг загружен из {CONFIG_PATH}")
        except Exception as e:
            print(f"[!] Не удалось прочитать config.json ({e}) — использую значения по умолчанию")
    else:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2, ensure_ascii=False)
        print(f"[i] Создан config.json с настройками по умолчанию (протокол {cfg['PROTOCOL']})")
    return cfg


def gen_nicknames(count: int, prefixes: list[str] | str, suffix_len: int,
                  exclude: set[str] | None = None) -> list[str]:
    if isinstance(prefixes, str):
        prefixes = [prefixes]
    prefixes = [p for p in prefixes if p] or ["Player"]
    alphabet = string.ascii_letters + string.digits
    taken = set(exclude or ())
    out: list[str] = []
    while len(out) < count:
        pref = random.choice(prefixes)
        slen = max(2, min(suffix_len, 16 - len(pref)))
        suffix = "".join(random.choice(alphabet) for _ in range(slen))
        nick = pref + suffix
        if nick not in taken:
            taken.add(nick)
            out.append(nick)
    return out


def ensure_bot_pool(cfg: dict, path: str = BOTS_PATH) -> list[dict]:
    pool_size = int(cfg.get("BOT_POOL_SIZE", 1000))
    prefixes = cfg.get("NICK_PREFIXES") or cfg.get("NICK_PREFIX", "Player")
    suffix_len = int(cfg.get("NICK_SUFFIX_LEN", 4))
    password = str(cfg.get("PASSWORD", "ChangeMe123"))
    bots = load_bots(path)
    by_ign = {}
    for entry in bots:
        if isinstance(entry, dict) and entry.get("ign"):
            rec = {
                "ign": str(entry["ign"]),
                "password": str(entry.get("password", password)),
                "playtime": int(entry.get("playtime", 0)),
            }
            if entry.get("banned"):
                rec["banned"] = True
            by_ign[entry["ign"]] = rec
    if len(by_ign) < pool_size:
        need = pool_size - len(by_ign)
        new_nicks = gen_nicknames(need, prefixes, suffix_len, exclude=set(by_ign.keys()))
        for n in new_nicks:
            by_ign[n] = {"ign": n, "password": password, "playtime": 0}
        out = list(by_ign.values())
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, ensure_ascii=False)
        print(f"[i] Пул ников пополнен в {path}: +{need} (всего {len(out)} шт)")
        return out
    return list(by_ign.values())


def _interleave_by_prefix(entries: list[dict], prefixes: list[str]) -> list[dict]:
    """Перемешивает и чередует ботов по префиксам, чтобы в отряде были разные ники."""
    buckets: dict[str, list[dict]] = {}
    for e in entries:
        ign = e["ign"]
        key = next((p for p in prefixes if ign.startswith(p)), ign[:3])
        buckets.setdefault(key, []).append(e)
    keys = list(buckets.keys())
    random.shuffle(keys)
    for k in keys:
        random.shuffle(buckets[k])
    out: list[dict] = []
    while any(buckets.values()):
        for k in keys:
            if buckets[k]:
                out.append(buckets[k].pop())
    return out


def select_bots_for_run(count: int, cfg: dict, path: str = BOTS_PATH) -> list[BotStats]:
    """Берёт ботов с наименьшим остатком до RUN_HOURS (где наиграно больше всего, но < RUN_HOURS).
    Среди ботов с одинаковым временем (например, 0) равномерно мешает разные префиксы ников.
    Аккаунты с playtime >= RUN_HOURS больше не берутся."""
    target_sec = int(float(cfg.get("RUN_HOURS", 3.0)) * 3600)
    prefixes = cfg.get("NICK_PREFIXES") or cfg.get("NICK_PREFIX", "Player")
    if isinstance(prefixes, str):
        prefixes = [prefixes]
    bots = ensure_bot_pool(cfg, path)
    eligible = [
        b for b in bots
        if int(b.get("playtime", 0)) < target_sec and not b.get("banned", False)
    ]
    # Группируем по playtime (сначала где наиграно больше всего), внутри группы чередуем префиксы
    by_pt: dict[int, list[dict]] = {}
    for b in eligible:
        by_pt.setdefault(int(b.get("playtime", 0)), []).append(b)
    ordered: list[dict] = []
    for pt in sorted(by_pt.keys(), reverse=True):
        ordered.extend(_interleave_by_prefix(by_pt[pt], prefixes))
    eligible = ordered
    if len(eligible) < count:
        suffix_len = int(cfg.get("NICK_SUFFIX_LEN", 4))
        password = str(cfg.get("PASSWORD", "ChangeMe123"))
        need = count - len(eligible)
        new_nicks = gen_nicknames(need, prefixes, suffix_len, exclude={b["ign"] for b in bots})
        for n in new_nicks:
            entry = {"ign": n, "password": password, "playtime": 0}
            bots.append(entry)
            eligible.append(entry)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(bots, f, indent=2, ensure_ascii=False)
    chosen = eligible[:count]
    stats_list: list[BotStats] = []
    for entry in chosen:
        s = BotStats(entry["ign"], entry.get("password") or str(cfg.get("PASSWORD", "ChangeMe123")))
        s.playtime_sec = float(entry.get("playtime", 0))
        stats_list.append(s)
    return stats_list


def load_bots(path: str = BOTS_PATH) -> list[dict]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_bots(stats: list[BotStats], path: str = BOTS_PATH, quiet: bool = False) -> None:
    existing = load_bots(path)
    by_ign = {}
    for entry in existing:
        if isinstance(entry, dict) and entry.get("ign"):
            rec = {
                "ign": str(entry["ign"]),
                "password": str(entry.get("password", "")),
                "playtime": int(entry.get("playtime", 0)),
            }
            if entry.get("banned"):
                rec["banned"] = True
            by_ign[entry["ign"]] = rec
    for s in stats:
        prev = by_ign.get(s.nick)
        base_pt = prev["playtime"] if prev else 0
        # Если время синхронизировано с /stats (за вайп), сохраняем точное значение с сервера
        pt = int(s.playtime_sec) if getattr(s, "playtime_synced", False) else max(base_pt, int(s.playtime_sec))
        rec = {
            "ign": s.nick,
            "password": s.password,
            "playtime": pt,
        }
        if getattr(s, "banned", False) or (prev and prev.get("banned")):
            rec["banned"] = True
        by_ign[s.nick] = rec
    out = sorted(by_ign.values(), key=lambda e: e["ign"])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
    if not quiet:
        print(f"[i] Боты сохранены: {path} (всего {len(out)} шт)")


def save_results(stats: list[BotStats], host: str, port: int | list[int]) -> str:
    os.makedirs("results", exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    path = os.path.join("results", f"session_{ts}.csv")
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ник", "порт", "зашёл", "пинг_мс", "пароль", "время_игры_сек", "сессий",
                    "реконнектов", "скриншот", "последняя_ошибка"])
        for s in stats:
            w.writerow([s.nick, s.port if s.port is not None else "",
                        "да" if s.joined else "нет",
                        s.ping_ms if s.ping_ms is not None else "",
                        {True: "да", False: "нет", None: "-"}.get(s.password_ok, "-"),
                        int(s.playtime_sec), s.sessions, s.reconnects,
                        s.screenshots[0] if s.screenshots else "",
                        s.last_error.replace("\n", " ")[:120]])
    return path


# ----------------------------------------------------------------------------
# Таблица
# ----------------------------------------------------------------------------

def fmt_time(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def fmt_pw(ok):
    return {True: "Да", False: "Нет", None: "-"}.get(ok, "-")


def build_rich_table(stats: list[BotStats], host, ports_label, protocol, uptime, events, hours):
    from rich.table import Table
    from rich.text import Text
    from rich.console import Group
    from rich.panel import Panel

    t = Table(title=f"Стресс-тест {host}:{ports_label} · протокол {protocol} · цель {hours:.1f}ч · аптайм {fmt_time(uptime)}")
    t.add_column("#", justify="right", style="dim", width=4)
    t.add_column("Nick", style="cyan", no_wrap=True)
    t.add_column("Port", justify="right", style="dim", width=6)
    t.add_column("Playtime", justify="right")
    t.add_column("Ping", justify="right")
    t.add_column("Пароль", justify="center")
    t.add_column("Статус", style="dim")
    for i, s in enumerate(stats, 1):
        color = "green" if s.joined else ("yellow" if s.state not in (STATE_ERROR, STATE_DONE) else "red")
        t.add_row(str(i), s.nick, str(s.port) if s.port is not None else "—",
                  fmt_time(s.playtime_sec),
                  str(s.ping_ms) + "мс" if s.ping_ms is not None else "—",
                  Text(fmt_pw(s.password_ok),
                       justify="center",
                       style={"Да": "green", "Нет": "red", "-": "dim"}[fmt_pw(s.password_ok)]),
                  Text(s.state, style=color))
    in_game = sum(1 for s in stats if s.joined)
    online = f"В игре: {in_game}/{len(stats)}"
    ev_text = "\n".join(events[-6:]) if events else "—"
    return Group(t, Panel(online + "\n" + ev_text, title="События"))


class ConsoleUI:
    """rich Live, при отсутствии rich — простой перерисовываемый вывод."""

    def __init__(self, stats, host, ports_label, protocol, hours):
        self.stats = stats
        self.host, self.port, self.protocol, self.hours = host, ports_label, protocol, hours
        self.events: list[str] = []
        self.start = time.monotonic()
        self.rich = None
        try:
            from rich.live import Live
            self.rich = Live(refresh_per_second=1, console=None, transient=False)
        except ImportError:
            self.rich = None
        self._task = None
        self._plain_last = ""

    def event(self, bot, msg: str):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {bot.nick}: {msg}"
        logging.getLogger("bot.event").info("[%s] %s", bot.nick, msg)
        self.events.append(line)
        if len(self.events) > 200:
            self.events = self.events[-100:]
        if self.rich is None:
            print(line)

    def _render(self):
        if self.rich:
            return build_rich_table(self.stats, self.host, self.port, self.protocol,
                                    time.monotonic() - self.start, self.events, self.hours)
        lines = []
        lines.append(f"Стресс-тест {self.host}:{self.port} · протокол {self.protocol} · "
                     f"аптайм {fmt_time(time.monotonic() - self.start)}")
        lines.append(f"{'#':>3} {'Nick':<12} {'Port':>6} {'Playtime':>9} {'Ping':>6} {'Пароль':>7} Статус")
        for i, s in enumerate(self.stats, 1):
            lines.append(f"{i:>3} {s.nick:<12} {str(s.port) if s.port is not None else '—':>6} "
                         f"{fmt_time(s.playtime_sec):>9} "
                         f"{str(s.ping_ms) if s.ping_ms is not None else '—':>6} {fmt_pw(s.password_ok):>7} {s.state}")
        in_game = sum(1 for s in self.stats if s.joined)
        lines.append(f"В игре: {in_game}/{len(self.stats)}")
        for ev in self.events[-6:]:
            lines.append(ev)
        return "\n".join(lines)

    async def run(self):
        if self.rich:
            from rich.live import Live
            with self.rich as live:
                while True:
                    live.update(build_rich_table(self.stats, self.host, self.port, self.protocol,
                                                 time.monotonic() - self.start, self.events, self.hours))
                    await asyncio.sleep(1.0)
        else:
            import platform
            clear = "cls" if platform.system() == "Windows" else "clear"
            while True:
                text = self._render()
                if text != self._plain_last:
                    os.system(clear)
                    print(text)
                    self._plain_last = text
                await asyncio.sleep(1.0)


# ----------------------------------------------------------------------------
# Детект сервера
# ----------------------------------------------------------------------------

async def detect_server(host, port):
    name = await ping_motd(host, port, timeout=4.0)
    info = parse_motd(name or "")
    if info:
        print(f"[i] Сервер отвечает: MOTD='{info['motd']}' | версия клиента на сервере: "
              f"{info['version']} | протокол {info['protocol']} | игроков {info['online']}/{info['max']}")
        return info
    print("[!] Сервер не ответил на unconnected ping (проверьте IP/порт/файрвол). Продолжаю всё равно.")
    return None


# ----------------------------------------------------------------------------
# Главная
# ----------------------------------------------------------------------------

def parse_ports(raw: str) -> list[int]:
    """Разбирает один порт или список/диапазон портов: '19132', '19132,19133', '19132 19133', '19132-19135'."""
    import re
    tokens = [t for t in re.split(r"[\s,;]+", str(raw).strip()) if t]
    if not tokens:
        raise ValueError("нужно указать хотя бы один порт")
    ports: list[int] = []
    seen: set[int] = set()
    for tok in tokens:
        if "-" in tok:
            parts = tok.split("-", 1)
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                raise ValueError(f"некорректный диапазон портов: {tok}")
            a, b = int(parts[0]), int(parts[1])
            if a > b or not (1 <= a <= 65535 and 1 <= b <= 65535):
                raise ValueError(f"некорректный диапазон портов: {tok}")
            for p in range(a, b + 1):
                if p not in seen:
                    seen.add(p)
                    ports.append(p)
        else:
            p = int(tok)
            if not (1 <= p <= 65535):
                raise ValueError(f"порт вне диапазона 1..65535: {p}")
            if p not in seen:
                seen.add(p)
                ports.append(p)
    return ports


def fmt_ports(ports: list[int]) -> str:
    if len(ports) == 1:
        return str(ports[0])
    return ",".join(str(p) for p in ports)


def split_ports_evenly(count: int, ports: list[int]) -> list[int]:
    """Распределяет count ботов строго равномерно по портам с чередованием.
    Например, 6 ботов на [19132, 19133] -> 3 и 3; 7 на 2 -> 4 и 3."""
    n = len(ports)
    if n == 0:
        raise ValueError("список портов пуст")
    base, rem = divmod(count, n)
    # Гарантируем квоты base+1 для первых rem портов и base для остальных, чередуя их
    remaining = {ports[i]: base + (1 if i < rem else 0) for i in range(n)}
    out: list[int] = []
    while len(out) < count:
        for p in ports:
            if remaining[p] > 0:
                out.append(p)
                remaining[p] -= 1
    return out


def parse_args():
    p = argparse.ArgumentParser(description="Bedrock стресс-боты (для теста своего сервера)")
    p.add_argument("--count", type=int)
    p.add_argument("--host", type=str)
    p.add_argument("--port", type=str, help="один порт или несколько: 19132,19133 или 19132-19135")
    p.add_argument("--follow", type=str, help="ник игрока, за которым следовать (пусто = ни за кем)")
    p.add_argument("--hours", type=float)
    p.add_argument("--password", type=str)
    p.add_argument("--no-ui", action="store_true", help="без таблицы (только логи)")
    p.add_argument("--table", action="store_true", help="режим живой таблицы вместо интерактивного REPL")
    p.add_argument("--selftest", action="store_true")
    return p.parse_args()


def ask(prompt: str, default=None, cast=str, validate=None):
    while True:
        suffix = f" [{default}]" if default is not None else ""
        raw = input(f"{prompt}{suffix}: ").strip()
        if not raw and default is not None:
            return cast(default) if cast is not str else default
        try:
            value = cast(raw)
            if validate and not validate(value):
                print("  Некорректное значение, попробуйте ещё раз.")
                continue
            return value
        except (ValueError, TypeError):
            print("  Некорректное значение, попробуйте ещё раз.")


async def amain():
    args = parse_args()
    cfg = load_config()
    if args.hours:
        cfg["RUN_HOURS"] = args.hours
    if args.password:
        cfg["PASSWORD"] = args.password

    print("=" * 62)
    print(f"  БОТЫ-СТРЕССЕР ДЛЯ MINECRAFT BEDROCK (протокол {cfg['PROTOCOL']} / {cfg['GAME_VERSION']})")
    print("  Использовать ТОЛЬКО для тестирования СВОЕГО сервера.")
    print("=" * 62)

    count = args.count if args.count else ask("Сколько ботов запустить", default=10, cast=int,
                                              validate=lambda v: 1 <= v <= 500)
    host = args.host if args.host else ask("IP сервера", default=None, cast=str,
                                           validate=lambda v: len(v) > 0)
    if args.port:
        try:
            ports = parse_ports(args.port)
        except ValueError as e:
            print(f"[!] Некорректный --port ({e})")
            sys.exit(2)
    else:
        ports = ask("Порт (или несколько через запятую/пробел/дефис)", default="19132",
                    cast=parse_ports, validate=lambda v: len(v) > 0)
    if args.follow is not None:
        cfg["FOLLOW_TARGET"] = args.follow.strip()
    else:
        default_follow = str(cfg.get("FOLLOW_TARGET", "") or "")
        cfg["FOLLOW_TARGET"] = input(
            f"За кем следовать (ник, '-' = отключить) [{default_follow}]: "
        ).strip() or default_follow
        if cfg["FOLLOW_TARGET"] == "-":
            cfg["FOLLOW_TARGET"] = ""
    ports_label = fmt_ports(ports)
    # Распределяем ботов строго равномерно по указанным портам
    bot_ports = split_ports_evenly(count, ports)
    dist = {p: bot_ports.count(p) for p in ports}
    dist_str = ", ".join(f"{p}: {c} шт" for p, c in dist.items())

    follow_label = cfg["FOLLOW_TARGET"] or "—"
    print(f"\n[✓] План: {count} ботов -> {host}:{ports_label} ({dist_str}), follow: {follow_label}, "
          f"пароль '{cfg['PASSWORD']}', {cfg['RUN_HOURS']} ч чистого онлайна каждому.\n")

    for p in ports:
        if len(ports) > 1:
            print(f"[i] Проверка порта {p}...")
        info = await detect_server(host, p)
        if info and info["protocol"] != cfg["PROTOCOL"]:
            print(f"\n[!!!] ВНИМАНИЕ: {host}:{p} отвечает протоколом {info['protocol']} "
                  f"({info['version']}), а config.json настроен на {cfg['PROTOCOL']}.")
            print("     Боты попытаются войти с PROTOCOL из config.json.")
            print("     Если сервер откажет — впишите в config.json PROTOCOL=", info["protocol"], "\n")

    stats = select_bots_for_run(count, cfg)
    for i, s in enumerate(stats):
        s.port = bot_ports[i]
    nicks = [s.nick for s in stats]
    save_bots(stats)
    leaders = {p: LeaderTracker() for p in ports}
    ui = ConsoleUI(stats, host, ports_label, cfg["PROTOCOL"], cfg["RUN_HOURS"])

    stop_event = asyncio.Event()

    def _sigint():
        print("\n[!] Ctrl+C — останавливаю ботов аккуратно...")
        stop_event.set()
    loop = asyncio.get_running_loop()
    import signal
    try:
        for s in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(s, _sigint)
    except (NotImplementedError, AttributeError):
        # Windows: обработаем KeyboardInterrupt через task
        pass

    log_path = os.path.join("logs", f"session_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.log")
    os.makedirs("logs", exist_ok=True)
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[fh])
    logging.getLogger().info("запуск: %s ботов -> %s:%s (%s)", count, host, ports_label, dist_str)

    use_table = bool(args.table) and not args.no_ui
    ui_task = None
    if use_table:
        ui_task = asyncio.create_task(ui.run())
    else:
        # В режиме REPL события пишутся в лог, чтобы не ломать ввод в консоли
        ui.rich = False  # type: ignore[assignment]
        orig_event = ui.event
        def _quiet_event(bot, msg: str):
            ts = datetime.datetime.now().strftime("%H:%M:%S")
            line = f"[{ts}] {bot.nick}: {msg}"
            logging.getLogger("bot.event").info("[%s] %s", bot.nick, msg)
            ui.events.append(line)
            if len(ui.events) > 200:
                ui.events = ui.events[-100:]
        ui.event = _quiet_event  # type: ignore[method-assign]

    # Отдельная очередь задержек на каждый порт, чтобы боты заходили равномерно и почти одновременно
    stagger = cfg.get("STAGGER_START", 0.4)
    per_port_next: dict[int, float] = {p: idx * 0.25 for idx, p in enumerate(ports)}
    delays: list[float] = []
    for p in bot_ports:
        delays.append(per_port_next[p])
        if isinstance(stagger, (list, tuple)) and len(stagger) >= 2:
            step = random.uniform(float(stagger[0]), float(stagger[1]))
        else:
            step = float(stagger)
        per_port_next[p] += step

    bots: list[BedrockBot] = []
    repl = BotMenu(
        get_bots=lambda: bots,
        stop_event=stop_event,
        host=host,
        ports=ports,
        protocol=cfg["PROTOCOL"],
        hours=cfg["RUN_HOURS"],
        get_events=lambda: ui.events,
        printer=print,
    )
    bots.extend(
        BedrockBot(i, nicks[i], host, bot_ports[i], cfg, stats[i],
                   on_event=ui.event, leader=leaders[bot_ports[i]], repl=repl)
        for i in range(count)
    )

    async def spawn(i):
        if delays[i] > 0:
            ui.event(stats[i], f"старт через {delays[i]:.1f}с (порт {bot_ports[i]})")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delays[i])
                return
            except asyncio.TimeoutError:
                pass
        await bots[i].run(cfg["RUN_HOURS"], stop_event)

    async def bots_saver():
        last_total = sum(int(s.playtime_sec) for s in stats)
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=10.0)
                break
            except asyncio.TimeoutError:
                pass
            cur_total = sum(int(s.playtime_sec) for s in stats)
            if cur_total != last_total:
                save_bots(stats, quiet=True)
                last_total = cur_total

    repl_task = None
    if not use_table and not args.no_ui:
        repl_task = asyncio.create_task(repl.run())

    saver_task = asyncio.create_task(bots_saver())
    tasks = [asyncio.create_task(spawn(i)) for i in range(count)]
    try:
        await asyncio.gather(*tasks)
    except KeyboardInterrupt:
        stop_event.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        if repl_task:
            repl_task.cancel()
            try:
                await asyncio.wait_for(repl_task, timeout=0.3)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        saver_task.cancel()
        try:
            await saver_task
        except asyncio.CancelledError:
            pass
        save_bots(stats, quiet=True)

    if ui_task:
        ui_task.cancel()
        try:
            await ui_task
        except asyncio.CancelledError:
            pass

    # финал
    print("\n" + "=" * 62)
    print("  ИТОГИ СЕССИИ")
    print("=" * 62)
    print(f"{'#':>3} {'Nick':<12} {'Port':>6} {'Playtime':>9} {'Ping':>6} {'Пароль':>7} Статус")
    for i, s in enumerate(stats, 1):
        print(f"{i:>3} {s.nick:<12} {str(s.port) if s.port is not None else '—':>6} "
              f"{fmt_time(s.playtime_sec):>9} "
              f"{str(s.ping_ms) + 'мс' if s.ping_ms is not None else '—':>6} {fmt_pw(s.password_ok):>7} {s.state}")
    joined = sum(1 for s in stats if s.joined)
    pw_ok = sum(1 for s in stats if s.password_ok)
    shots = sum(len(s.screenshots) for s in stats)
    print(f"\nЗашли: {joined}/{count} | Пароль принят: {pw_ok} | Скриншотов: {shots}")
    path = save_results(stats, host, ports)
    print(f"CSV: {path}")
    print(f"Лог: {log_path}")


# ----------------------------------------------------------------------------
# selftest
# ----------------------------------------------------------------------------

def selftest():
    import struct
    import zlib
    print("== SELFTEST ==")
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("  [OK] " if cond else "  [FAIL] ") + name)
        ok = ok and cond

    # varints
    for v in (0, 1, 127, 128, 300, 16383, 16384, 2**31 - 1, 2**63 - 1):
        raw = pc.write_uvarint(v)
        back, off = pc.read_uvarint(raw, 0)
        check(f"uvarint {v}", back == v and off == len(raw))
    for v in (-1, -300, 0, 5, 2**31 - 1):
        raw = pc.write_varint(v)
        back, off = pc.read_varint(raw, 0)
        check(f"varint {v}", back == v and off == len(raw))
    for v in (-1, -300, 5, 2**31):
        raw = pc.write_varlong(v)
        back, off = pc.read_varlong(raw, 0)
        check(f"varlong {v}", back == v and off == len(raw))

    # strings
    s = "TestÖдракон"
    check("string RT", pc.read_string(pc.write_string(s), 0)[0] == s)

    # batch RT
    pkts = [pc.pkt_request_network_settings(686), pc.pkt_text_chat("тест")]
    for threshold in (0, 1, 256):
        batch = pc.batch_encode(pkts, threshold)
        back = pc.batch_decode(batch, True)
        check(f"batch RT threshold={threshold}", back == pkts)
    raw_batch = pc.batch_encode_raw(pkts)
    check("batch raw RT", pc.batch_decode(raw_batch, False) == pkts)

    # frame encode/decode RT + split
    import raknet_client as rk
    f = rk.Frame(b"hello" * 40, rk.RELIABILITY_ORDERED)
    f.message_index = 12345
    f.order_index = 777
    f.order_channel = 0
    raw = rk._frame_encode(f)
    f2, off = rk._frame_decode(raw, 0)
    check("frame RT", off == len(raw) and f2.payload == f.payload
          and f2.message_index == 12345 and f2.order_index == 777)

    big = bytes(range(256)) * 20  # 5120 байт
    client = rk.RakNetClient("127.0.0.1", 19132, 1, mtu=1400)
    client._out_frames = []
    client._reliable_unacked = {}
    client._queue_frame(big, rk.RELIABILITY_ORDERED)
    raws = [raw for raw, _idx in client._out_frames]
    check("split => несколько фрагментов", len(raws) >= 4)
    # пересобираем
    full_payload = None
    parts = {}
    sid = None
    cnt = None
    for rawf in raws:
        fr, _ = rk._frame_decode(rawf, 0)
        sid = fr.split_id
        cnt = fr.split_count
        parts[fr.split_index] = fr.payload
    full_payload = b"".join(parts[i] for i in range(cnt))
    check("split reassembly RT", full_payload == big)

    # addr RT
    a, off = rk._addr_decode(rk._addr_encode("192.168.1.5", 19132), 0)
    check("addr RT", a == ("192.168.1.5", 19132) and off == 7)

    # JWT + ключ + fakeGCM
    priv = pc.make_client_key()
    jwt = pc.jwt_es384_encode({"alg": "ES384", "x5u": pc.pub_der_b64(priv)},
                              {"salt": "AAA="}, priv)
    h, p = pc.jwt_decode(jwt)
    check("jwt decode", p["salt"] == "AAA=")
    # симметричная проверка ключа: серверная сторона (PMMP-эквивалент)
    from cryptography.hazmat.primitives.asymmetric import ec
    server_priv = ec.generate_private_key(ec.SECP384R1())
    server_pub_b64 = base64.b64encode(
        server_priv.public_key().public_bytes(
            __import__("cryptography.hazmat.primitives.serialization", fromlist=["serialization"]).Encoding.DER,
            __import__("cryptography.hazmat.primitives.serialization", fromlist=["serialization"]).PublicFormat.SubjectPublicKeyInfo)
    ).decode()
    salt = os.urandom(16)
    hs_jwt = pc.jwt_es384_encode({"alg": "ES384", "x5u": server_pub_b64}, {"salt": base64.b64encode(salt).decode()}, server_priv)
    key_client = pc.derive_encryption_key(priv, hs_jwt)
    # сервер: sha256(salt + ECDH(secret=srv, pub=client))
    shared_srv = server_priv.exchange(ec.ECDH(), priv.public_key())
    key_server = hashlib.sha256(salt + shared_srv).digest()
    check("ключ шифрования сходится", key_client == key_server and len(key_client) == 32)

    gcm = pc.FakeGCM(key_client)
    ct = gcm.encrypt(b"payload-test" * 10)
    check("fakeGCM RT", gcm.decrypt(ct) == b"payload-test" * 10)
    ct2 = gcm.encrypt(b"second")
    check("fakeGCM RT #2", gcm.decrypt(ct2) == b"second")

    # client data: ровно 42 ключа
    cd = pc.build_client_data("TestBotAB12", "1.2.3.4:19132", "1.20.80")
    expected = {"AnimatedImageData", "ArmSize", "CapeData", "CapeId", "CapeImageHeight", "CapeImageWidth",
                "CapeOnClassicSkin", "ClientRandomId", "CompatibleWithClientSideChunkGen", "CurrentInputMode",
                "DefaultInputMode", "DeviceId", "DeviceModel", "DeviceOS", "GameVersion", "GuiScale",
                "IsEditorMode", "LanguageCode", "OverrideSkin", "PersonaPieces", "PersonaSkin",
                "PieceTintColors", "PlatformOfflineId", "PlatformOnlineId", "PlatformUserId", "PlayFabId",
                "PremiumSkin", "SelfSignedId", "ServerAddress", "SkinAnimationData", "SkinColor", "SkinData",
                "SkinGeometryData", "SkinGeometryDataEngineVersion", "SkinId", "SkinImageHeight",
                "SkinImageWidth", "SkinResourcePatch", "ThirdPartyName", "ThirdPartyNameOnly", "TrustedSkin",
                "UIProfile"}
    check("clientData 42 поля", set(cd.keys()) == expected)
    check("скин 16384 байт", len(base64.b64decode(cd["SkinData"])) == 64 * 64 * 4)

    # connection request структура
    priv2 = pc.make_client_key()
    cr = pc.build_login_connection_request("TestBotZZ99", "1.2.3.4:19132", "1.20.80", priv2)
    ln = struct.unpack("<i", cr[:4])[0]
    chain = json.loads(cr[4:4 + ln])
    check("chain содержит один JWT", len(chain["chain"]) == 1)
    claims = pc.jwt_decode(chain["chain"][0])[1]
    check("extraData.displayName", claims["extraData"]["displayName"] == "TestBotZZ99")
    check("identityPublicKey есть", "identityPublicKey" in claims)

    # форма
    fj = json.dumps({"type": "custom_form", "title": "Пароль",
                     "content": [{"type": "label", "text": "Введи пароль"},
                                 {"type": "input", "text": "Пароль", "placeholder": "***"}]})
    resp = pc.build_form_response_json(fj, "TestPass")
    check("форма custom_form -> [пароль]", json.loads(resp) == ["TestPass"])

    # скриншот
    try:
        import screens
        fn = screens.save_password_form_screenshot("TestBot01", fj, "TestPass", "screenshots")
        check("скриншот создан", os.path.exists(fn) and os.path.getsize(fn) > 500)
    except Exception as e:
        check(f"скриншот ({e})", False)

    print("== SELFTEST:", "ВСЁ ОК ==" if ok else "ЕСТЬ ОШИБКИ ==")
    return 0 if ok else 1


import base64  # noqa: E402
import hashlib  # noqa: E402


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        print("\n[!] Остановлено пользователем.")
