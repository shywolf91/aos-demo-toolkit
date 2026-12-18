"""VXL v1 map codec and live voxel map.

Arrays are indexed ``[x, y, z]``; ``z = 0`` is the sky, ``z = 63`` is water.
Colours are stored as ``0x00RRGGBB`` uint32.
"""
from __future__ import annotations

import heapq
import zlib

import numpy as np

W = 512
H = 64
NCOLS = W * W


class VXLDecodeError(ValueError):
    pass


def decode_vxl(raw: bytes) -> tuple[np.ndarray, np.ndarray]:
    """Decode a VXL byte stream into ``(solid, color)`` arrays of shape (512,512,64).

    The span walk is done in Python but only collects indices; all array
    writes are vectorised.
    """
    n = len(raw)
    air_col: list[int] = []      # column index of each air run
    air_lo: list[int] = []
    air_hi: list[int] = []       # exclusive
    c_col: list[int] = []        # colour record: column, z, byte offset
    c_z: list[int] = []
    c_off: list[int] = []
    i = 0
    col = 0
    try:
        for col in range(NCOLS):
            z = 0
            while True:
                nn = raw[i]; s = raw[i + 1]; e = raw[i + 2]
                k = e - s + 1
                if s > z:
                    air_col.append(col); air_lo.append(z); air_hi.append(s)
                if k > 0:
                    c_col.extend([col] * k)
                    c_z.extend(range(s, e + 1))
                    c_off.extend(range(i + 4, i + 4 + 4 * k, 4))
                if nn == 0:
                    i += 4 * (k + 1)
                    break
                zb = (nn - 1) - k
                i += 4 * nn
                m = raw[i + 3]
                if zb > 0:
                    c_col.extend([col] * zb)
                    c_z.extend(range(m - zb, m))
                    c_off.extend(range(i - 4 * zb, i, 4))
                z = m
    except IndexError as exc:
        raise VXLDecodeError(f"VXL stream ended inside column {col}") from exc
    if i != n:
        raise VXLDecodeError(f"VXL decode consumed {i} of {n} bytes")

    # Solid mask: start all-solid, clear air runs with a +1/-1 difference trick.
    diff = np.zeros((NCOLS, H + 1), dtype=np.int16)
    ac = np.asarray(air_col, dtype=np.int64)
    np.add.at(diff, (ac, np.asarray(air_lo, dtype=np.int64)), 1)
    np.add.at(diff, (ac, np.asarray(air_hi, dtype=np.int64)), -1)
    air = np.cumsum(diff[:, :H], axis=1) > 0           # (col, z), col = y*512 + x

    buf = np.frombuffer(raw, dtype=np.uint8)
    off = np.asarray(c_off, dtype=np.int64)
    rgb = (buf[off + 2].astype(np.uint32) << 16) | (buf[off + 1].astype(np.uint32) << 8) | buf[off]
    color_cz = np.zeros((NCOLS, H), dtype=np.uint32)
    color_cz[np.asarray(c_col, dtype=np.int64), np.asarray(c_z, dtype=np.int64)] = rgb

    # col = y*512 + x  ->  reshape to (y, x, z) then swap to (x, y, z)
    solid = np.ascontiguousarray((~air).reshape(W, W, H).transpose(1, 0, 2))
    color = np.ascontiguousarray(color_cz.reshape(W, W, H).transpose(1, 0, 2))
    return solid, color


class MapStream:
    """Accumulates MapChunk payloads; inflates until the zlib stream ends."""

    def __init__(self) -> None:
        self._z = zlib.decompressobj()
        self._parts: list[bytes] = []
        self.done = False
        self.broken = False

    def feed(self, chunk: bytes) -> None:
        if self.done:
            return
        try:
            self._parts.append(self._z.decompress(chunk))
        except zlib.error:
            # recording began mid-transfer: no zlib header, so this map can't be rebuilt; wait for the next MapStart
            self.broken = True
            self.done = True
            return
        if self._z.eof:
            self.done = True

    def data(self) -> bytes:
        if not self.done:
            try:
                self._parts.append(self._z.flush())
            except zlib.error:
                pass
        return b"".join(self._parts)


DEFAULT_BUILD_COLOR = 0x707070
_NEIGH = ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))


class VXLMap:
    """Mutable voxel map with dirty-column tracking for incremental GPU uploads."""

    def __init__(self, solid: np.ndarray, color: np.ndarray) -> None:
        self.solid = solid
        self.color = color
        self.dirty: set[tuple[int, int]] = set()
        self.version = 0  # bumped on whole-map replacement by the owner

    @classmethod
    def from_bytes(cls, raw: bytes) -> VXLMap:
        return cls(*decode_vxl(raw))

    @staticmethod
    def in_bounds(x: int, y: int, z: int) -> bool:
        return 0 <= x < W and 0 <= y < W and 0 <= z < H

    def set_block(self, x: int, y: int, z: int, rgb: int) -> None:
        if not self.in_bounds(x, y, z) or z >= H - 1:
            return
        self.solid[x, y, z] = True
        self.color[x, y, z] = rgb & 0xFFFFFF
        self.dirty.add((x, y))

    def remove_block(self, x: int, y: int, z: int) -> bool:
        if not self.in_bounds(x, y, z) or z >= H - 2:
            return False
        if not self.solid[x, y, z]:
            return False
        self.solid[x, y, z] = False
        self.dirty.add((x, y))
        return True

    def pop_dirty(self) -> set[tuple[int, int]]:
        d, self.dirty = self.dirty, set()
        return d

    # -- floating block removal (approximation of pyspades check_node) -------
    def drop_floating(self, x: int, y: int, z: int, limit: int = 60000) -> int:
        """After removing (x,y,z), delete any neighbouring solid chunk that no
        longer connects to the ground (z >= 62). Returns the number removed."""
        removed = 0
        checked: set[tuple[int, int, int]] = set()
        for dx, dy, dz in _NEIGH:
            sx, sy, sz = x + dx, y + dy, z + dz
            if (sx, sy, sz) in checked or not self.in_bounds(sx, sy, sz):
                continue
            if not self.solid[sx, sy, sz]:
                continue
            comp = self._floating_component(sx, sy, sz, limit)
            if comp is None:
                continue
            checked.update(comp)
            for (cx, cy, cz) in comp:
                self.solid[cx, cy, cz] = False
                self.dirty.add((cx, cy))
            removed += len(comp)
        return removed

    def _floating_component(self, x: int, y: int, z: int, limit: int):
        """Greedy (downward-first) search for ground. Returns the visited set
        if the component is floating, else None."""
        solid = self.solid
        seen = {(x, y, z)}
        heap = [(-z, x, y, z)]
        while heap:
            _, cx, cy, cz = heapq.heappop(heap)
            if cz >= H - 2:
                return None
            for dx, dy, dz in _NEIGH:
                nx, ny, nz = cx + dx, cy + dy, cz + dz
                if not (0 <= nx < W and 0 <= ny < W and 0 <= nz < H):
                    continue
                key = (nx, ny, nz)
                if key in seen or not solid[nx, ny, nz]:
                    continue
                seen.add(key)
                heapq.heappush(heap, (-nz, nx, ny, nz))
            if len(seen) > limit:
                return None  # too big to be debris; assume attached
        return seen


CUBE_ARRAY_LENGTH = 64
_CUBE_NO_STEP = 0x3FFFFFFF // W


def cube_line(x1: int, y1: int, z1: int, x2: int, y2: int, z2: int) -> list[tuple[int, int, int]]:
    """Cells a BlockLine builds: a port of pyspades ``world_c.cpp::cube_line``.

    That is Voxlap's fixed-point (1024 per cell) 6-connected walk, which the
    server and the 0.75 client both run. Its quirks are reproduced on purpose:
    ties step z first, then y over x; the walk stops at the endpoint, after
    ``CUBE_ARRAY_LENGTH`` (64) cells (a longer line loses its endpoint), or
    when the next step would leave x/y in [0, 512) or z in [0, 64).
    """
    ddx, ddy, ddz = x2 - x1, y2 - y1, z2 - z1
    sx = -1 if ddx < 0 else 1
    sy = -1 if ddy < 0 else 1
    sz = -1 if ddz < 0 else 1
    ax, ay, az = abs(ddx), abs(ddy), abs(ddz)

    def inc(major: int, minor: int) -> int:
        # C: abs(major_signed * 1024 / minor_signed), int division truncating to 0
        return major * 1024 // minor if minor else _CUBE_NO_STEP

    if ax >= ay and ax >= az:
        dxi, dyi, dzi = 1024, inc(ax, ay), inc(ax, az)
        dx = 512
        dy, dz = dyi // 2, dzi // 2
    elif ay >= az:
        dxi, dyi, dzi = inc(ay, ax), 1024, inc(ay, az)
        dy = 512
        dx, dz = dxi // 2, dzi // 2
    else:
        dxi, dyi, dzi = inc(az, ax), inc(az, ay), 1024
        dz = 512
        dx, dy = dxi // 2, dyi // 2
    if sx >= 0:
        dx = dxi - dx
    if sy >= 0:
        dy = dyi - dy
    if sz >= 0:
        dz = dzi - dz

    x, y, z = x1, y1, z1
    pts: list[tuple[int, int, int]] = []
    while True:
        pts.append((x, y, z))
        if len(pts) >= CUBE_ARRAY_LENGTH or (x, y, z) == (x2, y2, z2):
            return pts
        if dz <= dx and dz <= dy:
            z += sz
            if not 0 <= z < H:
                return pts
            dz += dzi
        elif dx < dy:
            x += sx
            if not 0 <= x < W:
                return pts
            dx += dxi
        else:
            y += sy
            if not 0 <= y < W:
                return pts
            dy += dyi


def line_of_sight(solid: np.ndarray, a, b) -> bool:
    """True if the segment a -> b (AoS coords) passes through no solid voxel.

    Amanatides-Woo DDA over ``solid[x, y, z]``; leaving the map counts as clear
    sky (x/y) or blocked (below z = 63)."""
    ax, ay, az = (float(v) for v in a)
    bx, by, bz = (float(v) for v in b)
    dx, dy, dz = bx - ax, by - ay, bz - az
    x, y, z = int(np.floor(ax)), int(np.floor(ay)), int(np.floor(az))
    ex, ey, ez = int(np.floor(bx)), int(np.floor(by)), int(np.floor(bz))
    sx = 1 if dx > 0 else -1
    sy = 1 if dy > 0 else -1
    sz = 1 if dz > 0 else -1
    inf = float("inf")
    tdx = abs(1.0 / dx) if dx else inf
    tdy = abs(1.0 / dy) if dy else inf
    tdz = abs(1.0 / dz) if dz else inf
    tmx = ((x + (sx > 0)) - ax) / dx if dx else inf
    tmy = ((y + (sy > 0)) - ay) / dy if dy else inf
    tmz = ((z + (sz > 0)) - az) / dz if dz else inf
    for _ in range(abs(ex - x) + abs(ey - y) + abs(ez - z) + 1):
        if (x, y, z) == (ex, ey, ez):
            return True
        if 0 <= x < W and 0 <= y < W and 0 <= z < H:
            if solid[x, y, z]:
                return False
        elif z >= H:
            return False
        if tmx < tmy and tmx < tmz:
            x += sx; tmx += tdx
        elif tmy < tmz:
            y += sy; tmy += tdy
        else:
            z += sz; tmz += tdz
    return True
