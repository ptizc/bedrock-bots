# -*- coding: utf-8 -*-
"""
bot.py — один headless Bedrock-бот: полноценная сессия RakNet + Bedrock 686,
вход по паролю через форму (ModalForm), скриншот формы, отыгрыш заданного времени.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import re
import struct
import time
import uuid

_MC_COLOR_RE = re.compile(r"§.")

import protocol_core as pc
from raknet_client import RakNetClient, RakNetError, VersionIncompatible, ping_motd, parse_motd

log = logging.getLogger("bot")

STATE_NEW = "ожидает"
STATE_CONNECTING = "подключается"
STATE_LOGIN = "логин"
STATE_ENCRYPT = "шифрование"
STATE_PACKS = "ресурсы"
STATE_SPAWNING = "спавн"
STATE_IN_GAME = "в игре"
STATE_DONE = "готово"
STATE_ERROR = "ошибка"
STATE_OFFLINE = "отключён"

SUCCESS_HINTS = ["верн", "правильн", "успешн", "авторизован", "зарегистрир",
                 "добро пожаловать", "welcome", "correct", "authorized",
                 "successfully", "registered", "logged in", "вход выполнен"]
FAIL_HINTS = ["неверн", "неправильн", "wrong", "incorrect", "повторите", "try again", "reject", "отказ"]


class SessionEnded(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class BotStats:
    def __init__(self, nick: str, password: str):
        self.nick = nick
        self.password = password
        self.port: int | None = None
        self.proxy: str = ""
        self.state = STATE_NEW
        self.joined = False                 # прошёл спавн (PlayStatus PLAYER_SPAWN)
        self.password_ok: bool | None = None  # None = ещё нет данных
        self.password_submitted = False
        self.ping_ms: int | None = None
        self.playtime_sec = 0.0
        self.playtime_synced = False
        self.banned = False
        self.sessions = 0
        self.reconnects = 0
        self.last_error = ""
        self.screenshots: list[str] = []


class LeaderTracker:
    """Общий трекер координат лидера (FOLLOW_TARGET) между всеми запущенными ботами.
    Если хотя бы один бот видит лидера (или лидер написал !pos X Y Z в чат),
    остальные боты сразу получают его локацию, даже вне дальности прорисовки."""

    def __init__(self):
        self.pos: tuple[float, float, float] | None = None
        self.rot: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self.sneaking = False
        self.sprinting = False
        self.last_move_ts = 0.0
        self.seq = 0

    def update(self, pos: tuple[float, float, float],
               rot: tuple[float, float, float] | None = None,
               sneaking: bool | None = None, sprinting: bool | None = None):
        now = time.monotonic()
        moved = self.pos is None or math.dist(self.pos, pos) >= 0.08
        self.pos = pos
        if rot is not None:
            self.rot = rot
        if sneaking is not None:
            self.sneaking = sneaking
        if sprinting is not None:
            self.sprinting = sprinting
        if moved:
            self.last_move_ts = now
        self.seq += 1


class BedrockBot:
    def __init__(self, idx: int, nick: str, host: str, port: int, cfg: dict,
                 stats: BotStats, on_event=None, leader: LeaderTracker | None = None,
                 repl=None, socks5: tuple[str, int] | None = None, proxy_pool=None):
        self.idx = idx
        self.nick = nick
        self.host = host
        self.port = port
        self.cfg = dict(cfg)
        self.stats = stats
        self.on_event = on_event
        self.leader = leader
        self.repl = repl
        self.socks5 = socks5
        self.proxy_pool = proxy_pool
        self._leader_seq_seen = 0
        self.guid = int(hashlib_sha256(nick)[:14], 16)
        self.priv = pc.make_client_key()
        self._stop = False
        self._initialized = False
        self._flying = False
        self._handled_teleport = False
        self._bot_sneaking = False
        self._bot_sprinting = False
        self._pending_swing = False
        self.target_name = str(self.cfg.get("FOLLOW_TARGET", "") or "").strip()
        self.target_rot: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self.target_sneaking = False
        self.target_sprinting = False
        self.target_last_move_ts = 0.0
        self.follow_paused = False
        spread = float(cfg.get("CROWD_SPREAD", 1.2))
        angle = (idx * 2.399963229728653)  # золотой угол — равномерная толпа
        radius = spread * (0.45 + 0.55 * (((idx % 5) + 1) / 5.0)) if spread > 0 else 0.0
        self.crowd_offset = (math.cos(angle) * radius, math.sin(angle) * radius)
        self._in_game_since: float | None = None

    # ------------------------------------------------------------------ api
    def request_stop(self):
        self._stop = True

    def say(self, message: str) -> bool:
        if not self.stats.joined or not hasattr(self, "raknet") or self._session_dead.is_set():
            return False
        self._send_game(pc.pkt_text_chat(str(message), self.nick))
        self._event(f"чат (REPL): {str(message)[:60]}")
        return True

    def cmd(self, command: str) -> bool:
        if not self.stats.joined or not hasattr(self, "raknet") or self._session_dead.is_set():
            return False
        c = str(command).strip()
        if not c.startswith("/"):
            c = "/" + c
        self._send_game(pc.pkt_command_request(c))
        self._event(f"команда (REPL): {c[:60]}")
        return True

    def set_follow_target(self, nick: str):
        nick = str(nick or "").strip()
        self.target_name = nick
        self.target_runtime_id = None
        self.target_pos = None
        if hasattr(self, "target_path"):
            self.target_path.clear()
        self.follow_paused = False
        if nick:
            self._event(f"новая цель следования: {nick}")
            if self.stats.joined and getattr(self, "_follow_task", None) is None:
                self._follow_task = asyncio.create_task(self._follow_loop())
        else:
            self._event("следование отключено")

    def pause_follow(self):
        self.follow_paused = True
        self._event("следование на паузе")

    def resume_follow(self):
        self.follow_paused = False
        self._event("следование возобновлено")

    def goto(self, x: float, y: float, z: float):
        self.follow_paused = False
        self._record_target_pos((float(x), float(y), float(z)), reset=True, from_shared=False)
        self._event(f"точка цели: {x:.1f}, {y:.1f}, {z:.1f}")

    def swing(self) -> bool:
        if not self.stats.joined or self.runtime_id is None or self._session_dead.is_set():
            return False
        self._send_game(pc.pkt_animate(pc.ANIMATE_SWING_ARM, self.runtime_id))
        return True

    async def run(self, hours: float, stop_event: asyncio.Event | None = None):
        """Держит суммарное игровое время == hours (с реконнектами).
        Если аккаунт не смог подключиться MAX_CONNECT_FAILS (5) раз подряд — отключается навсегда."""
        target = hours * 3600.0
        max_fails = int(self.cfg.get("MAX_CONNECT_FAILS", 5))
        max_proxy_rotates = int(self.cfg.get("MAX_PROXY_ROTATES", 10))
        fail_streak = 0
        proxy_rotates = 0
        while not self._stop and self.stats.playtime_sec < target:
            if stop_event is not None and stop_event.is_set():
                break
            self._joined_in_session = False
            try:
                await self._session(target)
                if self._joined_in_session:
                    fail_streak = 0
                    proxy_rotates = 0
            except SessionEnded as e:
                if self._joined_in_session:
                    fail_streak = 0
                    proxy_rotates = 0
                else:
                    fail_streak += 1
                self.stats.last_error = e.reason
                self._event(f"сессия завершена: {e.reason}")
                low_r = e.reason.lower()
                if "устарел" in low_r or "забанен" in low_r or "banned" in low_r:
                    if "забанен" in low_r or "banned" in low_r:
                        self.stats.banned = True
                        self.stats.last_error = "бан на сервере"
                    self.stats.state = STATE_OFFLINE
                    if self.proxy_pool is not None and self.socks5 is not None:
                        self.proxy_pool._in_use.discard(self.socks5)
                    return
            except Exception as e:
                msg = str(e) or type(e).__name__
                is_proxy_fail = isinstance(e, (asyncio.TimeoutError, RakNetError, OSError))
                if isinstance(e, asyncio.TimeoutError) and hasattr(self, "raknet"):
                    msg = f"таймаут подключения (этап: {self.raknet._hs_stage})"
                self.stats.last_error = msg
                self.stats.state = STATE_ERROR
                # Если не ответил конкретный сервер из подписки Happ — быстро меняем его,
                # не сжигая сразу лимит попыток аккаунта (до max_proxy_rotates смен)
                if (is_proxy_fail and self.proxy_pool is not None and self.socks5 is not None
                        and proxy_rotates < max_proxy_rotates):
                    nxt = self.proxy_pool.rotate(self.socks5)
                    if nxt is not None:
                        proxy_rotates += 1
                        self.socks5, new_name = nxt
                        self.stats.proxy = new_name
                        self._event(f"смена маршрута ({proxy_rotates}/{max_proxy_rotates})")
                        await asyncio.sleep(random.uniform(0.3, 0.9))
                        continue
                fail_streak += 1
                self._event(f"ошибка ({fail_streak}/{max_fails}): {msg}")
                if fail_streak >= max_fails:
                    self.stats.state = STATE_OFFLINE
                    self.stats.last_error = f"{max_fails} неудачных попыток"
                    self._event(f"отключён навсегда ({max_fails} неудачных попыток)")
                    if self.proxy_pool is not None and self.socks5 is not None:
                        self.proxy_pool._in_use.discard(self.socks5)
                    return
            if fail_streak >= max_fails:
                self.stats.state = STATE_OFFLINE
                self.stats.last_error = f"{max_fails} неудачных попыток"
                self._event(f"отключён навсегда ({max_fails} неудачных попыток)")
                if self.proxy_pool is not None and self.socks5 is not None:
                    self.proxy_pool._in_use.discard(self.socks5)
                return
            if self._stop or self.stats.playtime_sec >= target:
                break
            if stop_event is not None and stop_event.is_set():
                break
            rec_delay = self.cfg.get("RECONNECT_DELAY", 4)
            if isinstance(rec_delay, (list, tuple)) and len(rec_delay) >= 2:
                delay = random.uniform(float(rec_delay[0]), float(rec_delay[1]))
            else:
                delay = float(rec_delay) + random.uniform(0, 2)
            self.stats.reconnects += 1
            self._event(f"переподключение через {delay:.1f}с")
            try:
                await asyncio.wait_for(self._sleep_or_stop(delay), timeout=delay)
            except asyncio.TimeoutError:
                pass
        # аккуратный выход
        self.stats.state = STATE_DONE

    async def _sleep_or_stop(self, delay: float):
        await asyncio.sleep(delay)

    def _event(self, msg: str):
        if self.on_event:
            try:
                self.on_event(self, msg)
            except Exception:
                pass

    # ------------------------------------------------------------- сессия
    async def _session(self, target_playtime: float):
        self.stats.sessions += 1
        self.stats.state = STATE_CONNECTING
        self.stats.password_ok = None
        self.stats.password_submitted = False
        raknet = RakNetClient(self.host, self.port, self.guid, self.cfg.get("MTU", 1400),
                              socks5=self.socks5)
        raknet.on_user_frame = self._on_batch
        raknet.on_rtt = self._on_rtt
        raknet.on_disconnect = lambda reason: self._on_raknet_drop(raknet, reason)

        self.crypto: pc.FakeGCM | None = None
        self.compression_threshold = 256
        self.compression_on = False
        self.runtime_id = None
        self.pos: tuple[float, float, float] | None = None  # координаты ног
        self.yaw = 0.0
        self.pitch = 0.0
        self.head_yaw = 0.0
        self._move_tick = 0
        self._initialized = False
        self._handled_teleport = False
        self._bot_sneaking = False
        self._bot_sprinting = False
        self.target_runtime_id: int | None = None
        self.target_pos: tuple[float, float, float] | None = None  # координаты ног
        self.target_rot: tuple[float, float, float] = (0.0, 0.0, 0.0)  # pitch, yaw, head_yaw
        self.target_sneaking = False
        self.target_sprinting = False
        self.target_last_move_ts = 0.0
        self.target_path: list[dict] = []
        self._pending_swing = False
        self._flying = False
        self._follow_task = None
        self._stats_task = None
        self.form_seen_ids: set[int] = set()
        self.password_form_id: int | None = None
        self._spawn_timer_task = None
        self._session_dead = asyncio.Event()
        self._dead_reason = ""
        self._pending_password_confirm = None

        joined_in_session = False
        try:
            self.raknet = raknet
            await raknet.connect(timeout=self.cfg.get("CONNECT_TIMEOUT", 12))
            self._event("RakNet: соединение установлено")

            # 1) RequestNetworkSettings (без компрессии, без шифрования)
            raknet.send_user_payload(pc.batch_encode_raw(
                [pc.pkt_request_network_settings(self.cfg["PROTOCOL"])]))

            ping_task = asyncio.create_task(self._playtime_ticker(raknet))
            try:
                while not self._session_dead.is_set() and not self._stop:
                    if self.stats.joined:
                        joined_in_session = True
                    if self.stats.playtime_sec >= target_playtime:
                        break
                    await asyncio.sleep(0.2)
            finally:
                ping_task.cancel()
        finally:
            if self._spawn_timer_task:
                self._spawn_timer_task.cancel()
            if self._follow_task:
                self._follow_task.cancel()
            if self._stats_task:
                self._stats_task.cancel()
            if self._pending_password_confirm:
                self._pending_password_confirm.cancel()
            raknet.disconnect()
            self.stats.joined = False
            self.stats.state = STATE_CONNECTING

        if self._session_dead.is_set() and self._dead_reason:
            raise SessionEnded(self._dead_reason)
        return joined_in_session

    def _on_raknet_drop(self, raknet, reason: str):
        if not self._session_dead.is_set():
            self._dead_reason = reason or "RakNet закрыт"
            self._session_dead.set()

    def _on_rtt(self, ms: int):
        self.stats.ping_ms = ms

    async def _playtime_ticker(self, raknet):
        """Копим игровое время раз в секунду, пока бот в игре и не застрял на окне пароля."""
        while True:
            await asyncio.sleep(1.0)
            if not self.stats.joined:
                continue
            if self.password_form_id is not None and self.stats.password_ok is not True:
                continue
            self.stats.playtime_sec += 1.0

    # ---------------------------------------------------------- приём пакетов
    async def _on_batch(self, batch_data: bytes):
        try:
            packets = pc.batch_decode(batch_data, self.compression_on)
        except ValueError as e:
            raise SessionEnded(f"batch: {e}")
        for payload in packets:
            if not payload:
                continue
            await self._on_packet(payload)

    async def _on_packet(self, payload: bytes):
        hdr, off = pc.read_uvarint(payload, 0)
        pid = hdr & 0x3FF
        if log.isEnabledFor(logging.DEBUG):
            log.debug("[%s] <- packet id %d (%d bytes)", self.nick, pid, len(payload))

        if pid == pc.PKT_NETWORK_SETTINGS:  # 143
            threshold, algorithm = pc.decode_network_settings(payload)
            if algorithm == pc.COMPRESSION_ZLIB:
                self.compression_threshold = 0 if threshold == 0 else (256 if threshold == 1 else threshold)
                self.compression_on = True
                raknet_threshold = self.compression_threshold
            else:
                raise SessionEnded(f"сервер требует компрессию alg={algorithm} (поддерживается только zlib)")
            self.raknet.enable_compression(raknet_threshold)
            self.stats.state = STATE_LOGIN
            # 2) Login
            conn_req = pc.build_login_connection_request(
                self.nick, f"{self.host}:{self.port}",
                self.cfg.get("GAME_VERSION", "1.20.80"), self.priv,
                self.cfg.get("DEVICE_OS", 1))
            self.raknet.send_user_payload(pc.batch_encode([pc.pkt_login(self.cfg["PROTOCOL"], conn_req)],
                                                          raknet_threshold))
            self._event(f"Login отправлен (протокол {self.cfg['PROTOCOL']})")

        elif pid == pc.PKT_PLAY_STATUS:  # 2
            status = pc.decode_play_status(payload)
            if status == pc.PLAY_STATUS_LOGIN_SUCCESS:
                self._event("логин принят сервером")
            elif status == pc.PLAY_STATUS_PLAYER_SPAWN:
                self.stats.joined = True
                self._joined_in_session = True
                self.stats.state = STATE_IN_GAME
                if self.proxy_pool is not None and self.socks5 is not None:
                    self.proxy_pool.mark_good(self.socks5)
                if self._follow_task is None:
                    self._follow_task = asyncio.create_task(self._follow_loop())
                if self._stats_task is None:
                    self._stats_task = asyncio.create_task(self._stats_sync_loop())
                self._event("спавн выполнен — бот в игре")
            elif status == pc.PLAY_STATUS_LOGIN_FAILED_CLIENT:
                raise SessionEnded("клиент устарел (версия сервера не совпадает с PROTOCOL в config.json)")
            elif status == pc.PLAY_STATUS_LOGIN_FAILED_SERVER:
                raise SessionEnded("сервер устарел/переполнен")
            else:
                self._event(f"PlayStatus={status}")

        elif pid == pc.PKT_SERVER_TO_CLIENT_HANDSHAKE:  # 3
            jwt = pc.decode_server_to_client_handshake(payload)
            key = pc.derive_encryption_key(self.priv, jwt)
            self.crypto = pc.FakeGCM(key)
            self.raknet.set_crypto(self.crypto)
            self.stats.state = STATE_ENCRYPT
            # 3) ClientToServerHandshake (первый зашифрованный пакет)
            self._send_game(pc.pkt_client_to_server_handshake())
            self._event("шифрование включено (fakeGCM)")

        elif pid == pc.PKT_RESOURCE_PACKS_INFO:  # 6
            self.stats.state = STATE_PACKS
            self._send_game(pc.pkt_resource_pack_client_response(pc.PACK_RESPONSE_HAVE_ALL_PACKS))
            self._event("ресурсы: HaveAllPacks отправлен")

        elif pid == pc.PKT_RESOURCE_PACK_STACK:  # 7
            self._send_game(pc.pkt_resource_pack_client_response(pc.PACK_RESPONSE_COMPLETED))
            self.stats.state = STATE_SPAWNING

        elif pid == pc.PKT_START_GAME:  # 11
            try:
                _, runtime_id, pos_eye, pitch, yaw = pc.decode_start_game_pos(payload)
                self.pos = (pos_eye[0], pos_eye[1] - 1.62, pos_eye[2])
                self.pitch = pitch
                self.yaw = yaw
            except (ValueError, struct.error):
                _, runtime_id = pc.decode_start_game_head(payload)
            self.runtime_id = runtime_id
            self._send_game(pc.pkt_request_chunk_radius(self.cfg.get("CHUNK_RADIUS", 4)))
            if self._spawn_timer_task:
                self._spawn_timer_task.cancel()
            self._spawn_timer_task = asyncio.create_task(self._do_spawn())
            self._event(f"StartGame получен (runtimeId={runtime_id})")

        elif pid == pc.PKT_ADD_PLAYER:  # 12
            if self.target_name:
                try:
                    uname, rid, pos_feet, pitch, yaw, hyaw = pc.decode_add_player(payload)
                    clean_u = _MC_COLOR_RE.sub("", uname).strip().lower()
                    tlow = self.target_name.lower()
                    if clean_u == tlow:
                        self.target_runtime_id = rid
                        self.target_rot = (pitch, yaw, hyaw)
                        self._record_target_pos(pos_feet, rot=(pitch, yaw, hyaw), reset=True)
                        self._event(f"цель {uname} найдена (rid={rid}, pos={pos_feet[0]:.1f},{pos_feet[1]:.1f},{pos_feet[2]:.1f})")
                except (ValueError, struct.error):
                    pass

        elif pid == pc.PKT_MOVE_PLAYER:  # 19
            try:
                rid, pos_eye, pitch, yaw, hyaw, mode, on_ground = pc.decode_move_player(payload)
                pos_feet = (pos_eye[0], pos_eye[1] - 1.62, pos_eye[2])
                if self.runtime_id is not None and rid == self.runtime_id:
                    self.pos = pos_feet
                    self.pitch = pitch
                    self.yaw = yaw
                    self.head_yaw = hyaw
                    if mode in (1, 2):  # MODE_RESET / MODE_TELEPORT
                        self._handled_teleport = True
                elif self.target_runtime_id is not None and rid == self.target_runtime_id:
                    self.target_rot = (pitch, yaw, hyaw)
                    self._record_target_pos(pos_feet, rot=(pitch, yaw, hyaw),
                                            on_ground=on_ground, teleport=(mode == 2))
            except (ValueError, struct.error):
                pass

        elif pid == pc.PKT_MOVE_ACTOR_ABSOLUTE:  # 18
            if self.target_runtime_id is not None:
                try:
                    rid, flags, pos_eye, pitch, yaw, hyaw = pc.decode_move_actor_absolute(payload)
                    if rid == self.target_runtime_id:
                        # Для Human/Player сервер шлёт y = feet + 1.621 (глаза)
                        pos_feet = (pos_eye[0], pos_eye[1] - 1.621, pos_eye[2])
                        self.target_rot = (pitch, yaw, hyaw)
                        self._record_target_pos(
                            pos_feet, rot=(pitch, yaw, hyaw),
                            on_ground=bool(flags & 0x01), teleport=bool(flags & 0x02),
                        )
                except (ValueError, struct.error):
                    pass

        elif pid == pc.PKT_MOVE_ACTOR_DELTA:  # 111
            if self.target_runtime_id is not None and self.target_pos is not None:
                try:
                    rid, flags, upd = pc.decode_move_actor_delta(payload)
                    if rid == self.target_runtime_id:
                        tx, ty, tz = self.target_pos
                        tp, tyaw, thyaw = self.target_rot
                        if "x" in upd:
                            tx = upd["x"]
                        if "y" in upd:
                            ty = upd["y"] - 1.621
                        if "z" in upd:
                            tz = upd["z"]
                        if "pitch" in upd:
                            tp = upd["pitch"]
                        if "yaw" in upd:
                            tyaw = upd["yaw"]
                        if "head_yaw" in upd:
                            thyaw = upd["head_yaw"]
                        self.target_rot = (tp, tyaw, thyaw)
                        self._record_target_pos(
                            (tx, ty, tz), rot=(tp, tyaw, thyaw),
                            on_ground=bool(flags & 0x40), teleport=bool(flags & 0x80),
                        )
                except (ValueError, struct.error):
                    pass

        elif pid == pc.PKT_SET_ACTOR_DATA:  # 39
            if self.target_runtime_id is not None:
                try:
                    rid, aflags = pc.decode_set_actor_data_flags(payload)
                    if rid == self.target_runtime_id and aflags is not None:
                        sneak = bool(aflags & (1 << pc.ACTOR_FLAG_SNEAKING))
                        sprint = bool(aflags & (1 << pc.ACTOR_FLAG_SPRINTING))
                        changed = (sneak != self.target_sneaking) or (sprint != self.target_sprinting)
                        self.target_sneaking = sneak
                        self.target_sprinting = sprint
                        if changed and self.target_pos is not None:
                            if self.target_path:
                                self.target_path[-1]["sneak"] = sneak
                                self.target_path[-1]["sprint"] = sprint
                            else:
                                self._record_target_pos(self.target_pos, rot=self.target_rot, force=True)
                except (ValueError, struct.error):
                    pass

        elif pid == pc.PKT_ANIMATE:  # 44
            if self.target_runtime_id is not None:
                try:
                    action, rid = pc.decode_animate(payload)
                    if rid == self.target_runtime_id and action == pc.ANIMATE_SWING_ARM:
                        if self.target_path:
                            self.target_path[-1]["swing"] = True
                        else:
                            self._pending_swing = True
                except (ValueError, struct.error):
                    pass

        elif pid == pc.PKT_REMOVE_ACTOR:  # 14
            if self.target_runtime_id is not None:
                try:
                    uid = pc.decode_remove_actor(payload)
                    if uid == self.target_runtime_id:
                        self.target_runtime_id = None
                        self.target_pos = None
                        self.target_path.clear()
                        self._event(f"цель {self.target_name} пропала из видимости")
                except (ValueError, struct.error):
                    pass

        elif pid == pc.PKT_SET_LOCAL_PLAYER_AS_INITIALIZED:  # 113 (наш же — не бывает)
            pass

        elif pid == pc.PKT_MODAL_FORM_REQUEST:  # 100
            form_id, form_json = pc.decode_modal_form_request(payload)
            await self._handle_form(form_id, form_json)

        elif pid == pc.PKT_NETWORK_STACK_LATENCY:  # 115
            ts = pc.decode_network_stack_latency(payload)
            self._send_game(pc.pkt_network_stack_latency_response(ts))

        elif pid == pc.PKT_TEXT:  # 9
            src, msg = pc.decode_text_full(payload)
            if msg:
                low = msg.lower()
                if any(h in low for h in SUCCESS_HINTS) and self.password_form_id is not None:
                    if self.stats.password_ok is not False:
                        self.stats.password_ok = True
                        self._event(f"чат: {msg[:80]}")
                elif any(h in low for h in FAIL_HINTS) and self.password_form_id is not None:
                    self.stats.password_ok = False
                    self._event(f"чат: {msg[:80]}")
                else:
                    self._event(f"чат: {msg[:80]}")
                self._maybe_handle_leader_command(src, msg)

        elif pid == pc.PKT_DISCONNECT:  # 5
            reason, message = pc.decode_disconnect(payload)
            text = message or reason and f"код {reason}" or ""
            raise SessionEnded(f"сервер отключил: {text}")

        # все прочие пакеты игнорируем — фрейминг гарантирует целостность
        return

    def _extract_leader_text(self, src: str, msg: str) -> str | None:
        if not self.target_name:
            return None
        clean_src = _MC_COLOR_RE.sub("", src or "").strip()
        clean_msg = _MC_COLOR_RE.sub("", msg or "").strip()
        tlow = self.target_name.lower()
        if clean_src and clean_src.lower() == tlow:
            return clean_msg
        # Кастомный формат чата сервера: "... Player » !/spawn" или "... Player: !привет"
        m = re.search(rf"\b{re.escape(self.target_name)}\b\s*(?:»|:|>|->)\s*(.+)$", clean_msg, re.IGNORECASE)
        if m:
            return m.group(1).strip()
        return None

    def _maybe_handle_leader_command(self, src: str, msg: str):
        if not self.stats.joined:
            return
        text = self._extract_leader_text(src, msg)
        if not text:
            return
        prefix = str(self.cfg.get("CMD_PREFIX", "!") or "!")
        if not text.startswith(prefix):
            return
        body = text[len(prefix):].strip()
        if not body:
            return
        if self.repl is not None and self.repl.handle_chat_command(body, sender=self.target_name):
            return
        asyncio.create_task(self._exec_leader_command(body))

    async def _exec_leader_command(self, body: str):
        await asyncio.sleep(random.uniform(0.1, 0.45))
        if self._session_dead.is_set() or self._stop:
            return
        low = body.lower()
        if low in ("stop", "стой", "стоп"):
            self.follow_paused = True
            self._event("команда лидера: стою")
            return
        if low in ("go", "иди", "ко мне", "follow"):
            self.follow_paused = False
            self._event("команда лидера: бегу за целью")
            return
        # !pos X Y Z / !goto X Y Z / !X Y Z — ручная передача локации лидера всем ботам
        m_pos = re.match(r"^(?:(?:pos|goto|tp|loc)\s+)?(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)$",
                         body, re.IGNORECASE)
        if m_pos:
            px, py, pz = float(m_pos.group(1)), float(m_pos.group(2)), float(m_pos.group(3))
            self.follow_paused = False
            self._record_target_pos((px, py, pz), reset=True, from_shared=False)
            self._event(f"получена локация лидера из чата: {px:.1f}, {py:.1f}, {pz:.1f}")
            return
        if body.startswith("/"):
            self._send_game(pc.pkt_command_request(body))
            self._event(f"повторил команду: {body[:60]}")
        else:
            self._send_game(pc.pkt_text_chat(body, self.nick))
            self._event(f"повторил в чат: {body[:60]}")

    async def _do_spawn(self):
        try:
            await asyncio.sleep(self.cfg.get("SPAWN_DELAY", 1.2))
            if self.runtime_id is not None and not self._session_dead.is_set():
                self._send_game(pc.pkt_set_local_player_as_initialized(self.runtime_id))
                self._initialized = True
                self._event("SetLocalPlayerAsInitialized отправлен")
        except asyncio.CancelledError:
            pass

    def _record_target_pos(self, pos_feet: tuple[float, float, float],
                           rot: tuple[float, float, float] | None = None,
                           on_ground: bool = True, teleport: bool = False,
                           reset: bool = False, force: bool = False,
                           from_shared: bool = False):
        now = time.monotonic()
        prev_pos = self.target_pos
        self.target_pos = pos_feet
        if rot is not None:
            self.target_rot = rot
        pitch, yaw, hyaw = self.target_rot

        if prev_pos is None or math.dist(prev_pos, pos_feet) >= 0.08:
            self.target_last_move_ts = now

        if not from_shared and self.leader is not None:
            self.leader.update(
                pos_feet, rot=self.target_rot,
                sneaking=getattr(self, "target_sneaking", False),
                sprinting=getattr(self, "target_sprinting", False),
            )
            self._leader_seq_seen = self.leader.seq

        def make_wp(jump: bool = False) -> dict:
            return {
                "pos": pos_feet,
                "pitch": pitch,
                "yaw": yaw,
                "head_yaw": hyaw,
                "sneak": getattr(self, "target_sneaking", False),
                "sprint": getattr(self, "target_sprinting", False),
                "jump": jump,
                "swing": False,
                "teleport": teleport,
            }

        if reset or not hasattr(self, "target_path"):
            self.target_path = [make_wp(False)]
            return
        if not self.target_path:
            self.target_path.append(make_wp(False))
            return

        last = self.target_path[-1]
        lx, ly, lz = last["pos"]
        dist = math.dist((lx, ly, lz), pos_feet)
        dy = pos_feet[1] - ly
        jumped = (0.16 < dy <= 1.45) and not on_ground or (0.35 < dy <= 1.35)
        if force or teleport or dist >= 0.12 or jumped:
            self.target_path.append(make_wp(jumped))
            if len(self.target_path) > 3000:
                self.target_path = self.target_path[-2200:]
        else:
            # Обновляем поворот на последней точке, пока цель стоит на месте
            last["pitch"] = pitch
            last["yaw"] = yaw
            last["head_yaw"] = hyaw

    def _remaining_path_len(self) -> float:
        if self.pos is None or not self.target_path:
            return 0.0
        ox, oz = getattr(self, "crowd_offset", (0.0, 0.0))
        x0, y0, z0 = self.target_path[0]["pos"]
        total = math.dist(self.pos, (x0 + ox, y0, z0 + oz))
        for i in range(1, len(self.target_path)):
            total += math.dist(self.target_path[i - 1]["pos"], self.target_path[i]["pos"])
        return total

    async def _follow_loop(self):
        """Повторяет точный маршрут и действия FOLLOW_TARGET; когда цель остановилась — подходит вплотную."""
        dt = 0.05  # 20 тиков/сек
        follow_dist = float(self.cfg.get("FOLLOW_DIST", 1.6))
        stop_dist = float(self.cfg.get("STOP_DIST", 0.5))
        base_speed = float(self.cfg.get("FOLLOW_SPEED", 4.3))
        sprint_speed = float(self.cfg.get("SPRINT_SPEED", 5.6))
        sneak_speed = 1.5
        try:
            while not self._session_dead.is_set() and not self._stop:
                await asyncio.sleep(dt)
                if not self.stats.joined or not self._initialized or self.pos is None:
                    continue
                if self.password_form_id is not None and not self.stats.password_submitted:
                    continue

                # Режим спокойного стояния на земле на спавне (без движения, полёта и приседа)
                if not self.target_name or getattr(self, "follow_paused", False):
                    bx, by, bz = self.pos
                    iflags = 0
                    if getattr(self, "_handled_teleport", False):
                        iflags |= pc.INPUT_FLAG_HANDLED_TELEPORT
                        self._handled_teleport = False
                    if getattr(self, "_bot_sneaking", False):
                        iflags |= pc.INPUT_FLAG_STOP_SNEAKING
                        self._bot_sneaking = False
                    if getattr(self, "_bot_sprinting", False):
                        iflags |= pc.INPUT_FLAG_STOP_SPRINTING
                        self._bot_sprinting = False
                    self._move_tick += 1
                    self._send_game(pc.pkt_player_auth_input(
                        (bx, by + 1.62, bz), 0.0, self.yaw, self.yaw,
                        0.0, 0.0, self._move_tick, (0.0, 0.0, 0.0),
                        input_flags=iflags,
                    ))
                    continue
                # Если этот бот не видит лидера напрямую, берём координаты из LeaderTracker своего порта
                if self.leader is not None and self.leader.pos is not None:
                    if self.target_runtime_id is None and self.leader.seq != getattr(self, "_leader_seq_seen", 0):
                        self._leader_seq_seen = self.leader.seq
                        # Не бежим к чужим координатам, если они дальше 35 блоков (другой мир/арена)
                        if math.dist(self.pos, self.leader.pos) <= 35.0:
                            self.target_sneaking = self.leader.sneaking
                            self.target_sprinting = self.leader.sprinting
                            self._record_target_pos(self.leader.pos, rot=self.leader.rot, from_shared=True)
                if self.target_pos is None and not self.target_path:
                    continue

                now = time.monotonic()
                target_stopped = (now - getattr(self, "target_last_move_ts", 0.0)) >= 0.65
                desired_dist = stop_dist if target_stopped else follow_dist
                ox, oz = getattr(self, "crowd_offset", (0.0, 0.0))

                # Если цель стоит, а маршрут уже пуст, но мы ещё дальше stop_dist — добавим точку цели
                if target_stopped and not self.target_path and self.target_pos is not None:
                    tx0, ty0, tz0 = self.target_pos
                    if math.dist(self.pos, (tx0 + ox, ty0, tz0 + oz)) > desired_dist + 0.08:
                        self._record_target_pos(self.target_pos, rot=getattr(self, "target_rot", (0.0, 0.0, 0.0)), force=True)

                bx, by, bz = self.pos
                rem = self._remaining_path_len()
                move_z = 0.0
                step_x = step_y = step_z = 0.0
                want_sneak = getattr(self, "target_sneaking", False)
                want_sprint = False
                do_jump = False
                do_swing = getattr(self, "_pending_swing", False)
                self._pending_swing = False

                if self.target_path and rem > desired_dist:
                    cur_wp = self.target_path[0]
                    want_sneak = bool(cur_wp.get("sneak", False)) and rem < 4.0
                    want_sprint = bool(cur_wp.get("sprint", False)) or rem > 5.0
                    cur_speed = sprint_speed if want_sprint else (sneak_speed if want_sneak else base_speed)
                    budget = min(cur_speed * dt, rem - desired_dist)
                    need_fly = False

                    while budget > 1e-4 and self.target_path:
                        wp = self.target_path[0]
                        wx0, wy, wz0 = wp["pos"]
                        wx, wz = wx0 + ox, wz0 + oz
                        dx, dy, dz = wx - bx, wy - by, wz - bz
                        horiz = math.hypot(dx, dz)

                        if wp.get("jump") or (0.2 < dy <= 1.4):
                            do_jump = True
                        if wp.get("swing"):
                            do_swing = True
                            wp["swing"] = False

                        # Не летаем по воздуху (иначе анти-чит кикает за Fly/Speed):
                        # если большой вертикальный разрыв или цель слишком далеко — пропускаем маршрут
                        if dy > 2.0 or abs(dy) > 4.0 or horiz > 35.0:
                            self.target_path.clear()
                            budget = 0.0
                            break

                        # Обычная ходьба + прыжки по шагам цели
                        if horiz <= 0.05 and abs(dy) <= 0.15:
                            self.pitch = wp.get("pitch", self.pitch)
                            self.target_path.pop(0)
                            continue
                        if horiz > 0.01:
                            self.yaw = math.degrees(math.atan2(-dx, dz)) % 360.0
                            self.head_yaw = self.yaw
                        self.pitch = wp.get("pitch", self.pitch)
                        step_len = max(horiz, abs(dy) * 0.5, 1e-4)
                        if horiz <= budget and abs(dy) <= max(budget * 2.0, 0.4):
                            bx, by, bz = wx, wy, wz
                            step_x += dx
                            step_y += dy
                            step_z += dz
                            budget -= min(budget, step_len)
                            self.target_path.pop(0)
                        else:
                            k = min(1.0, budget / max(horiz, abs(dy) * 0.5, 1e-4))
                            mx, my, mz = dx * k, dy * k, dz * k
                            bx += mx
                            by += my
                            bz += mz
                            step_x += mx
                            step_y += my
                            step_z += mz
                            budget = 0.0
                        move_z = 1.0

                    self._flying = False
                    self.pos = (bx, by, bz)
                else:
                    if self._flying:
                        self._flying = False
                    # Стоим рядом с целью: повторяем присед/удары и смотрим на цель (или повторяем взгляд)
                    if self.target_path:
                        last_wp = self.target_path[-1]
                        if last_wp.get("swing"):
                            do_swing = True
                            last_wp["swing"] = False
                        want_sneak = bool(last_wp.get("sneak", want_sneak))
                        if target_stopped and rem <= desired_dist:
                            self.target_path.clear()
                    if self.target_pos is not None:
                        tx, ty, tz = self.target_pos
                        dx, dz = tx - bx, tz - bz
                        h = math.hypot(dx, dz)
                        if h > 0.15:
                            self.yaw = math.degrees(math.atan2(-dx, dz)) % 360.0
                            self.head_yaw = self.yaw
                            self.pitch = -math.degrees(math.atan2((ty + 1.5) - (by + 1.62), h))
                        elif hasattr(self, "target_rot"):
                            self.pitch, self.yaw, self.head_yaw = self.target_rot

                # Формируем флаги действий PlayerAuthInput
                iflags = 0
                if move_z > 0.0:
                    iflags |= pc.INPUT_FLAG_UP
                if getattr(self, "_handled_teleport", False):
                    iflags |= pc.INPUT_FLAG_HANDLED_TELEPORT
                    self._handled_teleport = False
                if do_jump:
                    iflags |= (pc.INPUT_FLAG_JUMP_DOWN | pc.INPUT_FLAG_JUMPING
                               | pc.INPUT_FLAG_WANT_UP | pc.INPUT_FLAG_START_JUMPING)
                if want_sneak:
                    iflags |= (pc.INPUT_FLAG_SNEAKING | pc.INPUT_FLAG_SNEAK_DOWN | pc.INPUT_FLAG_WANT_DOWN)
                if want_sneak != getattr(self, "_bot_sneaking", False):
                    iflags |= pc.INPUT_FLAG_START_SNEAKING if want_sneak else pc.INPUT_FLAG_STOP_SNEAKING
                    self._bot_sneaking = want_sneak
                if want_sprint and move_z > 0.0:
                    iflags |= (pc.INPUT_FLAG_SPRINT_DOWN | pc.INPUT_FLAG_SPRINTING)
                active_sprint = want_sprint and move_z > 0.0
                if active_sprint != getattr(self, "_bot_sprinting", False):
                    iflags |= pc.INPUT_FLAG_START_SPRINTING if active_sprint else pc.INPUT_FLAG_STOP_SPRINTING
                    self._bot_sprinting = active_sprint
                if do_swing:
                    iflags |= pc.INPUT_FLAG_MISSED_SWING

                self._move_tick += 1
                self._send_game(pc.pkt_player_auth_input(
                    (bx, by + 1.62, bz), self.pitch, self.yaw, getattr(self, "head_yaw", self.yaw),
                    0.0, move_z, self._move_tick, (step_x, step_y, step_z),
                    input_flags=iflags,
                ))
                if do_swing and self.runtime_id is not None:
                    self._send_game(pc.pkt_animate(pc.ANIMATE_SWING_ARM, self.runtime_id))
        except asyncio.CancelledError:
            pass

    # ---------------------------------------------------------------- форма
    async def _handle_form(self, form_id: int, form_json: str):
        password = self.stats.password
        try:
            form_obj = json.loads(form_json)
        except json.JSONDecodeError:
            form_obj = {}
        is_password_form = (
            form_obj.get("type") == "custom_form"
            and any(el.get("type") == "input" for el in (form_obj.get("content") or []))
        )

        if not is_password_form:
            wipe_sec = _parse_wipe_playtime(form_obj)
            if wipe_sec is not None:
                old_sec = int(self.stats.playtime_sec)
                self.stats.playtime_sec = float(wipe_sec)
                self.stats.playtime_synced = True
                diff = wipe_sec - old_sec
                sign = "+" if diff >= 0 else ""
                log.info("[%s] /stats синхронизация (за вайп): %ds (было %ds, %s%ds)",
                         self.nick, wipe_sec, old_sec, sign, diff)
                self._event(f"stats (вайп): {_fmt_hms(wipe_sec)} ({sign}{diff}с)")
            else:
                log.info("[%s] non-password form id=%s type=%s title=%r",
                         self.nick, form_id, form_obj.get("type"), form_obj.get("title"))
                self._event(f"форма (не пароль): {form_obj.get('title') or form_obj.get('type')}")
            # Аккуратно закрываем окно (cancel_reason=0)
            async def _close_non_pw():
                await asyncio.sleep(random.uniform(0.5, 1.2))
                if not self._session_dead.is_set() and not self._stop:
                    self._send_game(pc.pkt_modal_form_response(form_id, None, cancel_reason=0))
            asyncio.create_task(_close_non_pw())
            return

        already_submitted = self.password_form_id is not None

        if already_submitted:
            # повторное окно пароля => сервер не принял предыдущий ввод
            self.stats.password_ok = False
            self._event("окно пароля пришло повторно — пароль не принят")
            if len(self.form_seen_ids) >= 3:
                return  # не зацикливаемся

        self.password_form_id = form_id
        if not self.stats.screenshots:
            self._event("получено окно ввода пароля — сохраняю скриншот")
            # «скриншот» окна пароля: рисуем форму как её показал бы клиент
            try:
                import screens
                fname = screens.save_password_form_screenshot(
                    self.nick, form_json, password,
                    self.cfg.get("SCREENSHOTS_DIR", "screenshots"))
                self.stats.screenshots.append(fname)
                self._event(f"скриншот: {fname}")
            except Exception as e:
                self._event(f"скриншот не удался: {e}")

        self.form_seen_ids.add(form_id)
        response_json = pc.build_form_response_json(form_json, password)
        log.info("[%s] form id=%s raw=%s -> resp=%s", self.nick, form_id, form_json[:300], response_json)
        if response_json is None:
            self._event("форма не распознана как окно ввода")
            return
        delay = self.cfg.get("FORM_SUBMIT_DELAY", (1.5, 3.5))
        if isinstance(delay, (list, tuple)):
            delay = random.uniform(*delay)
        await asyncio.sleep(delay)
        if self._session_dead.is_set():
            return
        self._send_game(pc.pkt_modal_form_response(form_id, response_json))
        self.stats.password_submitted = True
        self._event(f"пароль отправлен ({len(password)} симв.)")

        # если через N секунд нет опровержений и мы всё ещё в игре — считаем принятым
        self._pending_password_confirm = asyncio.create_task(self._confirm_password_later(10.0))

    async def _confirm_password_later(self, sec: float):
        try:
            await asyncio.sleep(sec)
            if self.stats.password_ok is None and self.stats.joined:
                self.stats.password_ok = True
        except asyncio.CancelledError:
            pass

    async def _stats_sync_loop(self):
        """Периодически (неодновременно для разных ботов) запрашивает /stats,
        чтобы скорректировать playtime по статистике за вайп."""
        interval = self.cfg.get("STATS_SYNC_INTERVAL", [240.0, 420.0])
        if isinstance(interval, (list, tuple)) and len(interval) >= 2:
            lo, hi = float(interval[0]), float(interval[1])
        else:
            val = float(interval)
            lo, hi = val * 0.8, val * 1.2
        if hi <= 0:
            return
        try:
            # Первый запрос — с уникальным разбросом по индексу бота, чтобы не спамить /stats залпом
            first_delay = 12.0 + self.idx * 6.5 + random.uniform(2.0, 12.0)
            await asyncio.sleep(first_delay)
            while not self._session_dead.is_set() and not self._stop:
                if (self.stats.joined and self._initialized
                        and (self.password_form_id is None or self.stats.password_ok is True)):
                    self._send_game(pc.pkt_command_request("/stats"))
                    log.debug("[%s] отправлен /stats для сверки playtime", self.nick)
                await asyncio.sleep(random.uniform(lo, hi))
        except asyncio.CancelledError:
            pass

    # ---------------------------------------------------------------- send
    def _send_game(self, packet: bytes):
        self.raknet.send_user_payload(pc.batch_encode([packet], self.compression_threshold))


def _fmt_hms(sec: int) -> str:
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def _parse_wipe_playtime(form_obj: dict) -> int | None:
    """Извлекает наигранное время из блока 'Статистика (за вайп)' формы /stats.
    Возвращает количество секунд или None, если это не форма статистики."""
    content = form_obj.get("content")
    if isinstance(content, str):
        raw_text = content
    elif isinstance(content, list):
        raw_text = "\n".join(str(el.get("text", "")) for el in content if isinstance(el, dict))
    else:
        return None

    clean = _MC_COLOR_RE.sub("", raw_text)
    m_wipe = re.search(r"статистика\s*\(\s*за\s+вайп\s*\)\s*:?(.*)", clean, re.IGNORECASE | re.DOTALL)
    if not m_wipe:
        return None
    section = m_wipe.group(1)
    # Обрезаем до следующего блока ("Статистика (за всё время)")
    m_next = re.search(r"статистика\s*\(", section, re.IGNORECASE)
    if m_next:
        section = section[:m_next.start()]

    m_line = re.search(r"времени\s+в\s+игре\s*:\s*([^\r\n]+)", section, re.IGNORECASE)
    if not m_line:
        return None
    val_str = m_line.group(1).strip()

    total = 0
    matched = False
    for pat, mult in (
        (r"(\d+)\s*(?:дн\.?|дней|дня|день|д\.?|d\b)", 86400),
        (r"(\d+)\s*(?:час(?:а|ов)?|ч\.?|h\b)", 3600),
        (r"(\d+)\s*(?:минут(?:а|ы)?|мин\.?|м\.?|m\b)", 60),
        # Учитываем и кириллическую 'с', и латинскую 'c' (как на сервере: "39мин. 13c")
        (r"(\d+)\s*(?:секунд(?:а|ы)?|сек\.?|[сc]\.?|s\b)", 1),
    ):
        m = re.search(pat, val_str, re.IGNORECASE)
        if m:
            total += int(m.group(1)) * mult
            matched = True
    return total if matched else None


def hashlib_sha256(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()
