"""Build small synthetic demos with the writer (no hand-edited bytes)."""
from __future__ import annotations

import struct
import zlib

from aos_demo import text as aos_text
from aos_demo.reader import Demo, Record


def flat_vxl(ground_z: int = 60, rgb: int = 0x40A040) -> bytes:
    """Every column: air above ground_z, one coloured top voxel, solid below."""
    r, g, b = (rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255
    col = bytes([0, ground_z, ground_z, 0, b, g, r, 0x7F])
    return col * (512 * 512)


def rec(t: float, data: bytes) -> Record:
    return Record(float(struct.unpack("<f", struct.pack("<f", t))[0]), data)


def map_records(t: float, raw: bytes) -> list[Record]:
    comp = zlib.compress(raw, 9)
    out = [rec(t, bytes([18]) + struct.pack("<I", len(raw)))]
    for i in range(0, len(comp), 8192):
        out.append(rec(t, bytes([19]) + comp[i:i + 8192]))
    return out


def create_player(t: float, pid: int, team: int, pos, name: str) -> Record:
    return rec(t, bytes([12]) + struct.pack("<BBb3f", pid, 0, team, *pos) + aos_text.encode(name) + b"\0")


def world_update(t: float, slots: dict[int, tuple]) -> Record:
    n = max(slots) + 1
    body = b"".join(struct.pack("<6f", *slots.get(i, (0.0,) * 6)) for i in range(n))
    return rec(t, bytes([2]) + body)


def player_left(t: float, pid: int) -> Record:
    return rec(t, bytes([20, pid]))


def kill_action(t: float, victim: int, killer: int, ktype: int = 0, respawn: int = 5) -> Record:
    return rec(t, bytes([16]) + struct.pack("<BBBB", victim, killer, ktype, respawn))


def block_action(t: float, who: int, action: int, x: int, y: int, z: int) -> Record:
    return rec(t, bytes([13]) + struct.pack("<BB3i", who, action, x, y, z))


def weapon_input(t: float, pid: int, keys: int) -> Record:
    return rec(t, bytes([4, pid, keys]))


def state_data(t: float, own: int = 31) -> Record:
    d = bytes([15, own]) + bytes([0xFF, 0xE8, 0x80, 0x96, 0, 0, 0, 0, 0x96])
    d += b"Blue".ljust(10, b"\0") + b"Green".ljust(10, b"\0") + bytes([0]) + bytes(52)
    return rec(t, d)


def simple_demo() -> Demo:
    """Two players; 'Alice' (pid 1) walks +x for 2 s then leaves at t=3."""
    d = Demo(1, 3)
    d.records += map_records(0.1, flat_vxl())
    d.records.append(state_data(0.2))
    d.records.append(create_player(0.5, 1, 0, (100.5, 100.5, 57.75), "Alice"))
    d.records.append(create_player(0.5, 2, 1, (110.5, 100.5, 57.75), "Bob"))
    for k in range(61):
        t = 0.5 + k / 30
        d.records.append(world_update(t, {
            1: (100.5 + k * 0.1, 100.5, 57.75, 1.0, 0.0, 0.0),
            2: (110.5, 100.5, 57.75, -1.0, 0.0, 0.0),
        }))
    d.records.append(player_left(3.0, 1))
    d.records.append(world_update(3.1, {2: (110.5, 100.5, 57.75, -1.0, 0.0, 0.0)}))
    return d
