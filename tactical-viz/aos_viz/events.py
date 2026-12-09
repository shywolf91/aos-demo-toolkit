"""One pass over a demo that extracts what the visualisations need.

Positions come from WorldUpdate (decimated to ``pose_hz``), kills from
KillAction (positioned at the last known pose of killer and victim), block
changes from BlockAction/BlockLine, and intel events from the CTF packets.

Block *ownership* is tracked per voxel: a block placed in this demo remembers
the team that placed it. Destroying a block placed by your own team is flagged
``own`` -- a griefing *candidate* (it is also what legitimate rebuilding looks
like), not proof.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Callable

import numpy as np

from aos_demo import packets as P
from aos_demo.reader import Demo
from aos_demo.state import new_state
from aos_demo.vxl import H, W, cube_line

from .topdown import render_topdown

POSE_COLS = ("t", "pid", "team", "x", "y", "z", "epoch")


@dataclass(slots=True)
class Epoch:
    """One map in the demo (a demo can contain several map rotations)."""
    index: int                  # 1-based
    t_start: float
    t_end: float = 0.0
    start_img: np.ndarray | None = None   # top-down render when the map finished loading
    end_img: np.ndarray | None = None     # top-down render of the map's final state


@dataclass(slots=True)
class Kill:
    t: float
    epoch: int
    killer: int
    victim: int
    killer_name: str
    victim_name: str
    ktype: int
    killer_team: int
    victim_team: int
    kx: float
    ky: float
    kz: float
    vx: float
    vy: float
    vz: float
    killer_speed: float          # smoothed horizontal speed, blocks/s
    killer_weapon: int

    @property
    def distance(self) -> float:
        if np.isnan(self.kx):
            return float("nan")
        return float(np.sqrt((self.kx - self.vx) ** 2 + (self.ky - self.vy) ** 2 + (self.kz - self.vz) ** 2))


@dataclass(slots=True)
class IntelEvent:
    t: float
    epoch: int
    kind: str          # "pickup" | "drop" | "capture"
    pid: int
    name: str
    team: int          # team of the player
    x: float
    y: float


@dataclass
class Events:
    aos_version: int
    duration: float
    epochs: list[Epoch] = field(default_factory=list)
    poses: np.ndarray = field(default_factory=lambda: np.zeros((0, len(POSE_COLS)), np.float32))
    kills: list[Kill] = field(default_factory=list)
    # one row per voxel: t, epoch, pid, team, kind(0 place/1 destroy), own(0/1), x, y, z
    blocks: np.ndarray = field(default_factory=lambda: np.zeros((0, 9), np.float64))
    block_names: list[str] = field(default_factory=list)
    intel: list[IntelEvent] = field(default_factory=list)
    names: dict[int, str] = field(default_factory=dict)       # last name seen per pid

    def pose_cols(self) -> dict[str, np.ndarray]:
        return {c: self.poses[:, i] for i, c in enumerate(POSE_COLS)}

    def epoch_by_index(self, index: int) -> Epoch:
        for e in self.epochs:
            if e.index == index:
                return e
        raise LookupError(f"no map #{index} (demo has {len(self.epochs)})")

    def busiest_epoch(self) -> Epoch:
        """The map with the most position samples (ties: the earliest)."""
        if not self.epochs:
            raise LookupError("demo contains no map")
        if len(self.poses) == 0:
            return self.epochs[0]
        counts = np.bincount(self.poses[:, 6].astype(int), minlength=len(self.epochs) + 2)
        return max(self.epochs, key=lambda e: (counts[e.index], -e.index))


def block_cells(action: int, x: int, y: int, z: int) -> list[tuple[int, int, int]]:
    """Cells a BlockAction destroys (action 0 builds the single cell)."""
    if action in (0, 1):
        return [(x, y, z)]
    if action == 2:
        return [(x, y, z - 1), (x, y, z), (x, y, z + 1)]
    if action == 3:
        return [(x + i, y + j, z + k) for i in (-1, 0, 1) for j in (-1, 0, 1) for k in (-1, 0, 1)]
    return []


def collect(demo: Demo, t0: float | None = None, t1: float | None = None, pose_hz: float = 10.0,
            progress: Callable[[int, int], None] | None = None) -> Events:
    """Walk the demo once and return its :class:`Events`.

    ``t0``/``t1`` limit which events are *recorded*; records before ``t0`` are
    still applied so the world state is correct.
    """
    lo = float("-inf") if t0 is None else t0
    hi = float("inf") if t1 is None else t1
    ws = new_state(demo)
    ev = Events(demo.aos_version, demo.duration)
    recs = demo.records
    n = len(recs)

    owner: np.ndarray | None = None
    cur_epoch = 0
    pose_chunks: list[np.ndarray] = []
    pose_buf: list[np.ndarray] = []
    last_kept = float("-inf")
    last = np.full((256, 7), np.nan)       # t, x, y, z, ox, oy, oz per pid (latest pose)
    speed = np.zeros(256)
    block_rows: list[tuple] = []
    gap = 1.0 / max(pose_hz, 0.1)

    def flush() -> None:
        if pose_buf:
            pose_chunks.append(np.concatenate(pose_buf).astype(np.float32))
            pose_buf.clear()

    def close_epoch(t: float) -> None:
        if ev.epochs and ws.map is not None and ev.epochs[-1].end_img is None:
            ev.epochs[-1].t_end = t
            ev.epochs[-1].end_img = render_topdown(ws.map.solid, ws.map.color)

    for i, r in enumerate(recs):
        if r.t > hi:
            break
        d = r.data
        if not d:
            continue
        pid = d[0]
        # a map finishes loading lazily; detect a new epoch before handling this record
        if ws._stream is not None and pid != P.MAP_CHUNK:
            close_epoch(r.t)       # stale map -> its end state (before the new one replaces it)
            ws.finish_map()
        if ws.map_epoch != cur_epoch and ws.map is not None:
            cur_epoch = ws.map_epoch
            ev.epochs.append(Epoch(cur_epoch, r.t, start_img=render_topdown(ws.map.solid, ws.map.color)))
            owner = np.full((W, W, H), -1, dtype=np.int8)
            last[:] = np.nan
            speed[:] = 0
        for pl in ws.players.values():
            ev.names[pl.pid] = pl.name
        rec_in = lo <= r.t <= hi

        if pid == P.WORLD_UPDATE and ws.map is not None:
            rows = P.world_update_slots(d, demo.aos_version)
            if len(rows):
                pids = rows[:, 0].astype(np.int64)
                ok = pids < 256
                rows, pids = rows[ok], pids[ok]
                prev = last[pids, 0:4].copy()
                last[pids, 0] = r.t
                last[pids, 1:7] = rows[:, 1:]
                dt = r.t - prev[:, 0]
                with np.errstate(invalid="ignore", divide="ignore"):
                    inst = np.hypot(rows[:, 1] - prev[:, 1], rows[:, 2] - prev[:, 2]) / dt
                    a = 1.0 - np.exp(-dt / 0.5)
                good = np.isfinite(inst) & (dt > 0.003) & (inst < 40)
                speed[pids[good]] += (a[good] * (inst[good] - speed[pids[good]]))
                if rec_in and r.t - last_kept >= gap:
                    last_kept = r.t
                    keep = []
                    teams = []
                    for j, p in enumerate(pids):
                        pl = ws.players.get(int(p))
                        if pl is not None and pl.alive and pl.team in (0, 1):
                            keep.append(j)
                            teams.append(pl.team)
                    if keep:
                        k = np.asarray(keep)
                        blk = np.empty((len(k), len(POSE_COLS)))
                        blk[:, 0] = r.t
                        blk[:, 1] = pids[k]
                        blk[:, 2] = teams
                        blk[:, 3:6] = rows[k, 1:4]
                        blk[:, 6] = cur_epoch
                        pose_buf.append(blk)
                        if len(pose_buf) >= 2000:
                            flush()
        elif pid == P.KILL_ACTION and rec_in:
            k = P.parse_kill(d)
            if k is not None:
                victim, killer, ktype, _ = k
                suicide = killer == victim or ktype in (4, 5, 6)
                lv = last[victim] if victim < 256 else np.full(7, np.nan)
                lk = last[killer] if (killer < 256 and not suicide) else np.full(7, np.nan)
                vp, kp = ws.players.get(victim), ws.players.get(killer)
                ev.kills.append(Kill(
                    r.t, cur_epoch, killer, victim,
                    kp.name if kp else f"#{killer}", vp.name if vp else f"#{victim}", ktype,
                    kp.team if kp else -1, vp.team if vp else -1,
                    lk[1], lk[2], lk[3], lv[1], lv[2], lv[3],
                    float(speed[killer]) if killer < 256 else 0.0, kp.weapon if kp else -1))
        elif pid in (P.BLOCK_ACTION, P.BLOCK_LINE) and ws.map is not None and owner is not None:
            _block_event(ws, owner, d, pid, r.t, cur_epoch, rec_in, block_rows, ev)
        elif pid in (P.INTEL_PICKUP, P.INTEL_DROP, P.INTEL_CAPTURE) and rec_in and len(d) >= 2:
            who = d[1]
            pl = ws.players.get(who)
            lw = last[who] if who < 256 else np.full(7, np.nan)
            x, y = float(lw[1]), float(lw[2])
            kind = {P.INTEL_PICKUP: "pickup", P.INTEL_DROP: "drop", P.INTEL_CAPTURE: "capture"}[pid]
            if pid == P.INTEL_DROP and len(d) >= 14:
                x, y = struct.unpack_from("<2f", d, 2)
            ev.intel.append(IntelEvent(r.t, cur_epoch, kind, who, pl.name if pl else f"#{who}",
                                       pl.team if pl else -1, x, y))
        ws.apply(r)
        if ws.map is not None:
            ws.map.dirty.clear()
        if progress is not None and i % 20000 == 0:
            progress(i, n)

    if ws._stream is not None:
        ws.finish_map()
        if ws.map is not None and ws.map_epoch != cur_epoch:
            cur_epoch = ws.map_epoch
            ev.epochs.append(Epoch(cur_epoch, recs[-1].t, start_img=render_topdown(ws.map.solid, ws.map.color)))
    close_epoch(min(hi, demo.duration))
    flush()
    if pose_chunks:
        ev.poses = np.concatenate(pose_chunks)
    if block_rows:
        ev.blocks = np.asarray(block_rows, dtype=np.float64)
    return ev


def _block_event(ws, owner: np.ndarray, d: bytes, pid: int, t: float, epoch: int, rec_in: bool,
                 rows: list[tuple], ev: Events) -> None:
    m = ws.map
    if pid == P.BLOCK_ACTION:
        b = P.parse_block_action(d)
        if b is None:
            return
        who, action, x, y, z = b
        if action == 0:
            cells, kind = [(x, y, z)], 0
        else:
            cells, kind = block_cells(action, x, y, z), 1
    else:
        b = P.parse_block_line(d)
        if b is None:
            return
        who, x1, y1, z1, x2, y2, z2 = b
        cells, kind = cube_line(x1, y1, z1, x2, y2, z2), 0
    pl = ws.players.get(who)
    team = pl.team if pl is not None and pl.team in (0, 1) else 2
    name = pl.name if pl else f"#{who}"
    for (cx, cy, cz) in cells:
        if not (0 <= cx < W and 0 <= cy < W and 0 <= cz < H - 1):
            continue
        if kind == 0:
            owner[cx, cy, cz] = team
            if rec_in:
                rows.append((t, epoch, who, team, 0, 0, cx, cy, cz))
                ev.block_names.append(name)
        elif m.solid[cx, cy, cz] and cz < H - 2:
            own = int(owner[cx, cy, cz] == team and team != 2)
            owner[cx, cy, cz] = -1
            if rec_in:
                rows.append((t, epoch, who, team, 1, own, cx, cy, cz))
                ev.block_names.append(name)


def map_spans(demo: Demo) -> list[tuple[float, float]]:
    """(t_start, t_end) of every map in the demo, from its MapStart records.

    Index ``k - 1`` is map ``k`` (1-based), matching :class:`Epoch.index` when every
    map decodes."""
    starts = [r.t for r in demo.records if r.data and r.data[0] == P.MAP_START]
    ends = starts[1:] + [demo.duration]
    return list(zip(starts, ends))


def resolve_span(demo: Demo, map_index: int | None = None, start: float | None = None,
                 end: float | None = None) -> tuple[int, float, float]:
    """Pick a map (default: the longest) and clamp ``start``/``end`` to it.

    Returns ``(map_index, t0, t1)``."""
    spans = map_spans(demo)
    if not spans:
        raise LookupError("demo contains no map")
    if map_index is None:
        map_index = 1 + max(range(len(spans)), key=lambda i: spans[i][1] - spans[i][0])
    if not 1 <= map_index <= len(spans):
        raise LookupError(f"map #{map_index} requested, demo has {len(spans)}")
    s, e = spans[map_index - 1]
    t0 = s if start is None else max(s, start)
    t1 = e if end is None else min(e, end)
    if t1 <= t0:
        raise LookupError(f"empty time range {t0:.1f}..{t1:.1f}s on map #{map_index} ({s:.1f}..{e:.1f}s)")
    return map_index, t0, t1
