"""KV6 voxel model loader (Ken Silverman's format, used by the AoS client).

Models are loaded at runtime from the user's own Ace of Spades install
(``C:\\Ace of Spades\\kv6``); none are shipped with this repo.
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from pathlib import Path

import numpy as np

SOLID = 0x01000000
TEAM = 0x02000000     # black voxels: replaced by team colour at render time
TINT = 0x04000000     # multiplied by the instance colour (block.kv6)

DEFAULT_DIRS = [
    r"C:\Ace of Spades\kv6",
    r"C:\Program Files (x86)\Ace of Spades\kv6",
    r"C:\Program Files\Ace of Spades\kv6",
]


@dataclass(slots=True)
class KV6:
    name: str
    size: tuple[int, int, int]           # x, y, z voxels
    pivot: tuple[float, float, float]
    grid: np.ndarray                     # (z, y, x) uint32: 0 | SOLID|flags|RGB


def load_kv6(path: str | Path, tint_all: bool = False) -> KV6:
    b = Path(path).read_bytes()
    if b[:4] != b"Kvxl":
        raise ValueError(f"{path}: not a KV6 file")
    xs, ys, zs = struct.unpack_from("<3i", b, 4)
    px, py, pz = struct.unpack_from("<3f", b, 16)
    n = struct.unpack_from("<i", b, 28)[0]
    vox = np.frombuffer(b, dtype=np.dtype([("b", "u1"), ("g", "u1"), ("r", "u1"), ("a", "u1"),
                                            ("z", "<u2"), ("vis", "u1"), ("dir", "u1")]),
                        count=n, offset=32)
    off = 32 + 8 * n
    xlen = np.frombuffer(b, dtype="<i4", count=xs, offset=off)
    ylen = np.frombuffer(b, dtype="<u2", count=xs * ys, offset=off + 4 * xs).reshape(xs, ys)
    grid = np.zeros((zs, ys, xs), dtype=np.uint32)
    i = 0
    for x in range(xs):
        for y in range(ys):
            for _ in range(int(ylen[x, y])):
                v = vox[i]
                i += 1
                z = int(v["z"])
                if z >= zs:
                    continue
                rgb = (int(v["r"]) << 16) | (int(v["g"]) << 8) | int(v["b"])
                flag = SOLID
                if tint_all:
                    flag |= TINT
                elif rgb == 0:
                    flag |= TEAM
                grid[z, y, x] = flag | rgb
    assert i == int(xlen.sum()) == n, f"{path}: voxel count mismatch"
    return KV6(Path(path).stem, (xs, ys, zs), (px, py, pz), grid)


def find_model_dir(explicit: str | Path | None = None) -> Path | None:
    cands = [explicit] if explicit else []
    if os.environ.get("AOS_KV6_DIR"):
        cands.append(os.environ["AOS_KV6_DIR"])
    cands += DEFAULT_DIRS
    for c in cands:
        if c and (Path(c) / "playertorso.kv6").is_file():
            return Path(c)
    return None
