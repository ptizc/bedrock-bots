# -*- coding: utf-8 -*-
"""
screens.py — рендер «скриншотов» формы пароля в PNG.

Headless-бот не имеет игрового окна, поэтому «скриншот» — это честная отрисовка
той формы (ModalForm), которую сервер прислал в пакете ModalFormRequest:
заголовок, подпись, поле ввода с введённым паролем, кнопка отправки.
Выглядит как скрин окна Bedrock и позволяет проверить, ЧТО именно бот вводил.
"""
from __future__ import annotations

import datetime
import json
import os
import re

_MC_COLOR_RE = re.compile(r"§.")


def _strip_mc_colors(s: str) -> str:
    return _MC_COLOR_RE.sub("", s)

try:
    from PIL import Image, ImageDraw, ImageFont
    HAVE_PIL = True
except ImportError:  # pragma: no cover
    HAVE_PIL = False

BG_TOP = (18, 22, 30)
BG_BOTTOM = (34, 40, 52)
PANEL = (46, 52, 66)
PANEL_BORDER = (16, 19, 26)
FIELD = (32, 37, 47)
FIELD_BORDER = (16, 19, 26)
TEXT_MAIN = (238, 241, 245)
TEXT_DIM = (168, 175, 188)
ACCENT = (110, 160, 240)


def _font(size: int):
    if not HAVE_PIL:
        return None
    for name in ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"):
        try:
            if os.path.isabs(name) or os.sep in name:
                path = name
            elif os.name == "nt":
                path = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", name)
            else:
                path = f"/usr/share/fonts/truetype/dejavu/{name}"
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
        except Exception:
            continue
    try:
        return ImageFont.truetype("DejaVuSans.ttf", size)
    except Exception:
        return ImageFont.load_default()


def render_password_form(nick: str, form_json: str, password: str, footer_note: str = "") -> "Image.Image":
    """Отрисовываем форму из ModalFormRequest в стиле Bedrock UI (640x360)."""
    try:
        form = json.loads(form_json)
    except json.JSONDecodeError:
        form = {"type": "custom_form", "content": [], "title": "?"}

    title = _strip_mc_colors(str(form.get("title") or "Ввод пароля"))
    elements = form.get("content") if form.get("type") == "custom_form" else []

    W, H = 640, 360
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)

    # фон-градиент
    for y in range(H):
        t = y / H
        color = tuple(int(a + (b - a) * t) for a, b in zip(BG_TOP, BG_BOTTOM))
        d.line([(0, y), (W, y)], fill=color)

    # панель
    px0, py0, px1, py1 = 60, 40, W - 60, H - 40
    d.rounded_rectangle([px0, py0, px1, py1], radius=10, fill=PANEL, outline=PANEL_BORDER, width=2)

    f_title = _font(22) or _font(18)
    f_label = _font(16)
    f_input = _font(16)
    f_button = _font(16)
    f_footer = _font(12)

    y = py0 + 24
    d.text((px0 + 24, y), title, font=f_title, fill=TEXT_MAIN)
    y += 44

    label = f"Игрок: {nick}"
    d.text((px0 + 24, y), label, font=f_label, fill=TEXT_DIM)
    y += 34

    for el in elements or []:
        etype = el.get("type", "")
        if etype in ("header", "label"):
            d.text((px0 + 24, y), str(el.get("text", ""))[:70], font=f_label, fill=TEXT_MAIN)
            y += 30
        elif etype == "input":
            label_text = _strip_mc_colors(str(el.get("text") or "Введите пароль")).replace("\n", " ")
            placeholder = _strip_mc_colors(str(el.get("placeholder") or ""))
            d.text((px0 + 24, y + 2), label_text[:65], font=f_label, fill=TEXT_DIM)
            y += 30
            fh = 34
            d.rounded_rectangle([px0 + 24, y, px1 - 24, y + fh], radius=6, fill=FIELD,
                                outline=FIELD_BORDER, width=2)
            shown = "•" * max(len(password), 1)
            d.text((px0 + 36, y + (fh - 16) // 2 - 2), shown, font=f_input, fill=TEXT_MAIN)
            hint = f"[введено: {password}]" if password else placeholder
            d.text((px1 - 200, y + (fh - 16) // 2 - 2), hint, font=_font(11), fill=ACCENT)
            y += fh + 14
        elif etype == "dropdown":
            d.text((px0 + 24, y), str(el.get("text", ""))[:60], font=f_label, fill=TEXT_DIM)
            y += 26
            d.rounded_rectangle([px0 + 24, y, px1 - 24, y + 30], radius=6, fill=FIELD, outline=FIELD_BORDER)
            opts = el.get("options") or ["-"]
            d.text((px0 + 36, y + 8), f"{opts[0]}", font=f_input, fill=TEXT_MAIN)
            y += 40
        elif etype in ("slider", "step_slider", "toggle"):
            d.text((px0 + 24, y), str(el.get("text", ""))[:60], font=f_label, fill=TEXT_DIM)
            y += 26
        if y > py1 - 90:
            break

    # кнопка отправки
    bh = 38
    d.rounded_rectangle([px0 + 24, py1 - bh - 18, px1 - 24, py1 - 18], radius=8,
                        fill=(70, 110, 190), outline=(40, 64, 120), width=2)
    txt = "Подтвердить"
    tw = d.textlength(txt, font=f_button) if f_button else 100
    d.text((px0 + 24 + ((px1 - px0 - 48 - tw) / 2), py1 - bh - 18 + (bh - 16) // 2 - 2),
           txt, font=f_button, fill=(255, 255, 255))

    if footer_note and f_footer:
        d.text((px0 + 24, py1 + 6), footer_note[:100], font=f_footer, fill=TEXT_DIM)

    return img


def save_password_form_screenshot(nick: str, form_json: str, password: str, out_dir: str = "screenshots") -> str:
    os.makedirs(out_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, f"{nick}_{ts}.png")
    if HAVE_PIL:
        img = render_password_form(nick, form_json, password,
                                   footer_note=f"bedrock-bot screenshot · {ts}")
        img.save(path, "PNG")
    else:
        # фолбэк без Pillow: минимальный валидный PNG (плашка) — чтобы файл был всегда
        _write_stub_png(path, nick)
    return path


def _write_stub_png(path: str, nick: str):
    import struct, zlib
    W, H = 640, 360
    raw = bytearray()
    for y in range(H):
        raw.append(0)
        v = 18 + int(16 * y / H)
        raw.extend(bytes([v, v + 4, v + 10]) * W)
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", W, H, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(png)
