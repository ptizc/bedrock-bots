# -*- coding: utf-8 -*-
"""
raknet_client.py — асинхронный клиент RakNet (то, что под Bedrock лежит нижним слоем).

Форматы сверены с RakLib (pmmp) — реализацией RakNet, с которой работают BDS/PocketMine/Nukkit:
  * RakNet protocol version = 11 (PMMP: MCPE_RAKNET_PROTOCOL_VERSION = 11)
  * Datagram: 0x84 + seqNumber u24 LE + фреймы
  * ACK = 0xC0, NAK = 0xA0: [u16 BE count][records: 0x01+u24LE | 0x02+u24LE+u24LE]
  * Frame: [flags: reliability<<5 | split 0x10][u16 BE длина в БИТАХ]
      + u24 LE messageIndex (если reliable)
      + u24 LE sequenceIndex (если sequenced)
      + u24 LE orderIndex + u8 orderChannel (если ordered)
      + u32 BE splitCount + u16 BE splitID + u32 BE splitIndex (если split)
  * ordered-доставка применяется к реассемблированным пакетам (фрагменты не конкурируют за orderIndex)
"""
from __future__ import annotations

import asyncio
import logging
import socket
import struct
import time

log = logging.getLogger("raknet")

RAKNET_PROTOCOL_VERSION = 11
MAGIC = b"\x00\xff\xff\x00\xfe\xfe\xfe\xfe\xfd\xfd\xfd\xfd\x12\x34\x56\x78"

ID_CONNECTED_PING = 0x00
ID_CONNECTED_PONG = 0x03
ID_OPEN_CONNECTION_REQUEST_1 = 0x05
ID_OPEN_CONNECTION_REPLY_1 = 0x06
ID_OPEN_CONNECTION_REQUEST_2 = 0x07
ID_OPEN_CONNECTION_REPLY_2 = 0x08
ID_CONNECTION_REQUEST = 0x09
ID_CONNECTION_REQUEST_ACCEPTED = 0x10
ID_NEW_INCOMING_CONNECTION = 0x13
ID_DISCONNECTION_NOTIFICATION = 0x15
ID_INCOMPATIBLE_PROTOCOL = 0x19

RELIABILITY_UNRELIABLE = 0
RELIABILITY_RELIABLE = 2
RELIABILITY_ORDERED = 3

SYSTEM_ADDRESS_COUNT = 20  # RakLib::$SYSTEM_ADDRESS_COUNT

DATAGRAM_FLAG_VALID = 0x80
FLAG_ACK = 0xC0
FLAG_NAK = 0xA0

MAX_TRIES = 12
RESEND_INTERVAL = 1.0
SPLIT_EXPIRE = 30.0


def _u24le(v: int) -> bytes:
    return struct.pack("<I", v & 0xFFFFFF)[:3]


def _read_u24le(buf: bytes, off: int):
    return int.from_bytes(buf[off:off + 3], "little"), off + 3


def _now_ms() -> int:
    return int(time.monotonic() * 1000) & 0xFFFFFFFFFFFFFFFF


class RakNetError(Exception):
    pass


class VersionIncompatible(RakNetError):
    pass


# ----------------------------------------------------------------------------
# Фрейм
# ----------------------------------------------------------------------------

class Frame:
    __slots__ = ("reliability", "message_index", "order_index", "order_channel",
                 "split_count", "split_id", "split_index", "payload")

    def __init__(self, payload: bytes, reliability: int = RELIABILITY_ORDERED,
                 order_channel: int = 0):
        self.payload = payload
        self.reliability = reliability
        self.message_index = None
        self.order_index = None
        self.order_channel = order_channel
        self.split_count = None
        self.split_id = None
        self.split_index = None

    @property
    def header_len(self) -> int:
        n = 3  # flags + length
        if self.reliability in (2, 3, 4):
            n += 3
        if self.reliability in (1, 3, 4):
            n += 4  # orderIndex + channel
        if self.split_count is not None:
            n += 10
        return n


def _encode_split_fields(count: int, split_id: int, index: int) -> bytes:
    # RakLib: putInt(count) BE + putShort(id) BE + putInt(index) BE
    return struct.pack(">I", count) + struct.pack(">H", split_id) + struct.pack(">I", index)


def _frame_encode(frame: Frame) -> bytes:
    flags = (frame.reliability << 5) | (0x10 if frame.split_count is not None else 0)
    out = bytearray()
    out.append(flags)
    out += struct.pack(">H", len(frame.payload) << 3)
    if frame.reliability in (2, 3, 4):
        out += _u24le(frame.message_index)
    if frame.reliability in (1, 4):
        out += _u24le(frame.order_index)  # у sequenced — sequenceIndex; мы sequenced не шлём
    if frame.reliability in (1, 3, 4):
        out += _u24le(frame.order_index)
        out.append(frame.order_channel)
    if frame.split_count is not None:
        out += _encode_split_fields(frame.split_count, frame.split_id, frame.split_index)
    out += frame.payload
    return bytes(out)


def _frame_decode(buf: bytes, off: int):
    flags = buf[off]
    off += 1
    reliability = (flags >> 5) & 0x07
    has_split = (flags & 0x10) != 0
    length_bits = struct.unpack(">H", buf[off:off + 2])[0]
    off += 2
    length = (length_bits + 7) // 8

    message_index = None
    if reliability in (2, 3, 4):
        message_index, off = _read_u24le(buf, off)
    if reliability in (1, 4):
        _sequence_index, off = _read_u24le(buf, off)
    order_index = None
    order_channel = 0
    if reliability in (1, 3, 4):
        order_index, off = _read_u24le(buf, off)
        order_channel = buf[off]
        off += 1

    f = Frame(b"", reliability)
    f.message_index = message_index
    f.order_index = order_index
    f.order_channel = order_channel
    if has_split:
        f.split_count = struct.unpack(">I", buf[off:off + 4])[0]; off += 4
        f.split_id = struct.unpack(">H", buf[off:off + 2])[0]; off += 2
        f.split_index = struct.unpack(">I", buf[off:off + 4])[0]; off += 4
    if off + length > len(buf):
        raise ValueError("frame: длина за пределами датаграммы")
    f.payload = buf[off:off + length]
    return f, off + length


# ----------------------------------------------------------------------------
# Адреса в формате RakNet
# ----------------------------------------------------------------------------

def _addr_encode(ip: str, port: int) -> bytes:
    out = bytearray(b"\x04")
    for part in ip.split("."):
        out.append((~int(part)) & 0xFF)
    out += struct.pack(">H", port)
    return bytes(out)


def _addr_decode(buf: bytes, off: int):
    ver = buf[off]
    off += 1
    if ver == 4:
        ip = ".".join(str((~buf[off + i]) & 0xFF) for i in range(4))
        off += 4
        port = struct.unpack(">H", buf[off:off + 2])[0]
        off += 2
        return (ip, port), off
    elif ver == 6:
        # family LShort LE, port BE, flow u32, ip 16, scope u32
        off += 2
        port = struct.unpack(">H", buf[off:off + 2])[0]; off += 2
        off += 4
        ip = ".".join(str(b) for b in buf[off:off + 4])  # упрощённо; IPv6 нам не нужен
        off += 16 + 4
        return (ip, port), off
    raise RakNetError(f"неизвестный тип адреса {ver}")


_ZERO_ADDR = _addr_encode("0.0.0.0", 0)


# ----------------------------------------------------------------------------
# Клиент
# ----------------------------------------------------------------------------

class RakNetClient(asyncio.DatagramProtocol):
    def __init__(self, host: str, port: int, guid: int, mtu: int = 1400,
                 socks5: tuple[str, int] | None = None):
        self.host = host
        self.port = port
        self.guid = guid & 0xFFFFFFFFFFFFFFFF
        self.mtu = min(max(mtu, 576), 1492)
        self.socks5 = socks5
        self._socks_tcp_writer = None
        self._socks_udp_header: bytes | None = None
        self.transport = None
        self.closed = False

        # состояние handshake
        self.connected = asyncio.Event()
        self.connect_error = None
        self._hs_stage = "init"

        # RakNet-структуры
        self._send_seq = 0
        self._message_index = 0
        self._order_index = 0
        self._split_id = 0

        self._out_frames: list[bytes] = []
        self._pending_acks: set[int] = set()
        self._last_recv_seq = None
        self._seen_seqs: set[int] = set()
        self._seen_messages: dict[int, None] = {}

        # [message_index] -> (frame_bytes, last_send_time, tries)
        self._reliable_unacked: dict[int, tuple[bytes, float, int]] = {}
        # [datagram_seq] -> список message_index фреймов внутри (для ACK/NAK)
        self._datagram_frames: dict[int, list[int]] = {}

        self._split_parts: dict[int, dict] = {}
        self._split_order_index: dict[int, int] = {}
        self._ordered_buffer: dict[int, Frame] = {}
        self._expected_order = 0
        self._resolved_ip: str = host if self._is_ipv4(host) else "0.0.0.0"

        # шифрование уровня Bedrock (0xFE-фреймы)
        self.crypto = None
        self.compression_enabled = False
        self.compression_threshold = 0

        self.on_user_frame = None   # async callback(frame_payload_without_fe, frame_meta)
        self.on_disconnect = None   # callback(reason)
        self.on_rtt = None          # callback(ms)

        self._pings: dict[int, float] = {}
        self.rtt_ms = None

        self._ack_task = None
        self._resend_task = None
        self._ping_task = None

    @staticmethod
    def _is_ipv4(addr: str) -> bool:
        parts = addr.split(".")
        if len(parts) != 4:
            return False
        try:
            return all(0 <= int(p) <= 255 for p in parts)
        except ValueError:
            return False

    def _send_raw(self, data: bytes):
        if self.transport is None:
            return
        if self._socks_udp_header is not None:
            self.transport.sendto(self._socks_udp_header + data)
        else:
            self.transport.sendto(data)

    async def _setup_socks5_udp(self, timeout: float) -> tuple[str, int]:
        """RFC 1928 SOCKS5 UDP ASSOCIATE -> возвращает (relay_ip, relay_port)."""
        shost, sport = self.socks5
        reader, writer = await asyncio.wait_for(asyncio.open_connection(shost, sport), timeout=timeout)
        self._socks_tcp_writer = writer
        # 1) Greeting: VER=5, NMETHODS=1, NO AUTH(0)
        writer.write(b"\x05\x01\x00")
        await writer.drain()
        resp = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
        if resp != b"\x05\x00":
            raise RakNetError(f"SOCKS5 auth failed: {resp!r}")
        # 2) UDP ASSOCIATE: VER=5, CMD=3, RSV=0, ATYP=1, 0.0.0.0:0
        writer.write(b"\x05\x03\x00\x01\x00\x00\x00\x00\x00\x00")
        await writer.drain()
        hdr = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
        if hdr[0] != 5 or hdr[1] != 0:
            raise RakNetError(f"SOCKS5 UDP ASSOCIATE rejected (code={hdr[1]})")
        atyp = hdr[3]
        if atyp == 1:
            addr_b = await asyncio.wait_for(reader.readexactly(4), timeout=timeout)
            relay_ip = socket.inet_ntoa(addr_b)
        elif atyp == 3:
            ln = (await asyncio.wait_for(reader.readexactly(1), timeout=timeout))[0]
            relay_ip = (await asyncio.wait_for(reader.readexactly(ln), timeout=timeout)).decode("ascii", "replace")
        elif atyp == 4:
            addr_b = await asyncio.wait_for(reader.readexactly(16), timeout=timeout)
            relay_ip = socket.inet_ntop(socket.AF_INET6, addr_b)
        else:
            raise RakNetError(f"SOCKS5 unsupported ATYP={atyp}")
        port_b = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
        relay_port = struct.unpack(">H", port_b)[0]
        if relay_ip in ("0.0.0.0", "::"):
            relay_ip = shost
        return relay_ip, relay_port

    @staticmethod
    def _strip_socks5_udp_header(data: bytes) -> bytes | None:
        if len(data) < 10 or data[2] != 0:
            return None
        atyp = data[3]
        if atyp == 1:
            off = 4 + 4 + 2
        elif atyp == 3:
            off = 5 + data[4] + 2
        elif atyp == 4:
            off = 4 + 16 + 2
        else:
            return None
        return data[off:] if off <= len(data) else None

    # ------------------------------------------------------------------ API
    async def connect(self, timeout: float = 10.0):
        loop = asyncio.get_running_loop()
        if self.socks5 is not None:
            self._hs_stage = f"SOCKS5 UDP ({self.socks5[0]}:{self.socks5[1]})"
            if self._is_ipv4(self.host):
                target_ip = self.host
            else:
                infos = await loop.getaddrinfo(self.host, self.port, family=socket.AF_INET, type=socket.SOCK_DGRAM)
                target_ip = infos[0][4][0]
            self._resolved_ip = target_ip
            self._socks_udp_header = b"\x00\x00\x00\x01" + socket.inet_aton(target_ip) + struct.pack(">H", self.port)
            relay_ip, relay_port = await self._setup_socks5_udp(timeout=min(timeout, 10.0))
            self.transport, _ = await loop.create_datagram_endpoint(
                lambda: self, remote_addr=(relay_ip, relay_port))
        else:
            self.transport, _ = await loop.create_datagram_endpoint(
                lambda: self, remote_addr=(self.host, self.port))
            peer = self.transport.get_extra_info("peername")
            if peer and peer[0] and self._is_ipv4(peer[0]):
                self._resolved_ip = peer[0]
        # OR1 (с автоповтором раз в 2с, если UDP-пакет потерялся)
        self._hs_stage = "OR1 -> ждём OR1_reply"
        body = MAGIC + bytes([RAKNET_PROTOCOL_VERSION])
        pad = self.mtu - 1 - len(body)
        or1_pkt = bytes([ID_OPEN_CONNECTION_REQUEST_1]) + body + b"\x00" * pad
        self._send_raw(or1_pkt)
        deadline = time.monotonic() + timeout
        while not self.connected.is_set():
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise asyncio.TimeoutError()
            try:
                await asyncio.wait_for(self.connected.wait(), min(remain, 2.0))
            except asyncio.TimeoutError:
                if not self.connected.is_set() and self._hs_stage.startswith("OR1"):
                    self._send_raw(or1_pkt)
        if self.connect_error is not None:
            raise self.connect_error
        self._ack_task = asyncio.create_task(self._ack_flush_loop())
        self._resend_task = asyncio.create_task(self._resend_loop())
        self._ping_task = asyncio.create_task(self._ping_loop())
        return self

    def set_crypto(self, crypto):
        self.crypto = crypto

    def enable_compression(self, threshold: int):
        self.compression_enabled = True
        self.compression_threshold = threshold

    def send_user_payload(self, batch_data: bytes, immediate: bool = False):
        """Отправка bedrock-батча: payload = 0xFE (+шифрование, если включено)."""
        payload = b"\xfe" + (self.crypto.encrypt(batch_data) if self.crypto else batch_data)
        self._queue_frame(payload, RELIABILITY_ORDERED)

    def send_raknet_message(self, payload: bytes, reliability: int = RELIABILITY_RELIABLE):
        """Внутренние RakNet-сообщения (ping/pong/disconnect)."""
        self._queue_frame(payload, reliability)

    def disconnect(self, reason: str = ""):
        if self.transport and not self.closed:
            try:
                self.send_raknet_message(bytes([ID_DISCONNECTION_NOTIFICATION]))
                # дожимаем датаграмму с уведомлением
                self._flush_datagram()
            except Exception:
                pass
        self._close(reason)

    def _close(self, reason: str = ""):
        if self.closed:
            return
        self.closed = True
        for t in (self._ack_task, self._resend_task, self._ping_task):
            if t:
                t.cancel()
        if self.transport:
            try:
                self.transport.close()
            except Exception:
                pass
        if self._socks_tcp_writer is not None:
            try:
                self._socks_tcp_writer.close()
            except Exception:
                pass
            self._socks_tcp_writer = None
        if self.on_disconnect:
            try:
                self.on_disconnect(reason)
            except Exception:
                pass

    # --------------------------------------------------- UDP lifecycle
    def connection_lost(self, exc):
        self._close("соединение потеряно" if not self.closed else "")

    def error_received(self, exc):
        log.debug("UDP error: %s", exc)

    def datagram_received(self, data: bytes, addr):
        if self.closed or not data:
            return
        if self._socks_udp_header is not None:
            data = self._strip_socks5_udp_header(data)
            if not data:
                return
        first = data[0]
        try:
            if first == FLAG_ACK:
                self._handle_ack(data)
            elif first == FLAG_NAK:
                self._handle_nak(data)
            elif first & DATAGRAM_FLAG_VALID:  # 0x80..0x9F — датаграмма с фреймами
                self._handle_datagram(data)
            elif first == ID_OPEN_CONNECTION_REPLY_1:
                self._handle_reply1(data)
            elif first == ID_OPEN_CONNECTION_REPLY_2:
                self._handle_reply2(data)
            elif first == ID_CONNECTION_REQUEST_ACCEPTED:
                self._handle_cas(data)
            elif first == ID_INCOMPATIBLE_PROTOCOL:
                self.connect_error = VersionIncompatible("сервер: несовместимая версия RakNet")
                self.connected.set()
            elif first in (0x01, 0x02):
                pass  # чужие unconnected ping — игнорируем
            elif first == 0x03:
                pass
        except Exception as e:
            log.warning("datagram parse error (first=0x%02x, len=%d, stage=%s): %s",
                        first, len(data), self._hs_stage, e)

    # ------------------------------------------------- offline handshake
    def _handle_reply1(self, data: bytes):
        off = 1 + 16  # id + magic
        struct.unpack(">Q", data[off:off + 8]); off += 8
        sec = data[off]; off += 1
        cookie = None
        if sec != 0:
            if len(data) - off < 6:
                self.connect_error = RakNetError("некорректный OpenConnectionReply1 (cookie)")
                self.connected.set()
                return
            cookie = struct.unpack(">I", data[off:off + 4])[0]
            off += 4
            if len(data) - off > 2:
                self.connect_error = RakNetError("сервер требует security (libcat public key) — не поддерживается")
                self.connected.set()
                return
        mtu = struct.unpack(">H", data[off:off + 2])[0]
        chosen = min(self.mtu, mtu - 28)
        chosen = max(chosen, 576)
        body = bytearray()
        body += MAGIC
        if cookie is not None:
            body += struct.pack(">IB", cookie, 0)
        body += _addr_encode(self._resolved_ip, self.port)
        body += struct.pack(">H", chosen)
        body += struct.pack(">Q", self.guid)
        self._send_raw(bytes([ID_OPEN_CONNECTION_REQUEST_2]) + bytes(body))
        self.mtu = chosen
        self._hs_stage = f"OR2 отправлен (cookie={'да' if cookie is not None else 'нет'}, mtu={chosen}) -> ждём OR2_reply"

    def _handle_reply2(self, data: bytes):
        # id + magic + serverID(8) + addr + mtu(2) + security(1)
        # отправляем ConnectionRequest: [0x09][guid u64 BE][time u64 BE][security=0]
        body = struct.pack(">BQQB", ID_CONNECTION_REQUEST, self.guid, _now_ms(), 0)
        frame = Frame(body, RELIABILITY_RELIABLE)
        self._queue_frame_obj(frame)
        self._hs_stage = "ConnectionRequest отправлен -> ждём Accepted"

    def _handle_cas(self, data: bytes):
        off = 1
        _addr, off = _addr_decode(data, off)
        if off + 2 <= len(data):
            off += 2  # short 0
        stop = len(data) - 16
        for _ in range(SYSTEM_ADDRESS_COUNT):
            if off >= stop:
                break
            _a, off = _addr_decode(data, off)
        if off + 16 <= len(data):
            _t1, off = struct.unpack(">Q", data[off:off + 8])[0], off + 8
            off += 8  # sendPongTime
        # отвечаем NewIncomingConnection: [0x13][addr сервера][20 addrs][pingTime u64][pongTime u64]
        body = bytearray([ID_NEW_INCOMING_CONNECTION])
        body += _addr_encode(self._resolved_ip, self.port)
        for _ in range(SYSTEM_ADDRESS_COUNT):
            body += _ZERO_ADDR
        now = _now_ms()
        body += struct.pack(">QQ", now, now)
        frame = Frame(bytes(body), RELIABILITY_RELIABLE)
        self._queue_frame_obj(frame)
        # и сразу connected ping (сервер ждёт активности)
        ping = Frame(struct.pack(">BQ", ID_CONNECTED_PING, _now_ms()), RELIABILITY_UNRELIABLE)
        self._queue_frame_obj(ping)
        self._flush_datagram()
        self._hs_stage = "connected"
        self.connected.set()

    # --------------------------------------------------- datagrams/frames
    def _handle_datagram(self, data: bytes):
        seq, off = _read_u24le(data, 1)
        if seq in self._seen_seqs:
            self._pending_acks.add(seq)  # повтор — всё равно ACK
            return
        self._seen_seqs.add(seq)
        if len(self._seen_seqs) > 8192:
            for s in list(self._seen_seqs)[:2048]:
                self._seen_seqs.discard(s)

        # детект пропусков -> NAK
        if self._last_recv_seq is not None and self._seq_gt(seq, self._last_recv_seq):
            diff = (seq - self._last_recv_seq) & 0xFFFFFF
            if 1 < diff < 1000:
                missing = [(self._last_recv_seq + i) & 0xFFFFFF for i in range(1, diff)]
                self._send_ack(FLAG_NAK, missing)
        self._last_recv_seq = seq if (self._last_recv_seq is None or self._seq_gt(seq, self._last_recv_seq)) else self._last_recv_seq
        self._pending_acks.add(seq)

        while off < len(data):
            frame, off = _frame_decode(data, off)
            self._process_frame(frame)

    @staticmethod
    def _seq_gt(a: int, b: int) -> bool:
        diff = (a - b) & 0xFFFFFF
        return 0 < diff < 0x800000

    def _process_frame(self, frame: Frame):
        # дедупликация reliable
        if frame.reliability in (2, 3, 4) and frame.message_index is not None:
            if frame.message_index in self._seen_messages:
                return
            self._seen_messages[frame.message_index] = None
            if len(self._seen_messages) > 16384:
                for k in list(self._seen_messages.keys())[:4096]:
                    self._seen_messages.pop(k, None)

        if frame.split_count is not None:
            split_id = frame.split_id
            full = self._collect_split(frame)
            if full is None:
                return
            frame = Frame(full, frame.reliability, frame.order_channel)
            frame.order_index = self._split_order_index.pop(split_id, None)

        if frame.reliability in (1, 3, 4) and frame.order_index is not None:
            self._ordered_deliver(frame)
        else:
            if frame.reliability in (1, 3, 4):
                log.debug("ordered-фрейм без order_index (rel=%s, %d байт) — доставляю напрямую",
                          frame.reliability, len(frame.payload))
            self._deliver(frame)

    def _collect_split(self, frame: Frame) -> bytes | None:
        entry = self._split_parts.get(frame.split_id)
        if entry is None:
            entry = {"count": frame.split_count, "parts": {}, "time": time.monotonic()}
            self._split_parts[frame.split_id] = entry
            self._split_order_index[frame.split_id] = frame.order_index
        elif self._split_order_index.get(frame.split_id) is None and frame.order_index is not None:
            self._split_order_index[frame.split_id] = frame.order_index
        if frame.split_index in entry["parts"]:
            return None
        entry["parts"][frame.split_index] = frame.payload
        if len(entry["parts"]) == entry["count"]:
            self._split_parts.pop(frame.split_id, None)
            data = b"".join(entry["parts"][i] for i in range(entry["count"]))
            return data
        # чистим протухшие
        now = time.monotonic()
        for k in [k for k, v in self._split_parts.items() if now - v["time"] > SPLIT_EXPIRE]:
            self._split_parts.pop(k, None)
            self._split_order_index.pop(k, None)
        return None

    def _ordered_deliver(self, frame: Frame):
        ch = frame.order_channel
        if ch != 0:
            self._deliver(frame)
            return
        if frame.order_index == self._expected_order:
            self._expected_order = (self._expected_order + 1) & 0xFFFFFF
            self._deliver(frame)
            while self._expected_order in self._ordered_buffer:
                nxt = self._ordered_buffer.pop(self._expected_order)
                self._expected_order = (self._expected_order + 1) & 0xFFFFFF
                self._deliver(nxt)
        elif self._u24_gt(frame.order_index, self._expected_order):
            self._ordered_buffer.setdefault(frame.order_index, frame)
        # иначе — дубликат/старый: дроп

    @staticmethod
    def _u24_gt(a: int, b: int) -> bool:
        return (0 < ((a - b) & 0xFFFFFF) < 0x800000)

    def _deliver(self, frame: Frame):
        payload = frame.payload
        if not payload:
            return
        first = payload[0]
        if first == ID_CONNECTED_PING:
            ts = struct.unpack(">Q", payload[1:9])[0]
            self.send_raknet_message(struct.pack(">BQQ", ID_CONNECTED_PONG, ts, _now_ms()),
                                     RELIABILITY_UNRELIABLE)
            return
        if first == ID_CONNECTED_PONG:
            ts = struct.unpack(">Q", payload[1:9])[0]
            sent = self._pings.pop(ts, None)
            if sent is not None:
                self.rtt_ms = int(time.monotonic() * 1000 - ts) & 0x7FFFFFFF
                if self.rtt_ms > 10000:
                    self.rtt_ms = 10000
                if self.on_rtt:
                    try:
                        self.on_rtt(self.rtt_ms)
                    except Exception:
                        pass
            return
        if first == ID_DISCONNECTION_NOTIFICATION:
            self._close("сервер отключился (RakNet)")
            return
        if first == ID_CONNECTION_REQUEST_ACCEPTED:
            self._handle_cas(payload)
            return
        if first == ID_INCOMPATIBLE_PROTOCOL:
            self.connect_error = VersionIncompatible("сервер: несовместимая версия RakNet")
            self.connected.set()
            return
        if first == 0xFE:
            if self.on_user_frame:
                data = payload[1:]
                if self.crypto:
                    try:
                        data = self.crypto.decrypt(data)
                    except ValueError as e:
                        log.warning("ошибка расшифровки батча: %s", e)
                        self._close(f"ошибка расшифровки: {e}")
                        return
                asyncio.get_running_loop().create_task(self._safe_on_frame(data))

    async def _safe_on_frame(self, batch_data: bytes):
        try:
            await self.on_user_frame(batch_data)
        except Exception as e:
            if type(e).__name__ == "SessionEnded":
                log.info("сессия закрыта: %s", e)
                self._close(str(e))
            else:
                log.exception("ошибка обработки батча: %s", e)
                self._close(f"ошибка обработки пакета: {e}")

    # ----------------------------------------------------------- sending
    def _queue_frame(self, payload: bytes, reliability: int):
        frame = Frame(payload, reliability)
        self._queue_frame_obj(frame)

    def _queue_frame_obj(self, frame: Frame):
        max_body = self.mtu - 4 - 20  # запас на максимальный заголовок фрейма
        if len(frame.payload) > max_body:
            # split: фрагменты как RELIABLE_ORDERED, у всех один orderIndex (как в RakLib)
            self._split_id = (self._split_id + 1) & 0xFFFF
            order_index = self._order_index
            self._order_index = (self._order_index + 1) & 0xFFFFFF
            count = (len(frame.payload) + max_body - 1) // max_body
            for idx in range(count):
                frag = Frame(frame.payload[idx * max_body:(idx + 1) * max_body],
                             frame.reliability, frame.order_channel)
                frag.split_count = count
                frag.split_id = self._split_id
                frag.split_index = idx
                frag.order_index = order_index
                self._enqueue_reliable(frag)
        else:
            if frame.reliability in (2, 3, 4):
                if frame.order_index is None and frame.reliability in (1, 3, 4):
                    frame.order_index = self._order_index
                    self._order_index = (self._order_index + 1) & 0xFFFFFF
                self._enqueue_reliable(frame)
            else:
                self._out_frames.append((_frame_encode(frame), None))
        self._flush_datagram()

    def _enqueue_reliable(self, frame: Frame):
        frame.message_index = self._message_index
        self._message_index = (self._message_index + 1) & 0xFFFFFF
        raw = _frame_encode(frame)
        self._reliable_unacked[frame.message_index] = (raw, time.monotonic(), 0)
        self._out_frames.append((raw, frame.message_index))

    def _flush_datagram(self):
        if not self._out_frames or self.transport is None:
            return
        budget = self.mtu - 4
        frames = self._out_frames
        self._out_frames = []
        cur: list[bytes] = []
        cur_idx: list[int] = []
        cur_len = 0

        def ship():
            nonlocal cur, cur_idx, cur_len
            if not cur:
                return
            seq = self._send_seq & 0xFFFFFF
            self._send_seq = (self._send_seq + 1) & 0xFFFFFF
            self._send_raw(b"\x84" + _u24le(seq) + b"".join(cur))
            if cur_idx:
                self._datagram_frames[seq] = cur_idx
                if len(self._datagram_frames) > 8192:
                    for k in list(self._datagram_frames.keys())[:2048]:
                        self._datagram_frames.pop(k, None)
            cur = []
            cur_idx = []
            cur_len = 0

        for raw, msg_idx in frames:
            if cur_len + len(raw) > budget and cur:
                ship()
            cur.append(raw)
            cur_len += len(raw)
            if msg_idx is not None:
                cur_idx.append(msg_idx)
        ship()

    # ----------------------------------------------------------- ACK/NAK
    def _handle_ack(self, data: bytes):
        """ACK подтверждает НОМЕРА ДАТАГРАММ (не фреймов)."""
        count = struct.unpack(">H", data[1:3])[0]
        off = 3
        seqs: list[int] = []
        for _ in range(count):
            t = data[off]; off += 1
            if t == 1:
                seq, off = _read_u24le(data, off)
                seqs.append(seq)
            elif t == 0:
                lo, off = _read_u24le(data, off)
                hi, off = _read_u24le(data, off)
                seqs.extend(range(lo, hi + 1))
        for seq in seqs:
            for msg_idx in self._datagram_frames.pop(seq, []):
                self._reliable_unacked.pop(msg_idx, None)

    def _handle_nak(self, data: bytes):
        """NAK просит переслать датаграммы с этими номерами."""
        count = struct.unpack(">H", data[1:3])[0]
        off = 3
        seqs: list[int] = []
        for _ in range(count):
            t = data[off]; off += 1
            if t == 1:
                seq, off = _read_u24le(data, off)
                seqs.append(seq)
            elif t == 0:
                lo, off = _read_u24le(data, off)
                hi, off = _read_u24le(data, off)
                seqs.extend(range(lo, hi + 1))
        for seq in seqs:
            for msg_idx in self._datagram_frames.get(seq, []):
                entry = self._reliable_unacked.get(msg_idx)
                if entry:
                    raw, _, tries = entry
                    if tries < MAX_TRIES:
                        self._reliable_unacked[msg_idx] = (raw, time.monotonic(), tries + 1)
                        self._out_frames.append((raw, msg_idx))
        self._flush_datagram()

    def _send_ack(self, flag: int, seqs: list[int]):
        if not seqs or self.transport is None:
            return
        seqs = sorted(set(s & 0xFFFFFF for s in seqs))
        records = bytearray()
        count = 0
        start = prev = seqs[0]
        for s in seqs[1:]:
            if s == prev + 1:
                prev = s
                continue
            if start == prev:
                records += b"\x01" + _u24le(start)
            else:
                records += b"\x00" + _u24le(start) + _u24le(prev)
            count += 1
            start = prev = s
        if start == prev:
            records += b"\x01" + _u24le(start)
        else:
            records += b"\x00" + _u24le(start) + _u24le(prev)
        count += 1
        self._send_raw(bytes([flag]) + struct.pack(">H", count) + bytes(records))

    async def _ack_flush_loop(self):
        while not self.closed:
            await asyncio.sleep(0.05)
            if self._pending_acks:
                seqs = list(self._pending_acks)
                self._pending_acks.clear()
                self._send_ack(FLAG_ACK, seqs)

    async def _resend_loop(self):
        while not self.closed:
            await asyncio.sleep(0.4)
            now = time.monotonic()
            resend: list[tuple[bytes, int]] = []
            drop = None
            for idx, (raw, sent, tries) in list(self._reliable_unacked.items()):
                if now - sent >= RESEND_INTERVAL:
                    if tries >= MAX_TRIES:
                        drop = idx
                        continue
                    resend.append((raw, idx))
                    self._reliable_unacked[idx] = (raw, now, tries + 1)
            if drop is not None:
                self._reliable_unacked.pop(drop, None)
                self._close("сервер не подтверждает пакеты (таймаут)")
                return
            if resend:
                for raw, msg_idx in resend:
                    self._out_frames.append((raw, msg_idx))
                self._flush_datagram()

    async def _ping_loop(self):
        while not self.closed and not self.connected.is_set():
            await asyncio.sleep(0.2)
        while not self.closed:
            await asyncio.sleep(5.0)
            ts = _now_ms()
            self._pings[ts] = True
            if len(self._pings) > 8:
                for k in list(self._pings.keys())[:-8]:
                    self._pings.pop(k, None)
            self.send_raknet_message(struct.pack(">BQ", ID_CONNECTED_PING, ts), RELIABILITY_UNRELIABLE)


# ----------------------------------------------------------------------------
# Отдельная утилита: пинг MOTD (для определения версии сервера)
# ----------------------------------------------------------------------------

def _uvarint_raw(buf: bytes, off: int):
    result = 0
    shift = 0
    while True:
        b = buf[off]
        off += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, off
        shift += 7


async def ping_motd(host: str, port: int, timeout: float = 3.0):
    """Чистая реализация unconnected ping -> pong (MOTD)."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()

    class Probe(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport
            body = struct.pack(">Q", _now_ms()) + MAGIC + struct.pack(">Q", 12345)
            transport.sendto(bytes([0x01]) + body)

        def datagram_received(self, data, addr):
            if data and data[0] in (0x03, 0x1C) and not fut.done():
                try:
                    off = 1 + 8 + 8 + 16  # id + time + serverId + magic
                    # старый RakLib: u16 BE длина; новый: uvarint
                    n_be = struct.unpack(">H", data[off:off + 2])[0]
                    if data[off + 2:off + 6] == b"MCPE":
                        name = data[off + 2:off + 2 + n_be].decode("utf-8", errors="replace")
                    else:
                        n, off2 = _uvarint_raw(data, off)
                        name = data[off2:off2 + n].decode("utf-8", errors="replace")
                    fut.set_result(name)
                except Exception:
                    fut.set_result("")

        def error_received(self, exc):
            pass

    transport, _ = await loop.create_datagram_endpoint(Probe, remote_addr=(host, port))
    try:
        return await asyncio.wait_for(fut, timeout)
    except asyncio.TimeoutError:
        return None
    finally:
        transport.close()


def parse_motd(name: str):
    """'MCPE;<motd>;<protocol>;<version>;<online>;<max>;..."""
    if not name:
        return None
    parts = name.split(";")
    if len(parts) < 6 or parts[0] != "MCPE":
        return None
    try:
        return {
            "motd": parts[1],
            "protocol": int(parts[2]),
            "version": parts[3],
            "online": int(parts[4]),
            "max": int(parts[5]),
        }
    except (ValueError, IndexError):
        return None
