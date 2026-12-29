# -*- coding: utf-8 -*-
"""
capture_mc.py — снимает НАСТОЯЩИЙ скриншот окна Minecraft Bedrock Edition.

Использование:
    python capture_mc.py            # один скриншот в screenshots/
    python capture_mc.py --focus    # вывести окно Minecraft на передний план перед снимком
"""
from __future__ import annotations

import argparse
import ctypes
import datetime
import os
import sys
import time

import mss
import win32gui
import win32ui
from PIL import Image


def find_minecraft_hwnd() -> int | None:
    found = []

    def enum_cb(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = win32gui.GetWindowText(hwnd) or ""
        if title.strip().lower() == "minecraft" or "minecraft" in title.lower():
            rect = win32gui.GetWindowRect(hwnd)
            w, h = rect[2] - rect[0], rect[3] - rect[1]
            if w > 200 and h > 200:
                found.append((hwnd, title, w, h))

    win32gui.EnumWindows(enum_cb, None)
    if not found:
        return None
    # берём самое большое окно с "Minecraft" в заголовке
    found.sort(key=lambda x: x[2] * x[3], reverse=True)
    return found[0][0]


def capture_window_mss(hwnd: int) -> Image.Image:
    left, top, right, bottom = win32gui.GetClientRect(hwnd)
    pt_tl = win32gui.ClientToScreen(hwnd, (left, top))
    pt_br = win32gui.ClientToScreen(hwnd, (right, bottom))
    monitor = {
        "left": pt_tl[0],
        "top": pt_tl[1],
        "width": max(1, pt_br[0] - pt_tl[0]),
        "height": max(1, pt_br[1] - pt_tl[1]),
    }
    with mss.mss() as sct:
        raw = sct.grab(monitor)
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def capture_window_printwindow(hwnd: int) -> Image.Image | None:
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    w, h = right - left, bottom - top
    if w <= 0 or h <= 0:
        return None
    hwnd_dc = win32gui.GetWindowDC(hwnd)
    mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
    save_dc = mfc_dc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(mfc_dc, w, h)
    save_dc.SelectObject(bmp)
    # PW_RENDERFULLCONTENT = 2 (работает и для D3D/UWP окон, если драйвер позволяет)
    res = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), 2)
    img = None
    if res:
        info = bmp.GetInfo()
        bits = bmp.GetBitmapBits(True)
        img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bits, "raw", "BGRX", 0, 1)
    win32gui.DeleteObject(bmp.GetHandle())
    save_dc.DeleteDC()
    mfc_dc.DeleteDC()
    win32gui.ReleaseDC(hwnd, hwnd_dc)
    return img


def main():
    p = argparse.ArgumentParser(description="Скриншот реального окна Minecraft Bedrock")
    p.add_argument("--out", default="screenshots", help="Папка для сохранения")
    p.add_argument("--focus", action="store_true", help="Поднять окно Minecraft перед снимком")
    args = p.parse_args()

    hwnd = find_minecraft_hwnd()
    if hwnd is None:
        print("[!] Окно Minecraft не найдено. Запусти Minecraft Bedrock и попробуй снова.")
        return 1

    if args.focus:
        try:
            win32gui.ShowWindow(hwnd, 9)  # SW_RESTORE
            win32gui.SetForegroundWindow(hwnd)
            time.sleep(0.35)
        except Exception:
            pass

    os.makedirs(args.out, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(args.out, f"real_mc_{ts}.png")

    img = capture_window_printwindow(hwnd)
    method = "PrintWindow"
    if img is None or img.getextrema() == ((0, 0), (0, 0), (0, 0)):
        img = capture_window_mss(hwnd)
        method = "mss"

    img.save(path, "PNG")
    print(f"[✓] Скриншот сохранён ({method}, {img.size[0]}x{img.size[1]}): {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
