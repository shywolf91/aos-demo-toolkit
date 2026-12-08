"""Player sessions (join -> leave) and interpolated pose tracks."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from . import packets as P
from .reader import Demo


@dataclass(slots=True)
class Session:
    pid: int
    name: str
    team: int
    t_join: float
    t_left: float | None = None   # None = still connected at end of demo
    first_pose: float | None = None
    poses: int = 0

    def describe(self) -> str:
        end = f"{self.t_left:9.1f}" if self.t_left is not None else "      end"
        team = {0: "team1", 1: "team2"}.get(self.team, "spec")
        return f"pid {self.pid:3d}  {self.name:<20s} {team:<5s} join {self.t_join:8.1f}  left {end}  poses {self.poses}"


def list_sessions(demo: Demo) -> list[Session]:
    """Every (pid, name) stint in the demo, in join order.

    A stint ends at PlayerLeft for that pid, or when the pid is announced with
    a different name. Map rotations (re-sent ExistingPlayer) continue a stint.
    """
    sessions: list[Session] = []
    active: dict[int, Session] = {}
    for r in demo.records:
        d = r.data
        if not d:
            continue
        pid = d[0]
        if pid in (P.EXISTING_PLAYER, P.CREATE_PLAYER):
            info = P.parse_existing_player(d) if pid == P.EXISTING_PLAYER else P.parse_create_player(d)
            if info is None:
                continue
            cur = active.get(info.pid)
            if cur is not None and info.name and cur.name != info.name:
                cur.t_left = r.t
                cur = None
            if cur is None:
                cur = Session(info.pid, info.name, info.team, r.t)
                active[info.pid] = cur
                sessions.append(cur)
            cur.team = info.team if info.team != P.TEAM_SPECTATOR or cur.team == P.TEAM_SPECTATOR else cur.team
        elif pid == P.PLAYER_LEFT and len(d) >= 2:
            cur = active.pop(d[1], None)
            if cur is not None:
                cur.t_left = r.t
        elif pid == P.WORLD_UPDATE:
            for row in P.world_update_slots(d, demo.aos_version):
                cur = active.get(int(row[0]))
                if cur is not None:
                    cur.poses += 1
                    if cur.first_pose is None:
                        cur.first_pose = r.t
    return sessions


def find_session(demo: Demo, player: str | int, occurrence: int | None = None,
                 at: float | None = None) -> Session:
    """Resolve a player name or id to a session.

    ``occurrence`` picks the n-th stint (1-based) when the same player/id
    appears more than once; otherwise ``at`` picks the stint connected at that
    demo time; otherwise the first stint."""
    sessions = list_sessions(demo)
    if isinstance(player, int):
        hits = [s for s in sessions if s.pid == player]
        what = f"player id {player}"
    else:
        hits = [s for s in sessions if s.name == player]
        if not hits:
            hits = [s for s in sessions if s.name.lower() == player.lower()]
        if not hits:
            sub = [s for s in sessions if player.lower() in s.name.lower()]
            if len({s.name for s in sub}) == 1:
                hits = sub
            elif sub:
                names = ", ".join(sorted({s.name for s in sub}))
                raise LookupError(f"'{player}' is ambiguous: {names}")
        what = f"player '{player}'"
    if not hits:
        raise LookupError(f"{what} not found in demo")
    if occurrence is None and at is not None:
        live = [s for s in hits if s.t_join <= at and (s.t_left is None or at < s.t_left)]
        if not live:
            raise LookupError(f"{what} is not connected at t={at:.1f}s")
        return live[0]
    occurrence = occurrence or 1
    if not 1 <= occurrence <= len(hits):
        raise LookupError(f"{what} has {len(hits)} session(s); asked for #{occurrence}")
    return hits[occurrence - 1]


@dataclass(slots=True)
class Pose:
    pos: np.ndarray       # (3,) float64, eye position, AoS coords
    ori: np.ndarray       # (3,) unit forward
    stalled: bool = False


class PoseTrack:
    """Sorted WorldUpdate samples for one player, with interpolation."""

    def __init__(self, t: np.ndarray, pos: np.ndarray, ori: np.ndarray) -> None:
        self.t = t
        self.pos = pos
        self.ori = ori
        dts = np.diff(t)
        dts = dts[dts > 0.005]
        self.tick = float(np.median(dts)) if len(dts) else 1 / 30
        self.max_gap = max(3 * self.tick, 0.25)

    def __len__(self) -> int:
        return len(self.t)

    def sample(self, T: float, not_before: float = float("-inf")) -> Pose | None:
        """Pose at time T. Samples older than ``not_before`` (e.g. from before
        a map change) are not used: returns None until a newer sample exists."""
        t = self.t
        if len(t) == 0 or T < t[0]:
            return None
        i = int(np.searchsorted(t, T, side="right")) - 1
        if t[i] < not_before:
            return None
        if i >= len(t) - 1:
            return Pose(self.pos[-1], self.ori[-1], stalled=(T - t[-1]) > self.max_gap)
        ta, tb = t[i], t[i + 1]
        if tb - ta > self.max_gap:
            # do not interpolate across a lag spike / teleport
            return Pose(self.pos[i], self.ori[i], stalled=(T - ta) > self.max_gap)
        a = 0.0 if tb <= ta else (T - ta) / (tb - ta)
        pa, pb = self.pos[i], self.pos[i + 1]
        if np.sum((pb - pa) ** 2) > 25.0:   # > 5 blocks in one tick: respawn/teleport
            return Pose(pa if a < 1 else pb, self.ori[i])
        return Pose(pa + (pb - pa) * a, slerp(self.ori[i], self.ori[i + 1], a))


def slerp(a: np.ndarray, b: np.ndarray, u: float) -> np.ndarray:
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    if na < 1e-9:
        return b / nb if nb > 1e-9 else np.array([1.0, 0.0, 0.0])
    if nb < 1e-9:
        return a / na
    a, b = a / na, b / nb
    dot = float(np.clip(np.dot(a, b), -1.0, 1.0))
    if dot > 0.9995 or dot < -0.9995:      # nearly parallel or antiparallel: nlerp
        v = a + (b - a) * u
        n = np.linalg.norm(v)
        return v / n if n > 1e-9 else a
    th = np.arccos(dot)
    s = np.sin(th)
    return (np.sin((1 - u) * th) * a + np.sin(u * th) * b) / s


def build_tracks(demo: Demo, t0: float, t1: float, pad: float = 2.0) -> dict[int, PoseTrack]:
    """Pose tracks for every player id over [t0 - pad, t1 + pad]."""
    acc: dict[int, list[np.ndarray]] = {}
    times: dict[int, list[float]] = {}
    lo, hi = t0 - pad, t1 + pad
    for r in demo.records:
        if r.t < lo or not r.data or r.data[0] != P.WORLD_UPDATE:
            continue
        if r.t > hi:
            break
        for row in P.world_update_slots(r.data, demo.aos_version):
            pid = int(row[0])
            acc.setdefault(pid, []).append(row[1:])
            times.setdefault(pid, []).append(r.t)
    tracks = {}
    for pid, rows in acc.items():
        t = np.asarray(times[pid])
        a = np.asarray(rows)
        order = np.argsort(t, kind="stable")
        tracks[pid] = PoseTrack(t[order], a[order, :3], a[order, 3:])
    return tracks
