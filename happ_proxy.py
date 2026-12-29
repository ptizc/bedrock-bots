# -*- coding: utf-8 -*-
"""
happ_proxy.py — парсер подписки Happ (VLESS / VMess / Trojan / Shadowsocks),
кэширование (чтобы не тратить лимит устройств на повторные запросы) и
автозапуск sing-box с привязкой 1 локальный SOCKS5-порт = 1 сервер = 1 бот.
"""
from __future__ import annotations

import atexit
import base64
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import time
import urllib.parse
import urllib.request
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.path.join(HERE, "happ_cache.json")
PROXY_STATS_PATH = os.path.join(HERE, "happ_proxy_stats.json")
SINGBOX_CFG_PATH = os.path.join(HERE, "singbox_runtime.json")
BASE_SOCKS_PORT = 10810

_EU_MARKERS = (
    "🇩🇪", "🇳🇱", "🇵🇱", "🇫🇮", "🇨🇿", "🇦🇹", "🇨🇭", "🇬🇧", "🇸🇪", "🇫🇷",
    "🇱🇹", "🇱🇻", "🇪🇪", "🇳🇴", "🇩🇰", "🇧🇪", "🇪🇸", "🇮🇹", "🇷🇴", "🇧🇬",
    "герм", "нидерл", "гол", "польш", "финл", "чехи", "австр", "швейц",
    "швец", "велик", "лондон", "франц", "de ", "nl ", "pl ", "fi ", "cz ", "ch ", "gb ",
)


def _load_proxy_stats() -> tuple[set[str], set[str]]:
    if not os.path.exists(PROXY_STATS_PATH):
        return set(), set()
    try:
        with open(PROXY_STATS_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return set(d.get("good") or []), set(d.get("bad") or [])
    except Exception:
        return set(), set()


def _save_proxy_stats(good: set[str], bad: set[str]):
    try:
        with open(PROXY_STATS_PATH, "w", encoding="utf-8") as f:
            json.dump({"good": sorted(good), "bad": sorted(bad)}, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def _node_key(node: dict) -> str:
    ob = node.get("outbound") or {}
    return f"{ob.get('type')}:{ob.get('server')}:{ob.get('server_port')}"


def _is_eu_node(node: dict) -> bool:
    name = str(node.get("name") or "").lower()
    return any(m in name for m in _EU_MARKERS)


def _b64_decode_str(s: str) -> str:
    s = s.strip().replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s).decode("utf-8", errors="replace")


def _stable_hwid(cfg: dict) -> str:
    """Один фиксированный HWID на машину (как в Happ на Windows) — чтобы не плодить устройства."""
    hw = str(cfg.get("HAPP_HWID", "") or "").strip()
    if hw:
        return hw
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as k:
                guid, _ = winreg.QueryValueEx(k, "MachineGuid")
                if guid:
                    return str(guid).strip()
        except Exception:
            pass
    seed = f"{os.environ.get('COMPUTERNAME', 'pc')}:{os.environ.get('USERNAME', 'user')}:bedrock-bots"
    return hashlib.sha256(seed.encode()).hexdigest()[:16]


def fetch_subscription(url_or_path: str, cfg: dict, force: bool = False) -> list[dict]:
    """
    Возвращает список распарсенных серверов из подписки.
    По умолчанию берёт из локального кэша happ_cache.json (0 запросов к серверу = не жрёт устройства).
    К URL обращается только если кэша нет или force=True.
    Также поддерживает путь к локальному .txt файлу со списком ссылок.
    """
    src = (url_or_path or "").strip()
    if not src:
        raise ValueError("URL или путь к подписке пуст")

    # Локальный файл (0 обращений к сети вообще)
    if os.path.isfile(src):
        with open(src, encoding="utf-8", errors="replace") as f:
            raw = f.read()
        nodes = parse_subscription_text(raw)
        _save_cache(src, nodes)
        return nodes

    # Проверяем локальный кэш
    if not force and os.path.exists(CACHE_PATH):
        try:
            with open(CACHE_PATH, encoding="utf-8") as f:
                cached = json.load(f)
            if cached.get("source") == src and cached.get("nodes"):
                nodes = [n for n in cached["nodes"] if not _is_placeholder_node(n)]
                for n in nodes:
                    _normalize_outbound(n.get("outbound") or {})
                if nodes:
                    return nodes
        except Exception:
            pass

    # Используем User-Agent v2rayN + фиксированный x-hwid:
    # панели (Remnawave/Marzban и др.) с Happ UA часто отдают закрытый happ://crypt3/...,
    # а с v2rayN UA + x-hwid отдают стандартный открытый список vless:// / vmess:// / trojan:// / ss://
    headers = {
        "User-Agent": "v2rayN/6.45",
        "Accept": "*/*",
    }
    if cfg.get("HAPP_SEND_HWID", True):
        headers["x-hwid"] = _stable_hwid(cfg)
        headers["x-device-os"] = "Windows"
        headers["x-ver-os"] = "10"
        headers["x-device-model"] = os.environ.get("COMPUTERNAME", "PC")

    req = urllib.request.Request(src, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8", errors="replace")

    all_nodes = parse_subscription_text(raw)
    nodes = [n for n in all_nodes if not _is_placeholder_node(n)]
    if not nodes:
        if all_nodes:
            hint = all_nodes[0]["name"]
        else:
            snippet = raw.strip().replace("\r", " ").replace("\n", " ")[:120]
            hint = f"неизвестный формат: {snippet}" if snippet else "пустой ответ"
        raise ValueError(f"Подписка не вернула рабочих серверов ({hint})")
    _save_cache(src, nodes)
    return nodes


def _is_placeholder_node(node: dict) -> bool:
    ob = node.get("outbound") or {}
    srv = str(ob.get("server") or "").strip().lower()
    port = int(ob.get("server_port") or 0)
    uid = str(ob.get("uuid") or "").strip()
    if srv in ("", "0.0.0.0", "127.0.0.1", "localhost") or port <= 1:
        return True
    if uid == "00000000-0000-0000-0000-000000000000":
        return True
    return False


def _save_cache(source: str, nodes: list[dict]):
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {"source": source, "updated_at": int(time.time()), "nodes": nodes},
            f, indent=2, ensure_ascii=False,
        )


def parse_subscription_text(raw: str) -> list[dict]:
    """Разбирает plain-text, base64-подписку или sing-box JSON в список outbound-словарей."""
    text = raw.strip()
    if not text:
        return []

    # 1) Если сервер вернул готовый sing-box JSON
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict) and isinstance(obj.get("outbounds"), list):
                out_nodes = []
                for ob in obj["outbounds"]:
                    if isinstance(ob, dict) and ob.get("type") in ("vless", "vmess", "trojan", "shadowsocks", "hysteria2", "tuic"):
                        out_nodes.append({"name": str(ob.get("tag") or ob.get("server")), "outbound": ob})
                if out_nodes:
                    return out_nodes
        except Exception:
            pass

    if "://" not in text:
        try:
            text = _b64_decode_str(text)
        except Exception:
            pass

    nodes: list[dict] = []
    seen_keys: set[tuple] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parsed = None
        try:
            if line.startswith("vless://"):
                parsed = _parse_vless(line)
            elif line.startswith("vmess://"):
                parsed = _parse_vmess(line)
            elif line.startswith("trojan://"):
                parsed = _parse_trojan(line)
            elif line.startswith("ss://"):
                parsed = _parse_ss(line)
        except Exception:
            continue
        if not parsed:
            continue
        ob = parsed["outbound"]
        key = (ob.get("type"), ob.get("server"), ob.get("server_port"), parsed["name"])
        if key not in seen_keys:
            seen_keys.add(key)
            nodes.append(parsed)
    return nodes


def _build_transport(net: str, params: dict[str, str]) -> dict | None:
    net = (net or "tcp").lower()
    if net == "ws":
        t: dict[str, Any] = {"type": "ws", "path": params.get("path", "/") or "/"}
        host = params.get("host") or params.get("sni")
        if host:
            t["headers"] = {"Host": host}
        return t
    if net == "grpc":
        return {"type": "grpc", "service_name": params.get("serviceName") or params.get("path") or ""}
    if net in ("http", "h2"):
        t = {"type": "http", "path": params.get("path", "/") or "/"}
        if params.get("host"):
            t["host"] = [h.strip() for h in params["host"].split(",") if h.strip()]
        return t
    if net == "httpupgrade":
        t = {"type": "httpupgrade", "path": params.get("path", "/") or "/"}
        if params.get("host"):
            t["host"] = params["host"]
        return t
    return None


def _normalize_outbound(ob: dict):
    """Гарантирует insecure=True для self-signed TLS (без reality), как в Happ."""
    tls = ob.get("tls")
    if isinstance(tls, dict) and tls.get("enabled") and not tls.get("reality"):
        tls["insecure"] = True


def _build_tls(security: str, server: str, params: dict[str, str]) -> dict | None:
    sec = (security or "").lower()
    if sec not in ("tls", "reality"):
        return None
    tls: dict[str, Any] = {
        "enabled": True,
        "server_name": params.get("sni") or params.get("host") or server,
    }
    if sec == "tls":
        # В подписках часто используются фейковые SNI и self-signed сертификаты
        tls["insecure"] = True
    elif params.get("allowInsecure") in ("1", "true") or params.get("insecure") in ("1", "true"):
        tls["insecure"] = True
    alpn = params.get("alpn")
    if alpn:
        tls["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
    fp = params.get("fp")
    if fp:
        tls["utls"] = {"enabled": True, "fingerprint": fp}
    if sec == "reality":
        tls["reality"] = {
            "enabled": True,
            "public_key": params.get("pbk", ""),
            "short_id": params.get("sid", ""),
        }
        if "utls" not in tls:
            tls["utls"] = {"enabled": True, "fingerprint": "chrome"}
    return tls


def _parse_vless(uri: str) -> dict:
    u = urllib.parse.urlsplit(uri)
    params = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
    name = urllib.parse.unquote(u.fragment) or f"{u.hostname}:{u.port}"
    ob: dict[str, Any] = {
        "type": "vless",
        "server": u.hostname,
        "server_port": int(u.port or 443),
        "uuid": urllib.parse.unquote(u.username or ""),
        "packet_encoding": params.get("packetEncoding") or "xudp",
    }
    if params.get("flow"):
        ob["flow"] = params["flow"]
    tls = _build_tls(params.get("security", ""), u.hostname or "", params)
    if tls:
        ob["tls"] = tls
    tr = _build_transport(params.get("type", "tcp"), params)
    if tr:
        ob["transport"] = tr
    return {"name": name, "outbound": ob}


def _parse_trojan(uri: str) -> dict:
    u = urllib.parse.urlsplit(uri)
    params = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
    name = urllib.parse.unquote(u.fragment) or f"{u.hostname}:{u.port}"
    ob: dict[str, Any] = {
        "type": "trojan",
        "server": u.hostname,
        "server_port": int(u.port or 443),
        "password": urllib.parse.unquote(u.username or ""),
    }
    tls = _build_tls(params.get("security", "tls") or "tls", u.hostname or "", params)
    if tls:
        ob["tls"] = tls
    tr = _build_transport(params.get("type", "tcp"), params)
    if tr:
        ob["transport"] = tr
    return {"name": name, "outbound": ob}


def _parse_vmess(uri: str) -> dict:
    data = json.loads(_b64_decode_str(uri[len("vmess://"):]))
    name = str(data.get("ps") or f"{data.get('add')}:{data.get('port')}")
    ob: dict[str, Any] = {
        "type": "vmess",
        "server": str(data["add"]),
        "server_port": int(data["port"]),
        "uuid": str(data["id"]),
        "security": str(data.get("scy") or "auto"),
        "alter_id": int(data.get("aid") or 0),
    }
    params = {
        "sni": str(data.get("sni") or data.get("host") or ""),
        "host": str(data.get("host") or ""),
        "path": str(data.get("path") or "/"),
        "fp": str(data.get("fp") or ""),
        "alpn": str(data.get("alpn") or ""),
    }
    if str(data.get("tls", "")).lower() == "tls":
        tls = _build_tls("tls", ob["server"], params)
        if tls:
            ob["tls"] = tls
    tr = _build_transport(str(data.get("net", "tcp")), params)
    if tr:
        ob["transport"] = tr
    return {"name": name, "outbound": ob}


def _parse_ss(uri: str) -> dict:
    u = urllib.parse.urlsplit(uri)
    name = urllib.parse.unquote(u.fragment) or ""
    if u.hostname and u.port:
        userinfo = urllib.parse.unquote(u.username or "")
        if ":" not in userinfo:
            userinfo = _b64_decode_str(userinfo)
        method, password = userinfo.split(":", 1)
        server, port = u.hostname, int(u.port)
    else:
        body = uri[len("ss://"):].split("#", 1)[0]
        decoded = _b64_decode_str(body)
        creds, hostport = decoded.rsplit("@", 1)
        method, password = creds.split(":", 1)
        server, port_s = hostport.rsplit(":", 1)
        port = int(port_s)
    ob = {
        "type": "shadowsocks",
        "server": server,
        "server_port": port,
        "method": method,
        "password": password,
    }
    return {"name": name or f"{server}:{port}", "outbound": ob}


def find_singbox_binary() -> str | None:
    """Ищет sing-box.exe рядом со скриптом или в PATH."""
    for name in ("sing-box.exe", "sing-box"):
        local = os.path.join(HERE, name)
        if os.path.isfile(local):
            return local
        found = shutil.which(name)
        if found:
            return found
    return None


def _find_free_base_port(start: int, count: int) -> int:
    """Находит свободный базовый порт, чтобы не конфликтовать с уже запущенным процессом."""
    for base in range(start, 60000, 200):
        ok = True
        for p in (base, base + 1, base + min(count - 1, 5)):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind(("127.0.0.1", p))
                except OSError:
                    ok = False
                    break
        if ok:
            return base
    return start


class SingBoxManager:
    """Поднимает один процесс sing-box с пулом локальных SOCKS5-портов (1 сервер = 1 бот),
    приоритизирует проверенные рабочие и европейские серверы, запоминает good/bad."""

    def __init__(self, nodes: list[dict], base_port: int = BASE_SOCKS_PORT):
        good_keys, bad_keys = _load_proxy_stats()
        self._good_keys = good_keys
        self._bad_keys = bad_keys

        def rank(n: dict):
            k = _node_key(n)
            is_good = 0 if k in good_keys else 1
            is_bad = 1 if k in bad_keys else 0
            is_eu = 0 if _is_eu_node(n) else 1
            is_real = 0 if (n.get("outbound", {}).get("tls") or {}).get("reality") else 1
            return (is_bad, is_good, is_eu, is_real)

        self.nodes = sorted(list(nodes), key=rank)
        self.base_port = base_port
        self.proc: subprocess.Popen | None = None
        self.pool: list[tuple[tuple[str, int], str]] = []
        self._addr_to_key: dict[tuple[str, int], str] = {}
        self._in_use: set[tuple[str, int]] = set()
        self._bad: set[tuple[str, int]] = set()

    def start(self, count: int) -> list[tuple[tuple[str, int], str]]:
        binary = find_singbox_binary()
        if not binary:
            raise FileNotFoundError(
                "Не найден sing-box.exe! Скачай sing-box для Windows "
                "(https://github.com/SagerNet/sing-box/releases) и положи sing-box.exe в папку bedrock_bots."
            )
        if not self.nodes:
            raise ValueError("Список серверов из подписки пуст")

        # Поднимаем весь пул (до 160 серверов), чтобы при таймауте бот мог мгновенно сменить сервер
        pool_nodes = self.nodes[:160]
        self.base_port = _find_free_base_port(self.base_port, len(pool_nodes))
        inbounds = []
        outbounds = []
        rules = []
        self.pool = []
        self._addr_to_key.clear()
        self._in_use.clear()
        self._bad.clear()

        for i, node in enumerate(pool_nodes):
            in_tag = f"in_{i}"
            out_tag = f"out_{i}"
            lport = self.base_port + i
            inbounds.append({
                "type": "socks",
                "tag": in_tag,
                "listen": "127.0.0.1",
                "listen_port": lport,
            })
            ob = dict(node["outbound"])
            _normalize_outbound(ob)
            ob["tag"] = out_tag
            outbounds.append(ob)
            rules.append({"inbound": [in_tag], "outbound": out_tag})
            addr = ("127.0.0.1", lport)
            self.pool.append((addr, node["name"]))
            self._addr_to_key[addr] = _node_key(node)

        outbounds.append({"type": "direct", "tag": "direct"})
        cfg = {
            "log": {"level": "warn"},
            "inbounds": inbounds,
            "outbounds": outbounds,
            "route": {"rules": rules, "final": "direct"},
        }
        with open(SINGBOX_CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            [binary, "run", "-c", SINGBOX_CFG_PATH],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=creationflags,
        )
        atexit.register(self.stop)
        time.sleep(0.6)
        if self.proc.poll() is not None:
            err = ""
            if self.proc.stderr:
                raw_err = self.proc.stderr.read().decode("utf-8", errors="replace")
                err = re.sub(r"\x1b\[[0-9;]*m", "", raw_err).strip()[-240:]
            raise RuntimeError(f"Маршрутизатор не запустился: {err or 'код ' + str(self.proc.returncode)}")

        assigned: list[tuple[tuple[str, int], str]] = []
        for i in range(count):
            entry = self.pool[i % len(self.pool)]
            self._in_use.add(entry[0])
            assigned.append(entry)
        return assigned

    def mark_good(self, addr: tuple[str, int] | None):
        """Запоминает сервер как рабочий по UDP, чтобы в будущем брать его первым."""
        if addr is None:
            return
        k = self._addr_to_key.get(addr)
        if k and (k not in self._good_keys or k in self._bad_keys):
            self._good_keys.add(k)
            self._bad_keys.discard(k)
            _save_proxy_stats(self._good_keys, self._bad_keys)

    def rotate(self, old_addr: tuple[str, int] | None) -> tuple[tuple[str, int], str] | None:
        """Помечает нерабочий сервер как bad и выдаёт следующий свободный уникальный сервер."""
        if old_addr is not None:
            self._in_use.discard(old_addr)
            self._bad.add(old_addr)
            k = self._addr_to_key.get(old_addr)
            if k and k not in self._good_keys:
                self._bad_keys.add(k)
                _save_proxy_stats(self._good_keys, self._bad_keys)
        # 1) Ищем полностью свободный и не-bad сервер
        for addr, name in self.pool:
            if addr not in self._in_use and addr not in self._bad:
                self._in_use.add(addr)
                return addr, name
        # 2) Если все серверы уже перебрали — сбрасываем список bad и пробуем свободный
        if len(self._bad) >= len(self.pool):
            self._bad.clear()
            for addr, name in self.pool:
                if addr not in self._in_use:
                    self._in_use.add(addr)
                    return addr, name
        return None

    def stop(self):
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
