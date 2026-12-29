# -*- coding: utf-8 -*-
"""
protocol_core.py — примитивы сетевого протокола Minecraft Bedrock (протокол 686 / 1.20.80).

Форматы сверены с исходниками PocketMine-MP 5.11.0 + BedrockProtocol 30.0.0+bedrock-1.20.80
и RakLib (https://github.com/pmmp) — то, с чем реально работает Bedrock-экосистема.

Ключевые факты (важно при отладке):
  * Login/RequestNetworkSettings: protocol = int32 LE
  * NetworkSettings: threshold u16 LE, algorithm u16 LE (0=zlib, 255=none), bool, u8, f32 LE
  * Batch (0xFE поверх RakNet): [байт типа компрессии 0x00=zlib / 0xFF=нет][deflate raw] ->
      внутри: повторяется [uvarint длина][тело пакета]. Байт 0xFE добавляется УЖЕ ПОСЛЕ шифрования.
  * Шифрование (fakeGCM, эпоха 1.20.80): key = sha256(salt + ECDH_secp384r1_secret48BE),
    AES-256-CTR с НЕПРЕРЫВНЫМ keystream на каждое направление, IV = key[:12] + b"\\x00\\x00\\x00\\x02",
    каждый пакет = payload + sha256(LE_i64(counter) + payload + key)[:8] (counter — свой на направление).
  * Порядок доставки (ordered) применяется к РЕАССЕМБЛИРОВАННЫМ фреймам, а не к фрагментам.
"""
from __future__ import annotations

import base64
import hashlib
import json
import random
import struct
import uuid
import zlib

# ----------------------------------------------------------------------------
# ВАРИНТЫ / СТРОКИ (формат Bedrock)
# ----------------------------------------------------------------------------

def write_uvarint(value: int) -> bytes:
    out = bytearray()
    v = value & 0xFFFFFFFFFFFFFFFF
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def read_uvarint(buf: bytes, off: int):
    result = 0
    shift = 0
    while True:
        if off >= len(buf):
            raise ValueError("uvarint: конец буфера")
        b = buf[off]
        off += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, off
        shift += 7
        if shift > 63:
            raise ValueError("uvarint: слишком длинный")


def write_varint(value: int) -> bytes:
    """signed varint (zigzag, 32 бита)"""
    v = value & 0xFFFFFFFF
    if v & 0x80000000:
        v -= 0x100000000
    return write_uvarint(((v << 1) ^ (v >> 31)) & 0xFFFFFFFF)


def read_varint(buf: bytes, off: int):
    raw, off = read_uvarint(buf, off)
    value = (raw >> 1) ^ -(raw & 1)
    return value, off


def write_varlong(value: int) -> bytes:
    """signed varlong (zigzag, 64 бита)"""
    v = (value << 1) ^ (value >> 63) if value < 0 else value << 1
    return write_uvarint(v & 0xFFFFFFFFFFFFFFFF)


def read_varlong(buf: bytes, off: int):
    raw, off = read_uvarint(buf, off)
    if raw & (1 << 63):
        raw -= 1 << 64
    value = (raw >> 1) ^ -(raw & 1)
    return value, off


def write_string(s: str) -> bytes:
    data = s.encode("utf-8")
    return write_uvarint(len(data)) + data


def read_string(buf: bytes, off: int):
    n, off = read_uvarint(buf, off)
    if off + n > len(buf):
        raise ValueError("string: конец буфера")
    return buf[off:off + n].decode("utf-8", errors="replace"), off + n


# ----------------------------------------------------------------------------
# ID ПАКЕТОВ (протокол 686)
# ----------------------------------------------------------------------------

def skip_header(payload: bytes) -> int:
    """Bedrock-пакет начинается с uvarint-заголовка (pid | subclient-биты).
    Возвращает смещение на payload. pid = header & 0x3FF."""
    _, off = read_uvarint(payload, 0)
    return off


PKT_LOGIN = 0x01
PKT_PLAY_STATUS = 0x02
PKT_SERVER_TO_CLIENT_HANDSHAKE = 0x03
PKT_CLIENT_TO_SERVER_HANDSHAKE = 0x04
PKT_DISCONNECT = 0x05
PKT_RESOURCE_PACKS_INFO = 0x06
PKT_RESOURCE_PACK_STACK = 0x07
PKT_RESOURCE_PACK_CLIENT_RESPONSE = 0x08
PKT_TEXT = 0x09
PKT_START_GAME = 0x0B
PKT_ADD_PLAYER = 0x0C
PKT_REMOVE_ACTOR = 0x0E
PKT_MOVE_ACTOR_ABSOLUTE = 0x12
PKT_MOVE_PLAYER = 0x13
PKT_SET_ACTOR_DATA = 0x27      # 39
PKT_ANIMATE = 0x2C             # 44
PKT_REQUEST_CHUNK_RADIUS = 0x45  # 69
PKT_COMMAND_REQUEST = 0x4D       # 77
PKT_MODAL_FORM_REQUEST = 0x64    # 100
PKT_MODAL_FORM_RESPONSE = 0x65   # 101
PKT_MOVE_ACTOR_DELTA = 0x6F      # 111
PKT_SET_LOCAL_PLAYER_AS_INITIALIZED = 0x71  # 113
PKT_NETWORK_STACK_LATENCY = 0x73            # 115
PKT_NETWORK_SETTINGS = 0x8F                 # 143
PKT_PLAYER_AUTH_INPUT = 0x90                # 144
PKT_REQUEST_NETWORK_SETTINGS = 0xC1         # 193

# PlayerAuthInputFlags (битовые индексы из BedrockProtocol)
INPUT_FLAG_ASCEND = 1 << 0
INPUT_FLAG_DESCEND = 1 << 1
INPUT_FLAG_JUMP_DOWN = 1 << 3
INPUT_FLAG_SPRINT_DOWN = 1 << 4
INPUT_FLAG_JUMPING = 1 << 6
INPUT_FLAG_SNEAKING = 1 << 8
INPUT_FLAG_SNEAK_DOWN = 1 << 9
INPUT_FLAG_UP = 1 << 10
INPUT_FLAG_WANT_UP = 1 << 16
INPUT_FLAG_WANT_DOWN = 1 << 17
INPUT_FLAG_SPRINTING = 1 << 20
INPUT_FLAG_START_SPRINTING = 1 << 25
INPUT_FLAG_STOP_SPRINTING = 1 << 26
INPUT_FLAG_START_SNEAKING = 1 << 27
INPUT_FLAG_STOP_SNEAKING = 1 << 28
INPUT_FLAG_START_JUMPING = 1 << 31
INPUT_FLAG_HANDLED_TELEPORT = 1 << 37
INPUT_FLAG_MISSED_SWING = 1 << 39

ANIMATE_SWING_ARM = 1

ACTOR_FLAG_SNEAKING = 1
ACTOR_FLAG_SPRINTING = 3

PLAY_STATUS_LOGIN_SUCCESS = 0
PLAY_STATUS_LOGIN_FAILED_CLIENT = 1
PLAY_STATUS_LOGIN_FAILED_SERVER = 2
PLAY_STATUS_PLAYER_SPAWN = 3

PACK_RESPONSE_REFUSED = 1
PACK_RESPONSE_SEND_PACKS = 2
PACK_RESPONSE_HAVE_ALL_PACKS = 3
PACK_RESPONSE_COMPLETED = 4

COMPRESSION_ZLIB = 0
COMPRESSION_NONE = 255


# ----------------------------------------------------------------------------
# ЭНКОДЕРЫ КЛИЕНТСКИХ ПАКЕТОВ
# ----------------------------------------------------------------------------

def pkt_header(pid: int) -> bytes:
    """Заголовок пакета Bedrock: uvarint(NETWORK_ID | subclient-биты). У клиента sub-биты = 0."""
    return write_uvarint(pid)


def pkt_request_network_settings(protocol: int) -> bytes:
    # getInt() в PMMP = int32 BIG-endian
    return pkt_header(PKT_REQUEST_NETWORK_SETTINGS) + struct.pack(">i", protocol)


def pkt_client_to_server_handshake() -> bytes:
    return pkt_header(PKT_CLIENT_TO_SERVER_HANDSHAKE)


def pkt_resource_pack_client_response(status: int) -> bytes:
    # PMMP: putByte(status) + putLShort(count=0)  -> u8 + u16 LE
    return pkt_header(PKT_RESOURCE_PACK_CLIENT_RESPONSE) + bytes([status]) + struct.pack("<H", 0)


def pkt_set_local_player_as_initialized(actor_runtime_id: int) -> bytes:
    return pkt_header(PKT_SET_LOCAL_PLAYER_AS_INITIALIZED) + write_uvarint(actor_runtime_id)


def pkt_request_chunk_radius(radius: int, max_radius: int | None = None) -> bytes:
    out = pkt_header(PKT_REQUEST_CHUNK_RADIUS) + write_varint(radius)
    if max_radius is None:
        max_radius = radius
    out += bytes([max_radius & 0xFF])
    return out


def pkt_modal_form_response(form_id: int, response_json: str | None, cancel_reason: int | None = None) -> bytes:
    # formId uvarint; optional string; optional u8  (optional = 0x01 + значение / 0x00)
    out = bytearray(pkt_header(PKT_MODAL_FORM_RESPONSE))
    out += write_uvarint(form_id)
    if response_json is None:
        out += b"\x00"
    else:
        out += b"\x01" + write_string(response_json)
    if cancel_reason is None:
        out += b"\x00"
    else:
        out += b"\x01" + bytes([cancel_reason & 0xFF])
    return bytes(out)


def pkt_network_stack_latency_response(timestamp: int) -> bytes:
    # эхо: timestamp i64 LE + needResponse=false
    return pkt_header(PKT_NETWORK_STACK_LATENCY) + struct.pack("<q", timestamp) + b"\x00"


def pkt_text_chat(message: str, source_name: str = "") -> bytes:
    """TextPacket (0x09) TYPE_CHAT (1) — отправка сообщения в чат от игрока."""
    return (pkt_header(PKT_TEXT)
            + bytes([0x01, 0x00])
            + write_string(source_name)
            + write_string(message)
            + write_string("")   # xboxUserId
            + write_string(""))  # platformChatId


def _pack_mc_uuid(u: uuid.UUID) -> bytes:
    b = u.bytes
    return b[:8][::-1] + b[8:][::-1]


def pkt_command_request(command: str) -> bytes:
    """CommandRequestPacket (0x4D) — выполнение /команды от игрока."""
    if not command.startswith("/"):
        command = "/" + command
    out = bytearray(pkt_header(PKT_COMMAND_REQUEST))
    out += write_string(command)
    out += write_uvarint(0)                # CommandOriginData::ORIGIN_PLAYER
    out += _pack_mc_uuid(uuid.uuid4())     # uuid
    out += write_string("")                # requestId
    out += b"\x00"                         # isInternal = False
    out += write_varint(0)                 # version
    return bytes(out)


def pkt_animate(action: int, actor_runtime_id: int) -> bytes:
    return pkt_header(PKT_ANIMATE) + write_varint(action) + write_uvarint(actor_runtime_id)


def pkt_player_auth_input(pos: tuple[float, float, float], pitch: float, yaw: float,
                          head_yaw: float, move_vec_x: float, move_vec_z: float,
                          tick: int, delta: tuple[float, float, float] = (0.0, 0.0, 0.0),
                          input_flags: int = 0) -> bytes:
    """
    PlayerAuthInputPacket (0x90) — основной пакет движения в Bedrock 1.20.x.
    pos передаётся в координатах ГЛАЗ (feet_y + 1.62).
    """
    out = bytearray(pkt_header(PKT_PLAYER_AUTH_INPUT))
    out += struct.pack("<fffff", pitch, yaw, pos[0], pos[1], pos[2])
    out += struct.pack("<fff", move_vec_x, move_vec_z, head_yaw)
    out += write_uvarint(input_flags)
    out += write_uvarint(2)   # InputMode::TOUCH (мобильное устройство)
    out += write_uvarint(0)   # PlayMode::NORMAL
    out += write_uvarint(0)   # InteractionMode::TOUCH
    out += write_uvarint(tick)
    out += struct.pack("<fff", delta[0], delta[1], delta[2])
    out += struct.pack("<ff", move_vec_x, move_vec_z)  # analogMoveVecX/Z
    return bytes(out)


# ----------------------------------------------------------------------------
# ДЕКОДЕРЫ СЕРВЕРНЫХ ПАКЕТОВ (только то, что реально нужно боту)
# ----------------------------------------------------------------------------

def decode_play_status(payload: bytes) -> int:
    off = skip_header(payload)
    return struct.unpack(">i", payload[off:off + 4])[0]  # getInt = BE


def decode_network_settings(payload: bytes):
    # threshold u16 LE, algorithm u16 LE, enableClientThrottling bool, threshold u8, scalar f32 LE
    off = skip_header(payload)
    threshold, algorithm = struct.unpack("<HH", payload[off:off + 4])
    return threshold, algorithm


def decode_disconnect(payload: bytes):
    reason, off = read_varint(payload, skip_header(payload))
    hide = payload[off] != 0
    off += 1
    message = None
    if not hide and off < len(payload):
        try:
            message, off = read_string(payload, off)
        except ValueError:
            message = None
    return reason, message


def decode_server_to_client_handshake(payload: bytes) -> str:
    jwt, _ = read_string(payload, skip_header(payload))
    return jwt


def decode_modal_form_request(payload: bytes):
    form_id, off = read_uvarint(payload, skip_header(payload))
    data, _ = read_string(payload, off)
    return form_id, data


def decode_network_stack_latency(payload: bytes):
    off = skip_header(payload)
    ts = struct.unpack("<q", payload[off:off + 8])[0]
    return ts


def decode_start_game_head(payload: bytes):
    """StartGame: actorUniqueId (signed varlong zigzag) + actorRuntimeId (unsigned uvarint)."""
    uid, off = read_varlong(payload, skip_header(payload))
    runtime_id, off = read_uvarint(payload, off)
    return uid, runtime_id


def decode_start_game_pos(payload: bytes):
    """StartGame: (uid, runtime_id, (x, y, z), pitch, yaw). Позиция в координатах глаз."""
    uid, off = read_varlong(payload, skip_header(payload))
    runtime_id, off = read_uvarint(payload, off)
    _gamemode, off = read_varint(payload, off)
    x, y, z, pitch, yaw = struct.unpack("<fffff", payload[off:off + 20])
    return uid, runtime_id, (x, y, z), pitch, yaw


def decode_add_player(payload: bytes):
    """AddPlayer (0x0C): (username, runtime_id, (x, y, z), pitch, yaw, head_yaw). Позиция НОГ."""
    off = skip_header(payload) + 16  # uuid
    username, off = read_string(payload, off)
    runtime_id, off = read_uvarint(payload, off)
    _platform_chat_id, off = read_string(payload, off)
    x, y, z = struct.unpack("<fff", payload[off:off + 12])
    off += 12
    pitch = yaw = head_yaw = 0.0
    if off + 24 <= len(payload):
        off += 12  # motion Vector3
        pitch, yaw, head_yaw = struct.unpack("<fff", payload[off:off + 12])
    return username, runtime_id, (x, y, z), pitch, yaw, head_yaw


def decode_remove_actor(payload: bytes) -> int:
    """RemoveActor (0x0E): actorUniqueId."""
    uid, _ = read_varlong(payload, skip_header(payload))
    return uid


def decode_move_player(payload: bytes):
    """MovePlayer (0x13): (runtime_id, (x, y, z), pitch, yaw, head_yaw, mode, on_ground). Позиция ГЛАЗ."""
    off = skip_header(payload)
    runtime_id, off = read_uvarint(payload, off)
    x, y, z, pitch, yaw, head_yaw = struct.unpack("<ffffff", payload[off:off + 24])
    off += 24
    mode = payload[off]
    on_ground = (payload[off + 1] != 0) if off + 1 < len(payload) else True
    return runtime_id, (x, y, z), pitch, yaw, head_yaw, mode, on_ground


def decode_move_actor_absolute(payload: bytes):
    """MoveActorAbsolute (0x12): (runtime_id, flags, (x, y, z), pitch, yaw, head_yaw).
    ВНИМАНИЕ: для игроков (Human) сервер шлёт y = feet + 1.621 (позиция ГЛАЗ)!"""
    off = skip_header(payload)
    runtime_id, off = read_uvarint(payload, off)
    flags = payload[off]
    off += 1
    x, y, z = struct.unpack("<fff", payload[off:off + 12])
    off += 12
    pitch = yaw = head_yaw = 0.0
    if off + 3 <= len(payload):
        k = 360.0 / 256.0
        pitch = payload[off] * k
        yaw = payload[off + 1] * k
        head_yaw = payload[off + 2] * k
    return runtime_id, flags, (x, y, z), pitch, yaw, head_yaw


def decode_move_actor_delta(payload: bytes):
    """MoveActorDelta (0x6F): (runtime_id, flags, updates_dict). Для игроков y — позиция ГЛАЗ."""
    off = skip_header(payload)
    runtime_id, off = read_uvarint(payload, off)
    flags = struct.unpack("<H", payload[off:off + 2])[0]
    off += 2
    upd: dict[str, float] = {}
    for bit, name in ((0x01, "x"), (0x02, "y"), (0x04, "z")):
        if flags & bit:
            upd[name] = struct.unpack("<f", payload[off:off + 4])[0]
            off += 4
    k = 360.0 / 256.0
    for bit, name in ((0x08, "pitch"), (0x10, "yaw"), (0x20, "head_yaw")):
        if flags & bit:
            upd[name] = payload[off] * k
            off += 1
    return runtime_id, flags, upd


def decode_animate(payload: bytes):
    """Animate (0x2C): (action, runtime_id)."""
    action, off = read_varint(payload, skip_header(payload))
    runtime_id, _ = read_uvarint(payload, off)
    return action, runtime_id


def decode_set_actor_data_flags(payload: bytes):
    """SetActorData (0x27): возвращает (runtime_id, flags_int | None) из ключа 0 (EntityMetadataProperties::FLAGS)."""
    off = skip_header(payload)
    runtime_id, off = read_uvarint(payload, off)
    count, off = read_uvarint(payload, off)
    for _ in range(count):
        key, off = read_uvarint(payload, off)
        mtype, off = read_uvarint(payload, off)
        if mtype == 7:  # Long (signed varlong)
            val, off = read_varlong(payload, off)
            if key == 0:
                return runtime_id, val
        elif mtype == 0:  # Byte
            off += 1
        elif mtype == 1:  # Short
            off += 2
        elif mtype == 2:  # Int
            _, off = read_varint(payload, off)
        elif mtype == 3:  # Float
            off += 4
        elif mtype == 4:  # String
            _, off = read_string(payload, off)
        elif mtype == 6:  # BlockPos
            _, off = read_varint(payload, off)
            _, off = read_varint(payload, off)
            _, off = read_varint(payload, off)
        elif mtype == 8:  # Vec3
            off += 12
        else:
            # NBT (5) или неизвестный тип — FLAGS (key=0) всегда идёт первым
            break
    return runtime_id, None


def decode_text_full(payload: bytes) -> tuple[str, str | None]:
    """Text (0x09): возвращает (source_name, message)."""
    try:
        off = skip_header(payload)
        ttype = payload[off]; off += 1
        off += 1  # needsTranslation
        if ttype in (1, 7, 8):  # CHAT, WHISPER, ANNOUNCEMENT: sourceName + message
            src, off = read_string(payload, off)
            msg, off = read_string(payload, off)
            return src, msg
        elif ttype in (0, 3, 4, 5, 6):
            msg, off = read_string(payload, off)
            return "", msg
        elif ttype == 2:  # TRANSLATION: message + params
            msg, off = read_string(payload, off)
            return "", msg
    except (ValueError, IndexError):
        return "", None
    return "", None


def decode_text_message(payload: bytes) -> str | None:
    """Text (0x09): [u8 type][bool needsTranslation] ... пытаемся вытащить текст сообщения."""
    _, msg = decode_text_full(payload)
    return msg


# ----------------------------------------------------------------------------
# BATCH (0xFE): компрессия + фрейминг
# ----------------------------------------------------------------------------

def frames_encode(packets: list[bytes]) -> bytes:
    out = bytearray()
    for p in packets:
        out += write_uvarint(len(p))
        out += p
    return bytes(out)


def frames_decode(data: bytes) -> list[bytes]:
    packets = []
    off = 0
    while off < len(data):
        n, off = read_uvarint(data, off)
        if off + n > len(data):
            raise ValueError("batch: обрыв кадра")
        packets.append(data[off:off + n])
        off += n
    return packets


def batch_encode(packets: list[bytes], threshold: int) -> bytes:
    """Батч ДЛЯ ОТПРАВКИ после NetworkSettings. threshold: 0=никогда, 1=всегда, N=если >= N."""
    raw = frames_encode(packets)
    compress = (threshold == 1) or (threshold > 1 and len(raw) >= threshold)
    if compress:
        co = zlib.compressobj(6, zlib.DEFLATED, -15)
        return b"\x00" + co.compress(raw) + co.flush()
    return b"\xff" + raw


def batch_encode_raw(packets: list[bytes]) -> bytes:
    """Батч ДО NetworkSettings: без байта компрессии, без сжатия."""
    return frames_encode(packets)


def batch_decode(payload: bytes, compression_enabled: bool) -> list[bytes]:
    if not compression_enabled:
        return frames_decode(payload)
    flag = payload[0]
    data = payload[1:]
    if flag == COMPRESSION_NONE:
        return frames_decode(data)
    if flag == COMPRESSION_ZLIB:
        return frames_decode(zlib.decompress(data, wbits=-15))
    raise ValueError(f"batch: неизвестный тип компрессии {flag}")


# ----------------------------------------------------------------------------
# КРИПТОГРАФИЯ: ES384 JWT + ECDH + fakeGCM (AES-256-CTR + checksum)
# ----------------------------------------------------------------------------

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils


def b64url_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _compact_json(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def make_client_key():
    """Клиентская пара ключей P-384 (secp384r1) — самоподписанный 'оффлайн-аккаунт'."""
    priv = ec.generate_private_key(ec.SECP384R1())
    return priv


def pub_der_b64(priv) -> str:
    pub = priv.public_key()
    der = pub.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(der).decode("ascii")


def jwt_es384_encode(header: dict, payload: dict, priv) -> str:
    h = b64url_nopad(_compact_json(header).encode())
    p = b64url_nopad(_compact_json(payload).encode())
    signing_input = f"{h}.{p}".encode()
    der_sig = priv.sign(signing_input, ec.ECDSA(hashes.SHA384()))
    r, s = asym_utils.decode_dss_signature(der_sig)
    sig = r.to_bytes(48, "big") + s.to_bytes(48, "big")
    return f"{h}.{p}.{b64url_nopad(sig)}"


def jwt_decode(jwt: str):
    h64, p64, _ = jwt.split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)
    header = json.loads(base64.urlsafe_b64decode(pad(h64)))
    payload = json.loads(base64.urlsafe_b64decode(pad(p64)))
    return header, payload


def load_pub_from_b64_der(b64der: str):
    return serialization.load_der_public_key(base64.b64decode(b64der))


def derive_encryption_key(client_priv, handshake_jwt: str) -> bytes:
    """
    key = sha256(salt + sharedSecret48BE).digest()
    salt — из payload handshake-JWT, публичный ключ сервера — из header.x5u.
    """
    header, payload = jwt_decode(handshake_jwt)
    server_pub = load_pub_from_b64_der(header["x5u"])
    salt = base64.b64decode(payload["salt"])
    shared = client_priv.exchange(ec.ECDH(), server_pub)  # 48 байт big-endian
    return hashlib.sha256(salt + shared).digest()


class FakeGCM:
    """
    Шифр сессии эпохи 1.20.80 ('fakeGCM'):
      AES-256-CTR, НЕПРЕРЫВНЫЙ keystream на каждое направление,
      IV = key[:12] || 00 00 00 02,
      каждый пакет: ciphertext = CTR(payload + checksum),
      checksum = sha256(LE_i64(counter) + payload + key)[:8], counter — свой на направление.
    """

    def __init__(self, key: bytes):
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        self.key = key
        iv = key[:12] + b"\x00\x00\x00\x02"
        self._enc = Cipher(algorithms.AES(key), modes.CTR(iv)).encryptor()
        self._dec = Cipher(algorithms.AES(key), modes.CTR(iv)).decryptor()
        self.send_counter = 0
        self.recv_counter = 0

    def _checksum(self, counter: int, payload: bytes) -> bytes:
        return hashlib.sha256(struct.pack("<q", counter) + payload + self.key).digest()[:8]

    def encrypt(self, payload: bytes) -> bytes:
        data = payload + self._checksum(self.send_counter, payload)
        self.send_counter += 1
        return self._enc.update(data)

    def decrypt(self, ciphertext: bytes) -> bytes:
        if len(ciphertext) < 9:
            raise ValueError("шифротекст слишком короткий")
        data = self._dec.update(ciphertext)
        payload, chk = data[:-8], data[-8:]
        expected = self._checksum(self.recv_counter, payload)
        self.recv_counter += 1
        if expected != chk:
            raise ValueError(f"некорректная checksum пакета #{self.recv_counter - 1}")
        return payload


# ----------------------------------------------------------------------------
# ЛОГИН: цепочка JWT + clientData (ровно 42 поля, как ждёт сервер)
# ----------------------------------------------------------------------------

def _skin_64x64(seed: str) -> bytes:
    """Детерминированный цветной скин 64x64 RGBA (полностью непрозрачный)."""
    rnd = random.Random(seed.encode())
    px = bytearray(64 * 64 * 4)
    for ry in range(0, 64, 4):
        for rx in range(0, 64, 4):
            r, g, b = rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)
            for y in range(ry, ry + 4):
                for x in range(rx, rx + 4):
                    i = (y * 64 + x) * 4
                    px[i] = r
                    px[i + 1] = g
                    px[i + 2] = b
                    px[i + 3] = 255
    return bytes(px)


_VALID_SKIN_SIZES = {(64, 32), (64, 64), (128, 64), (128, 128)}


def load_skin_for_nick(nick: str, skins_dir: str = "skins") -> tuple[bytes, int, int, str]:
    """Загружает PNG-скин из папки skins/:
      1) сначала ищет skins/<ник>.png (без учёта регистра),
      2) иначе выбирает стабильный PNG из папки skins/ по хэшу ника,
      3) если папка пустая — возвращает дефолтный 64x64 скин.
    Имя файла вида *_slim.png включает тонкие руки (Alex)."""
    import os
    try:
        from PIL import Image
    except ImportError:
        return _skin_64x64(nick), 64, 64, "wide"

    base_dir = skins_dir
    if not os.path.isabs(base_dir):
        base_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), base_dir)
    if not os.path.isdir(base_dir):
        return _skin_64x64(nick), 64, 64, "wide"

    pngs = sorted(f for f in os.listdir(base_dir) if f.lower().endswith(".png"))
    if not pngs:
        return _skin_64x64(nick), 64, 64, "wide"

    nlow = nick.lower()
    chosen = next(
        (f for f in pngs if os.path.splitext(f)[0].lower() in (nlow, f"{nlow}_slim")),
        None,
    )
    if chosen is None:
        idx = int(hashlib.sha256(nick.encode()).hexdigest()[:8], 16) % len(pngs)
        chosen = pngs[idx]

    path = os.path.join(base_dir, chosen)
    try:
        with Image.open(path) as img:
            rgba = img.convert("RGBA")
            if rgba.size not in _VALID_SKIN_SIZES:
                rgba = rgba.resize((64, 64), Image.Resampling.NEAREST)
            w, h = rgba.size
            arm = "slim" if os.path.splitext(chosen)[0].lower().endswith("_slim") else "wide"
            return rgba.tobytes(), w, h, arm
    except Exception:
        return _skin_64x64(nick), 64, 64, "wide"


SKIN_RESOURCE_PATCH = base64.b64encode(
    b'{"geometry":{"default":"geometry.humanoid.custom"}}'
).decode("ascii")


_ANDROID_MODELS = (
    "Samsung SM-S918B", "Samsung SM-A546B", "Samsung SM-G991B", "Samsung SM-A346B",
    "Xiaomi 2211133G", "Xiaomi 23049PCD8G", "Xiaomi M2102J20SG", "Xiaomi 2201116SG",
    "Google Pixel 7", "Google Pixel 8", "OnePlus CPH2449", "OnePlus NE2213",
    "Realme RMX3686", "Realme RMX3363", "HONOR PGT-N19", "OPPO CPH2451",
    "Motorola edge 40", "HUAWEI NOH-NX9", "vivo V2250", "Nothing A065",
)
_IOS_MODELS = (
    "iPhone13,2", "iPhone13,4", "iPhone14,2", "iPhone14,5",
    "iPhone15,2", "iPhone15,4", "iPhone16,1", "iPad13,4", "iPad14,1",
)
_WIN_MODELS = (
    "ASUS ROG STRIX", "MSI MS-7C91", "LENOVO Legion", "HP Pavilion",
    "Acer Nitro", "Gigabyte B550M", "Dell XPS 15", "ASRock B650M",
)
_LANG_CODES = ("ru_RU", "ru_RU", "ru_RU", "en_US", "uk_UA")


def _unique_device_profile(nick: str, default_os: int = 1) -> dict:
    """Генерирует стабильный, но уникальный для каждого ника профиль мобильного устройства (Android / iOS)."""
    rnd = random.Random(hashlib.sha256(("profile:" + nick).encode()).digest())
    # Только мобильные устройства: ~75% Android, ~25% iOS (Touch)
    if rnd.random() < 0.75:
        dos = 1  # Android
        model = rnd.choice(_ANDROID_MODELS)
        ui_profile = rnd.choice((0, 1))
        gui_scale = rnd.choice((-1, 0))
    else:
        dos = 2  # iOS
        model = rnd.choice(_IOS_MODELS)
        ui_profile = 0
        gui_scale = 0
    return {
        "os": dos,
        "model": model,
        "input_mode": 2,  # Touch
        "ui_profile": ui_profile,
        "gui_scale": gui_scale,
        "lang": rnd.choice(_LANG_CODES),
    }


def build_client_data(nick: str, server_address: str, game_version: str, device_os: int = 1) -> dict:
    """
    Ровно те поля (названия и типы!), которые ждёт BedrockProtocol 30.0.0 ClientData:
    JsonMapper на сервере строгий: лишнее/отсутствующее/неверный тип => отказ логина.
    Каждый бот получает уникальные идентификаторы, модель устройства, ОС, язык и скин.
    """
    ns = uuid.NAMESPACE_URL
    rid = int(hashlib.sha256(("rid:" + nick).encode()).hexdigest()[:15], 16)
    prof = _unique_device_profile(nick, device_os)
    skin_bytes, skin_w, skin_h, arm_size = load_skin_for_nick(nick)
    skin_uuid = str(uuid.uuid5(ns, "skin:" + nick))
    playfab_id = hashlib.sha256(("playfab:" + nick).encode()).hexdigest()[:16].upper()
    return {
        "AnimatedImageData": [],
        "ArmSize": arm_size,
        "CapeData": "",
        "CapeId": "",
        "CapeImageHeight": 0,
        "CapeImageWidth": 0,
        "CapeOnClassicSkin": False,
        "ClientRandomId": rid,
        "CompatibleWithClientSideChunkGen": True,
        "CurrentInputMode": prof["input_mode"],
        "DefaultInputMode": prof["input_mode"],
        "DeviceId": str(uuid.uuid5(ns, "device:" + nick)),
        "DeviceModel": prof["model"],
        "DeviceOS": prof["os"],
        "GameVersion": game_version,
        "GuiScale": prof["gui_scale"],
        "IsEditorMode": False,
        "LanguageCode": prof["lang"],
        "OverrideSkin": False,
        "PersonaPieces": [],
        "PersonaSkin": False,
        "PieceTintColors": [],
        "PlatformOfflineId": str(uuid.uuid5(ns, "offline:" + nick)),
        "PlatformOnlineId": "",
        "PlatformUserId": "",
        "PlayFabId": playfab_id,
        "PremiumSkin": False,
        "SelfSignedId": str(uuid.uuid5(ns, "selfsigned:" + nick)),
        "ServerAddress": server_address,
        "SkinAnimationData": "",
        "SkinColor": "#0",
        "SkinData": base64.b64encode(skin_bytes).decode("ascii"),
        "SkinGeometryData": "",
        "SkinGeometryDataEngineVersion": "",
        "SkinId": f"Custom.{skin_uuid}",
        "SkinImageHeight": skin_h,
        "SkinImageWidth": skin_w,
        "SkinResourcePatch": SKIN_RESOURCE_PATCH,
        "ThirdPartyName": nick,
        "ThirdPartyNameOnly": False,
        "TrustedSkin": False,
        "UIProfile": prof["ui_profile"],
    }


def build_login_connection_request(nick: str, server_address: str, game_version: str,
                                   priv, device_os: int = 1) -> bytes:
    """
    Тело ConnectionRequest пакета Login:
      [i32 LE len][chain json][i32 LE len][clientData JWT] + u64 LE clientRandomId

    chain json = {"chain": [identityJWT]}. Identity JWT самоподписанный (оффлайн-режим сервера):
      payload: XUID/IdentityName/displayName/identityPublicKey + extraData
      (PMMP читает claims['extraData'] -> displayName/identity/XUID,
       identityPublicKey последнего звена используется для ECDH).
    """
    pub_b64 = pub_der_b64(priv)
    now = int(__import__("time").time())
    identity_payload = {
        "iss": "Self",
        "sub": str(uuid.uuid5(uuid.NAMESPACE_URL, "sub:" + nick)),
        "exp": now + 86400,
        "nbf": now - 60,
        "iat": now,
        "jti": str(uuid.uuid5(uuid.NAMESPACE_URL, "jti:" + nick)),
        "XUID": "",
        "IdentityName": nick,
        "displayName": nick,
        "identityPublicKey": pub_b64,
        "extraData": {
            "displayName": nick,
            "identity": str(uuid.uuid5(uuid.NAMESPACE_URL, "identity:" + nick)),  # PMMP требует UUID-строку
            "XUID": "",
            "sandboxId": "RETAIL",
            "titleId": "",
        },
    }
    identity_jwt = jwt_es384_encode({"alg": "ES384", "x5u": pub_b64}, identity_payload, priv)

    client_data = build_client_data(nick, server_address, game_version, device_os)
    client_data_jwt = jwt_es384_encode({"alg": "ES384", "x5u": pub_b64}, client_data, priv)

    chain_json = _compact_json({"chain": [identity_jwt]}).encode()
    cd_jwt_bytes = client_data_jwt.encode()

    out = bytearray()
    out += struct.pack("<i", len(chain_json))
    out += chain_json
    out += struct.pack("<i", len(cd_jwt_bytes))
    out += cd_jwt_bytes
    out += struct.pack("<Q", client_data["ClientRandomId"])
    return bytes(out)


def pkt_login(protocol: int, connection_request: bytes) -> bytes:
    # protocol int32 BE (getInt) + connectionRequest string(uvarint)
    return pkt_header(PKT_LOGIN) + struct.pack(">i", protocol) + write_uvarint(len(connection_request)) + connection_request


# ----------------------------------------------------------------------------
# ЗАПОЛНЕНИЕ ФОРМ (окно пароля)
# ----------------------------------------------------------------------------

def build_form_response_json(form_json: str, password: str) -> str | None:
    """
    Строим JSON ответа на форму так, как это сделал бы настоящий клиент:
      custom_form -> массив значений (label'ы пропускаются),
      modal       -> индекс кнопки (0).
    """
    try:
        form = json.loads(form_json)
    except json.JSONDecodeError:
        return None
    ftype = form.get("type")
    if ftype == "custom_form":
        values = []
        for el in form.get("content", []):
            etype = el.get("type")
            if etype in ("header", "label"):
                continue  # label'ы не попадают в ответ
            if etype == "input":
                values.append(password)
            elif etype == "dropdown":
                values.append(0)
            elif etype == "slider":
                values.append(float(el.get("min", 0)))
            elif etype == "step_slider":
                values.append(0)
            elif etype == "toggle":
                values.append(False)
            else:
                values.append(None)
        return _compact_json(values)
    if ftype == "modal":
        return "0"
    if ftype == "multi_button":
        return "[]"
    return None
