# -*- coding: utf-8 -*-
"""
skins_fetcher.py — скачивает случайные PNG-скины Minecraft в папку skins/.
Сначала пробует https://ru.namemc.com/minecraft-skins, а если NameMC отдаёт
Cloudflare/403 — автоматически докачивает реальные популярные скины через
mc-heads.net / minotar.net (чистые 64x64 PNG без Cloudflare).
"""
from __future__ import annotations

import os
import random
import re
import urllib.request
from typing import Callable

HERE = os.path.dirname(os.path.abspath(__file__))
SKINS_DIR = os.path.join(HERE, "skins")

# Популярные реальные аккаунты с красивыми скинами (фолбэк, если NameMC закрыт Cloudflare)
_POPULAR_NICKS = [
    "Dream", "Technoblade", "GeorgeNotFound", "Sapnap", "TommyInnit",
    "Tubbo", "Ranboo", "Philza", "WilburSoot", "BadBoyHalo",
    "Skeppy", "DanTDM", "CaptainSparklez", "Grian", "MumboJumbo",
    "GoodTimesWithScar", "BdoubleO100", "Etho", "Docm77", "Xisuma",
    "Keralis", "Tango", "ImpulseSV", "PearlescentMoon", "GeminiTay",
    "SmallishBeans", "LDShadowLady", "SolidarityGaming", "Smajor1995", "fWhip",
    "MythicalSausage", "Shubble", "InTheLittleWood", "HBomb94", "Fruitberries",
    "Illumina", "Punz", "Purpled", "Hannahxxrose", "Sylvee",
    "Quig", "PeteZahHutt", "Krtzyy", "TapL", "Wisp",
    "PrestonPlayz", "Unspeakable", "BajanCanadian", "JeromeASF", "SSundee",
]


def _http_get(url: str, timeout: float = 12.0) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            ),
            "Accept": "*/*",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _is_valid_png(data: bytes) -> bool:
    return len(data) > 200 and data.startswith(b"\x89PNG\r\n\x1a\n")


def _try_namemc_hashes() -> list[str]:
    """Пробует вытащить хэши скинов со страницы https://ru.namemc.com/minecraft-skins."""
    html = _http_get("https://ru.namemc.com/minecraft-skins", timeout=10.0).decode("utf-8", errors="replace")
    hashes = list(dict.fromkeys(re.findall(r"/skin/([0-9a-f]{16})", html)))
    random.shuffle(hashes)
    return hashes


def download_random_skins(
    count: int = 20,
    skins_dir: str = SKINS_DIR,
    on_log: Callable[[str], None] | None = None,
) -> int:
    """Скачивает до `count` случайных скинов в `skins_dir`. Возвращает число скачанных файлов."""
    os.makedirs(skins_dir, exist_ok=True)
    log = on_log or (lambda _m: None)
    saved = 0

    # 1) Пробуем NameMC напрямую
    try:
        hashes = _try_namemc_hashes()
        if hashes:
            log(f"NameMC: найдено {len(hashes)} скинов, скачиваю...")
        for h in hashes:
            if saved >= count:
                break
            dst = os.path.join(skins_dir, f"namemc_{h}.png")
            if os.path.exists(dst):
                saved += 1
                continue
            try:
                data = _http_get(f"https://s.namemc.com/i/{h}.png", timeout=10.0)
                if _is_valid_png(data):
                    with open(dst, "wb") as f:
                        f.write(data)
                    saved += 1
            except Exception:
                continue
    except Exception as e:
        log(f"NameMC недоступен напрямую ({type(e).__name__}) — беру скины через зеркало mc-heads/minotar")

    # 2) Докачиваем реальные скины через публичные зеркала (если NameMC закрыт Cloudflare)
    if saved < count:
        pool = list(_POPULAR_NICKS)
        random.shuffle(pool)
        for nick in pool:
            if saved >= count:
                break
            dst = os.path.join(skins_dir, f"skin_{nick.lower()}.png")
            if os.path.exists(dst):
                saved += 1
                continue
            for url in (
                f"https://mc-heads.net/skin/{nick}",
                f"https://minotar.net/skin/{nick}",
            ):
                try:
                    data = _http_get(url, timeout=10.0)
                    if _is_valid_png(data):
                        with open(dst, "wb") as f:
                            f.write(data)
                        saved += 1
                        break
                except Exception:
                    continue

    log(f"Скины готовы: {saved} шт. в папке skins/")
    return saved
