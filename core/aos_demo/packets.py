"""Packet ids and decoders for the S->C packets the tooling needs (0.75)."""
from __future__ import annotations

import struct
from dataclasses import dataclass

import numpy as np

from . import text

POSITION_DATA = 0
ORIENTATION_DATA = 1
WORLD_UPDATE = 2
INPUT_DATA = 3
WEAPON_INPUT = 4
SET_HP = 5
GRENADE = 6
SET_TOOL = 7
SET_COLOR = 8
EXISTING_PLAYER = 9
SHORT_PLAYER_DATA = 10
MOVE_OBJECT = 11
CREATE_PLAYER = 12
BLOCK_ACTION = 13
BLOCK_LINE = 14
STATE_DATA = 15
KILL_ACTION = 16
CHAT_MESSAGE = 17
MAP_START = 18
MAP_CHUNK = 19
PLAYER_LEFT = 20
INTEL_CAPTURE = 23
INTEL_PICKUP = 24
INTEL_DROP = 25
RESTOCK = 26
FOG_COLOR = 27
WEAPON_RELOAD = 28
HANDSHAKE_INIT = 31
VERSION_GET = 33
EXT_INFO = 60

# Sent by the server while a map is still downloading (Piqueserver sends
# HandShakeInit right after the first chunks); they don't end the map.
MAP_TRANSFER_PASSTHROUGH = frozenset({HANDSHAKE_INIT, VERSION_GET, EXT_INFO})

TEAM_SPECTATOR = -1
WEAPONS = {0: "Rifle", 1: "SMG", 2: "Shotgun"}
TOOLS = {0: "Spade", 1: "Block", 2: "Gun", 3: "Grenade"}
KILL_TYPES = {0: "weapon", 1: "headshot", 2: "melee", 3: "grenade", 4: "fall",
              5: "team change", 6: "class change"}


def cstr(b: bytes) -> str:
    """NUL-terminated AoS string: CP-437 glyph variant, or UTF-8 after a \\xff prefix."""
    return text.decode(b)


def bgr(b: int, g: int, r: int) -> int:
    return (r << 16) | (g << 8) | b


_EXISTING = struct.Struct("<BbBBI3B")
_CREATE = struct.Struct("<BBb3f")
_BLOCK_ACTION = struct.Struct("<BB3i")
_BLOCK_LINE = struct.Struct("<B3i3i")
_KILL = struct.Struct("<BBBB")
_SET_HP = struct.Struct("<BB3f")


@dataclass(slots=True)
class ExistingPlayer:
    pid: int
    team: int
    weapon: int
    tool: int
    kills: int
    color: int
    name: str


@dataclass(slots=True)
class CreatePlayer:
    pid: int
    weapon: int
    team: int
    pos: tuple[float, float, float]
    name: str


def parse_existing_player(d: bytes) -> ExistingPlayer | None:
    if len(d) < 1 + _EXISTING.size:
        return None
    pid, team, weapon, tool, kills, b, g, r = _EXISTING.unpack_from(d, 1)
    return ExistingPlayer(pid, team, weapon, tool, kills, bgr(b, g, r), cstr(d[1 + _EXISTING.size:]))


def parse_create_player(d: bytes) -> CreatePlayer | None:
    if len(d) < 1 + _CREATE.size:
        return None
    pid, weapon, team, x, y, z = _CREATE.unpack_from(d, 1)
    return CreatePlayer(pid, weapon, team, (x, y, z), cstr(d[1 + _CREATE.size:]))


def parse_block_action(d: bytes) -> tuple[int, int, int, int, int] | None:
    if len(d) < 1 + _BLOCK_ACTION.size:
        return None
    return _BLOCK_ACTION.unpack_from(d, 1)


def parse_block_line(d: bytes) -> tuple[int, int, int, int, int, int, int] | None:
    if len(d) < 1 + _BLOCK_LINE.size:
        return None
    return _BLOCK_LINE.unpack_from(d, 1)


def parse_kill(d: bytes) -> tuple[int, int, int, int] | None:
    if len(d) < 1 + _KILL.size:
        return None
    return _KILL.unpack_from(d, 1)


def parse_set_hp(d: bytes) -> tuple[int, int, float, float, float] | None:
    if len(d) < 1 + _SET_HP.size:
        return None
    return _SET_HP.unpack_from(d, 1)


def world_update_slots(d: bytes, aos_version: int = 3) -> np.ndarray:
    """Return an (N, 7) float64 array: pid, x, y, z, ox, oy, oz.

    0.75: slot index = player id, all-zero slots are dropped.
    0.76: each entry carries its own player id.
    """
    if aos_version >= 4:
        n = (len(d) - 1) // 25
        if n <= 0:
            return np.zeros((0, 7))
        dt = np.dtype([("pid", "u1"), ("v", "<f4", (6,))])
        a = np.frombuffer(d, dtype=dt, count=n, offset=1)
        out = np.empty((n, 7))
        out[:, 0] = a["pid"]
        out[:, 1:] = a["v"]
        return out
    n = (len(d) - 1) // 24
    if n <= 0:
        return np.zeros((0, 7))
    a = np.frombuffer(d, dtype="<f4", count=n * 6, offset=1).reshape(n, 6).astype(np.float64)
    occ = np.any(a != 0.0, axis=1) & np.all(np.isfinite(a), axis=1)
    pids = np.nonzero(occ)[0]
    out = np.empty((len(pids), 7))
    out[:, 0] = pids
    out[:, 1:] = a[occ]
    return out
