"""Kill-window aim trajectories (XGuardian-style) for aim-assist forensics.

Follows Zhang, Sun & Qian, "XGuardian" (USENIX Security '26): sample each
killer's pitch/yaw over a fixed window around every elimination, and describe
the trajectory with velocity, acceleration and change of direction. Kills are
the anchor because a cheater cannot fake them, while shots can be spammed.

AoS demos carry more than the paper's CS2 input, so every tick also gets:

* the aim error to the victim's head and to the nearest live enemy,
* whether the eye -> head ray is blocked in the *live* map (block edits
  included), for wallhack / pre-aim signals,
* distance, crouch, fire button, time since join / map start.

Timing: demo timestamps are *arrival* times. ENet batching gives sub-ms
bursts that would turn into huge fake angular velocities, so derivatives use
a reconstructed server clock (one WorldUpdate = one server tick, real gaps
kept as whole ticks), never raw arrival deltas. Windows that contain a stall,
a map change, a disconnect or a teleport are kept but marked ``clean=False``.

Caveats measured on real captures (docs/sample-captures.md): WeaponInput fire
can arrive *after* the KillAction, so ``is_fire`` cannot time the shot; and
the player table groups by session (a name is not an identity: default names
and rejoins collide), so one person who reconnects appears as several rows.

These numbers rank kills for human review; they never justify a ban alone.
"""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from aos_demo import packets as P
from aos_demo.reader import Demo
from aos_demo.state import new_state

SCHEMA_VERSION = 2

AIM_KILL_TYPES = (0, 1)          # weapon, headshot (melee/grenade/fall are not aim)
PRE_S = 1.0                      # paper: 64 + 32 ticks at 64 Hz = 1.0 s + 0.5 s
POST_S = 0.5
LEAD_TICKS = 3                   # extra ticks before the window so derivatives exist

# Heuristic flag thresholds (degrees / seconds). Tune on labelled data.
SNAP_DEG = 30.0                  # one-tick view step counted as a snap
LOCK_DEG = 3.0                   # aim error to the victim's head counted as on-target
TRACK_DEG = 5.0                  # looser "following the target" cone
SNAP_LOOKBACK_S = 0.5
OCCLUDED_LOCK_MIN_S = 0.2
OCCLUDED_TRACK_MIN_DEG = 5.0      # the hidden victim must actually move across the view
PREAIM_MIN_DIST = 8.0
PREAIM_MIN_HIDDEN_S = 0.2
PREAIM_MIN_MOVE_DEG = 5.0
DUP_KILL_S = 1.0          # repeat KillAction for the same victim inside this is dropped
TELEPORT_BLOCKS = 5.0

TICK_COLUMNS = [
    "schema", "window", "killer_pid", "killer", "session", "victim_pid", "victim",
    "t", "s", "tick", "t_rel", "is_fire", "is_kill",
    "yaw", "pitch", "vx", "vy", "ax", "ay", "dir_change", "omega", "step_deg",
    "aim_err_victim", "victim_occluded", "victim_dist", "victim_seen", "victim_alive",
    "victim_bearing_step",
    "aim_err_nearest", "nearest_pid", "nearest_occluded",
    "crouch", "t_since_join", "t_since_map", "tick_hz",
]

WINDOW_COLUMNS = [
    "schema", "window", "t_kill", "killer_pid", "killer", "session", "victim_pid", "victim",
    "kill_type", "headshot", "weapon", "dist_at_kill", "n_ticks", "clean", "reason",
    "aim_err_at_kill", "max_step_pre", "peak_omega_pre", "mean_omega_pre",
    "max_omega_post", "lock_ticks", "snap_then_lock", "occluded_lock_s", "occluded_track_deg",
    "preaim_err_at_los", "preaim_hidden_move_deg", "preaim", "flags", "tick_hz", "dt_p95",
]


# --------------------------------------------------------------------- clock
@dataclass(slots=True)
class TickClock:
    """Server-time reconstruction from WorldUpdate arrival times."""

    arrival: np.ndarray          # float64 arrival time per WorldUpdate
    server: np.ndarray           # reconstructed send time per WorldUpdate
    tick: float                  # nominal period (median of non-burst deltas)
    dt_p95: float
    stall: float                 # arrival gap counted as a stall

    @property
    def hz(self) -> float:
        return 1.0 / self.tick

    def has_stall(self, t0: float, t1: float) -> bool:
        """True if a WorldUpdate gap longer than ``stall`` ends inside (t0, t1]."""
        a = self.arrival
        i0 = int(np.searchsorted(a, t0, side="right"))
        i1 = int(np.searchsorted(a, t1, side="right"))
        if i1 <= max(i0, 1):
            return False
        lo = max(i0, 1)
        return bool(np.any(a[lo:i1] - a[lo - 1:i1 - 1] > self.stall))

    @classmethod
    def from_arrivals(cls, ts: np.ndarray) -> TickClock:
        ts = np.asarray(ts, dtype=np.float64)
        if len(ts) < 2:
            return cls(ts, ts.copy(), 1 / 30, 1 / 30, 0.25)
        d = np.diff(ts)
        good = d[d > 0.005]
        tick = float(np.median(good)) if len(good) else 1 / 30
        # Network delay only ever postpones a packet: a late arrival is paid back
        # by the early one after it. Count each WorldUpdate as one tick unless
        # the gap is clearly longer than jitter (a real stall or dropped ticks).
        steps = np.where(d < 2.5 * tick, 1.0, np.rint(d / tick))
        server = np.concatenate([[ts[0]], ts[0] + np.cumsum(steps) * tick])
        return cls(ts, server, tick, float(np.percentile(d, 95)), max(3 * tick, 0.2))


# -------------------------------------------------------------------- events
@dataclass(slots=True)
class KillEvent:
    rec_index: int
    t: float
    killer: int
    victim: int
    kill_type: int


@dataclass
class KillWindow:
    index: int
    kill: KillEvent
    killer_name: str = ""
    session: int = -1          # killer's session id (see extract_kill_windows)
    victim_name: str = ""
    killer_team: int = -1
    weapon: int = -1
    broken: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)   # raw per-WU samples
    ticks: dict[str, np.ndarray] = field(default_factory=dict)
    summary: dict[str, object] = field(default_factory=dict)

    @property
    def t0(self) -> float:
        return self.kill.t - PRE_S

    @property
    def t1(self) -> float:
        return self.kill.t + POST_S


@dataclass
class AimReport:
    clock: TickClock
    windows: list[KillWindow]
    skipped_kills: int = 0

    def clean_windows(self) -> list[KillWindow]:
        return [w for w in self.windows if w.summary.get("clean")]


# ------------------------------------------------------------------ geometry
def _unit(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    return np.divide(v, n, out=np.zeros_like(v), where=n > 1e-9)


def angle_deg(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Angle between vectors (degrees), vectorised over the last axis."""
    dot = np.sum(_unit(a) * _unit(b), axis=-1)
    return np.degrees(np.arccos(np.clip(dot, -1.0, 1.0)))


def yaw_pitch(ori: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Yaw (unwrapped) and pitch in degrees. AoS z points down, so pitch = asin(-oz)."""
    o = _unit(np.asarray(ori, dtype=np.float64))
    yaw = np.degrees(np.unwrap(np.arctan2(o[:, 1], o[:, 0])))
    pitch = np.degrees(np.arcsin(np.clip(-o[:, 2], -1.0, 1.0)))
    return yaw, pitch


def los_blocked(solid: np.ndarray, a: np.ndarray, b: np.ndarray,
                step: float = 0.25, margin: float = 0.6) -> bool:
    """True if a solid voxel lies on the segment a -> b (ends trimmed by margin).

    Point sampling at ``step`` blocks; can miss a ray that only clips a voxel
    corner. Outside x/y bounds is air, z >= 64 (below the water floor) is solid.
    """
    d = b - a
    length = float(np.linalg.norm(d))
    if length <= 2 * margin:
        return False
    n = int((length - 2 * margin) / step) + 1
    s = margin + np.arange(n) * step
    pts = a[None, :] + (s / length)[:, None] * d[None, :]
    c = np.floor(pts).astype(np.int64)
    x, y, z = c[:, 0], c[:, 1], c[:, 2]
    if np.any(z >= solid.shape[2]):
        return True
    inb = (x >= 0) & (x < solid.shape[0]) & (y >= 0) & (y < solid.shape[1]) & (z >= 0)
    return bool(solid[x[inb], y[inb], z[inb]].any())


# Sample points on a standing target, relative to its pose position (= eye /
# head centre): head centre, head top, chest. Plus head left/right, added per ray.
_BODY_PTS = np.array([[0.0, 0.0, 0.0], [0.0, 0.0, -0.3], [0.0, 0.0, 0.9]])
_HEAD_HALF = 0.3


def target_hidden(solid: np.ndarray, eye: np.ndarray, target: np.ndarray) -> bool:
    """True only if *every* sample point of the target is blocked.

    One ray to the head centre flickers while someone peeks over cover, which
    would make ordinary peeking look like tracking through walls.
    """
    d = target - eye
    side = np.array([-d[1], d[0], 0.0])
    n = np.linalg.norm(side)
    side = side / n * _HEAD_HALF if n > 1e-9 else np.zeros(3)
    for off in (*_BODY_PTS, side, -side):
        if not los_blocked(solid, eye, target + off):
            return False
    return True


# ------------------------------------------------------------------- passes
def _scan(demo: Demo, kill_types: tuple[int, ...]) -> tuple[TickClock, list[KillEvent], int]:
    arrivals: list[float] = []
    kills: list[KillEvent] = []
    skipped = 0
    last_death: dict[int, float] = {}
    for i, r in enumerate(demo.records):
        d = r.data
        if not d:
            continue
        if d[0] == P.WORLD_UPDATE:
            arrivals.append(r.t)
        elif d[0] == P.KILL_ACTION:
            k = P.parse_kill(d)
            if k is None:
                skipped += 1
                continue
            victim, killer, ktype, _ = k
            # A victim cannot die twice inside the respawn delay: a second
            # KillAction for the same victim within DUP_KILL_S is a repeat.
            dup = r.t - last_death.get(victim, -1e9) < DUP_KILL_S
            last_death[victim] = r.t
            if ktype in kill_types and killer != victim and not dup:
                kills.append(KillEvent(i, r.t, killer, victim, ktype))
            else:
                skipped += 1
    return TickClock.from_arrivals(np.asarray(arrivals)), kills, skipped


def extract_kill_windows(demo: Demo, kill_types: tuple[int, ...] = AIM_KILL_TYPES,
                         occlusion: bool = True) -> AimReport:
    """Per-tick aim features for every aim kill in ``demo``."""
    clock, kills, skipped = _scan(demo, kill_types)
    windows = [KillWindow(i, k) for i, k in enumerate(kills)]
    lead = LEAD_TICKS * clock.tick
    ws = new_state(demo)
    # A session is one continuous stay of one player in one slot: it starts when
    # a pid is announced under a new name or after PlayerLeft, and ends at
    # PlayerLeft. Map rotations keep it. Unlike names ("Deuce") it never merges
    # different people; unlike pids it never merges successive occupants.
    joined: dict[int, tuple[str, float, int]] = {}
    n_sessions = 0
    last_pos: dict[int, np.ndarray] = {}
    by_rec = {w.kill.rec_index: w for w in windows}
    nxt = 0                       # next window to activate
    active: list[KillWindow] = []
    wu = -1

    for ri, r in enumerate(demo.records):
        d = r.data
        if not d:
            continue
        pid = d[0]
        if pid == P.WORLD_UPDATE:
            wu += 1
        ws.apply(r)

        if pid in (P.EXISTING_PLAYER, P.CREATE_PLAYER) and len(d) > 1:
            p = ws.players.get(d[1])
            if p is not None and joined.get(d[1], ("\0",))[0] != p.name:
                joined[d[1]] = (p.name, r.t, n_sessions)
                n_sessions += 1
        elif pid == P.MAP_START:
            for w in active:
                w.broken.append("map_change")
            last_pos.clear()
        elif pid == P.PLAYER_LEFT and len(d) > 1:
            for w in active:
                if d[1] == w.kill.killer:
                    w.broken.append("killer_left")
            joined.pop(d[1], None)
        elif pid == P.KILL_ACTION and ri in by_rec:
            w = by_rec[ri]
            w.killer_name = ws.name_of(w.kill.killer)
            w.session = joined[w.kill.killer][2] if w.kill.killer in joined else -1
            w.victim_name = ws.name_of(w.kill.victim)
            kp = ws.players.get(w.kill.killer)
            if kp is not None:
                w.killer_team, w.weapon = kp.team, kp.weapon
        if pid != P.WORLD_UPDATE:
            continue

        t = r.t
        while nxt < len(windows) and windows[nxt].t0 - lead <= t:
            active.append(windows[nxt])
            nxt += 1
        done = [w for w in active if t > w.t1]
        for w in done:
            active.remove(w)
            _finalize(w, clock)
        slots = P.world_update_slots(d, demo.aos_version)
        frame = {int(row[0]): row for row in slots}
        if active:
            _sample(active, frame, ws, clock, wu, t, joined, last_pos, occlusion)
        for q, row in frame.items():
            last_pos[q] = row[1:4]

    for w in active:
        w.broken.append("demo_end")
        _finalize(w, clock)
    for w in windows[nxt:]:
        w.broken.append("demo_end")
        _finalize(w, clock)
    return AimReport(clock, windows, skipped)


def _sample(active: list[KillWindow], frame: dict[int, np.ndarray], ws, clock: TickClock,
            wu: int, t: float, joined: dict[int, tuple[str, float, int]],
            last_pos: dict[int, np.ndarray], occlusion: bool) -> None:
    solid = ws.map.solid if (occlusion and ws.map is not None) else None
    s = float(clock.server[wu]) if wu < len(clock.server) else t
    for w in active:
        k, v = w.kill.killer, w.kill.victim
        kr = frame.get(k)
        if kr is None:
            continue                      # killer dead or not in this update
        kp = ws.players.get(k)
        eye, ori = kr[1:4], kr[4:7]
        vr = frame.get(v)
        vseen = vr is not None
        vpos = vr[1:4] if vseen else last_pos.get(v)
        vp = ws.players.get(v)
        if vpos is not None:
            err_v = float(angle_deg(ori, vpos - eye))
            dist_v = float(np.linalg.norm(vpos - eye))
            occ_v = float(target_hidden(solid, eye, vpos)) if solid is not None else math.nan
            vdir = _unit(vpos - eye)
        else:
            err_v = dist_v = occ_v = math.nan
            vdir = np.full(3, math.nan)
        # nearest live enemy by aim error
        kteam = kp.team if kp is not None else w.killer_team
        best_err, best_pid, best_pos = math.nan, -1, None
        if kteam in (0, 1):
            pids, pos = [], []
            for q, row in frame.items():
                qp = ws.players.get(q)
                if q != k and qp is not None and qp.alive and qp.team in (0, 1) and qp.team != kteam:
                    pids.append(q)
                    pos.append(row[1:4])
            if pids:
                errs = angle_deg(ori[None, :], np.asarray(pos) - eye[None, :])
                j = int(np.argmin(errs))
                best_err, best_pid, best_pos = float(errs[j]), pids[j], pos[j]
        occ_n = (float(target_hidden(solid, eye, best_pos))
                 if (solid is not None and best_pos is not None) else math.nan)
        jt = joined.get(k)
        w.rows.append((
            t, s, eye.copy(), ori.copy(),
            bool(kp.firing) if kp else False, bool(kp.crouch) if kp else False,
            err_v, occ_v, dist_v, vseen, bool(vp.alive) if vp else False,
            best_err, best_pid, occ_n,
            t - jt[1] if jt is not None else math.nan,
            t - ws.map_start_t if math.isfinite(ws.map_start_t) else math.nan,
            vdir,
        ))


# ----------------------------------------------------------------- features
def _finalize(w: KillWindow, clock: TickClock) -> None:
    rows = w.rows
    w.rows = []
    if len(rows) < LEAD_TICKS + 2:
        w.summary = _summary_empty(w, clock, "too_few_ticks")
        return
    t = np.array([r[0] for r in rows])
    s = np.array([r[1] for r in rows])
    pos = np.array([r[2] for r in rows])
    ori = np.array([r[3] for r in rows])
    cols = {
        "is_fire": np.array([r[4] for r in rows]),
        "crouch": np.array([r[5] for r in rows]),
        "aim_err_victim": np.array([r[6] for r in rows], dtype=float),
        "victim_occluded": np.array([r[7] for r in rows], dtype=float),
        "victim_dist": np.array([r[8] for r in rows], dtype=float),
        "victim_seen": np.array([r[9] for r in rows]),
        "victim_alive": np.array([r[10] for r in rows]),
        "aim_err_nearest": np.array([r[11] for r in rows], dtype=float),
        "nearest_pid": np.array([r[12] for r in rows]),
        "nearest_occluded": np.array([r[13] for r in rows], dtype=float),
        "t_since_join": np.array([r[14] for r in rows], dtype=float),
        "t_since_map": np.array([r[15] for r in rows], dtype=float),
    }
    vdir = np.array([r[16] for r in rows], dtype=float)
    cols["victim_bearing_step"] = np.concatenate([[math.nan], angle_deg(vdir[1:], vdir[:-1])])

    ds = np.diff(s)
    ds = np.where(ds > 1e-6, ds, clock.tick)
    yaw, pitch = yaw_pitch(ori)
    nan1 = np.array([math.nan])
    vx = np.concatenate([nan1, np.diff(yaw) / ds])
    vy = np.concatenate([nan1, np.diff(pitch) / ds])
    dsa = np.concatenate([nan1, ds])
    ax = np.concatenate([nan1, np.diff(vx) / ds])
    ay = np.concatenate([nan1, np.diff(vy) / ds])
    theta = np.degrees(np.arctan2(vy, vx))
    dtheta = np.concatenate([nan1, (np.diff(theta) + 180.0) % 360.0 - 180.0])
    speed = np.hypot(vx, vy)
    dtheta = np.where(speed > 1.0, dtheta, 0.0)       # direction is noise when still
    step = np.concatenate([nan1, angle_deg(ori[1:], ori[:-1])])
    omega = step / dsa
    jump = np.concatenate([[0.0], np.linalg.norm(np.diff(pos, axis=0), axis=1)])

    keep = (t >= w.t0 - 1e-9) & (t <= w.t1 + 1e-9)
    if keep.sum() < 3:
        w.summary = _summary_empty(w, clock, "too_few_ticks")
        return
    idx = np.nonzero(keep)[0]
    kill_rows = idx[t[idx] <= w.kill.t + 1e-9]
    kill_i = int(kill_rows[-1]) if len(kill_rows) else int(idx[0])
    tick = np.rint((s - s[kill_i]) / clock.tick).astype(int)
    is_kill = np.zeros(len(t), dtype=bool)
    is_kill[kill_i] = True

    full = {
        "t": t, "s": s, "tick": tick, "t_rel": t - w.kill.t, "is_kill": is_kill,
        "yaw": yaw, "pitch": pitch, "vx": vx, "vy": vy, "ax": ax, "ay": ay,
        "dir_change": dtheta, "omega": omega, "step_deg": step, **cols,
    }
    w.ticks = {k: a[idx] for k, a in full.items()}

    reasons = list(w.broken)
    if clock.has_stall(w.t0, w.t1) or np.any(np.diff(t[idx]) > clock.stall):
        reasons.append("stall")
    if np.any(jump[idx[1:]] > TELEPORT_BLOCKS):
        reasons.append("teleport")
    if t[idx[-1]] < w.t1 - 2 * clock.tick:
        reasons.append("truncated_post")
    if t[idx[0]] > w.t0 + 2 * clock.tick:
        reasons.append("truncated_pre")
    w.summary = _summarise(w, clock, kill_i - idx[0], reasons)


def _summary_empty(w: KillWindow, clock: TickClock, reason: str) -> dict[str, object]:
    out = _base_summary(w, clock)
    out.update(n_ticks=0, clean=False, reason=";".join([*w.broken, reason]))
    return out


def _base_summary(w: KillWindow, clock: TickClock) -> dict[str, object]:
    k = w.kill
    return {
        "schema": SCHEMA_VERSION, "window": w.index, "t_kill": round(k.t, 4),
        "killer_pid": k.killer, "killer": w.killer_name, "session": w.session, "victim_pid": k.victim,
        "victim": w.victim_name, "kill_type": P.KILL_TYPES.get(k.kill_type, k.kill_type),
        "headshot": int(k.kill_type == 1), "weapon": P.WEAPONS.get(w.weapon, w.weapon),
        "tick_hz": round(clock.hz, 2), "dt_p95": round(clock.dt_p95, 4), "flags": "",
    }


def _summarise(w: KillWindow, clock: TickClock, ki: int, reasons: list[str]) -> dict[str, object]:
    T = w.ticks
    err = T["aim_err_victim"]
    occ = T["victim_occluded"]
    om = T["omega"]
    step = T["step_deg"]
    t_rel = T["t_rel"]
    pre = np.arange(len(err)) <= ki
    recent = pre & (t_rel >= -SNAP_LOOKBACK_S)
    post = np.arange(len(err)) > ki

    lock = 0
    for i in range(ki, -1, -1):
        if err[i] < LOCK_DEG:
            lock += 1
        else:
            break
    lock_start = ki - lock + 1
    snap_then_lock = False
    if lock >= 2:
        lo = max(0, lock_start - 2)
        snap_then_lock = bool(np.nanmax(np.r_[step[lo:lock_start + 1], 0.0]) >= SNAP_DEG)

    # following the victim while the eye -> head ray is blocked (last 2 ticks
    # before the kill excluded: pose lag can put the corpse behind an edge)
    ds = np.r_[np.diff(T["s"]), clock.tick]
    # Holding an angle on a hidden, *still* enemy is normal play; following one
    # that moves across the view while hidden is the wallhack signature.
    bstep = np.nan_to_num(T["victim_bearing_step"])
    hide = pre & (np.arange(len(err)) < ki - 1) & (occ == 1.0) & (err < TRACK_DEG)
    occluded_lock_s = float(ds[hide].sum())
    occluded_track_deg = float(bstep[hide].sum())
    occluded_track = occluded_lock_s >= OCCLUDED_LOCK_MIN_S and occluded_track_deg >= OCCLUDED_TRACK_MIN_DEG

    # aim error at the tick a *moving* hidden victim comes into view
    preaim_err = preaim_move = math.nan
    run_s = run_deg = 0.0
    for i in range(ki + 1):
        if occ[i] == 1.0:
            run_s += ds[i]
            run_deg += bstep[i]
        elif occ[i] == 0.0:
            if run_s >= PREAIM_MIN_HIDDEN_S:
                preaim_err, preaim_move = float(err[i]), run_deg + bstep[i]
            run_s = run_deg = 0.0
    dist = float(T["victim_dist"][ki])
    preaim = (math.isfinite(preaim_err) and preaim_err < TRACK_DEG
              and preaim_move >= PREAIM_MIN_MOVE_DEG
              and math.isfinite(dist) and dist >= PREAIM_MIN_DIST)

    flags = [n for n, on in (("snap_lock", snap_then_lock),
                             ("occluded_track", occluded_track),
                             ("preaim", preaim)) if on]

    def fmax(a: np.ndarray) -> float:
        a = a[np.isfinite(a)]
        return float(a.max()) if len(a) else math.nan

    def fmean(a: np.ndarray) -> float:
        a = a[np.isfinite(a)]
        return float(a.mean()) if len(a) else math.nan

    out = _base_summary(w, clock)
    out.update(
        dist_at_kill=round(dist, 2), n_ticks=len(err), clean=not reasons, reason=";".join(reasons),
        aim_err_at_kill=round(float(err[ki]), 3), max_step_pre=round(fmax(step[recent]), 2),
        peak_omega_pre=round(fmax(om[recent]), 1), mean_omega_pre=round(fmean(om[pre]), 1),
        max_omega_post=round(fmax(om[post]), 1), lock_ticks=lock, snap_then_lock=int(snap_then_lock),
        occluded_lock_s=round(occluded_lock_s, 3), occluded_track_deg=round(occluded_track_deg, 2),
        preaim_err_at_los=round(preaim_err, 3) if math.isfinite(preaim_err) else math.nan,
        preaim_hidden_move_deg=round(preaim_move, 2) if math.isfinite(preaim_move) else math.nan,
        preaim=int(preaim), flags=";".join(flags),
    )
    return out


# ------------------------------------------------------------------- output
def player_table(report: AimReport, clean_only: bool = True,
                 by: str = "session") -> list[dict[str, object]]:
    """Per-player aggregates, most flagged first.

    ``by="session"`` (default) keys on the killer's session, so two people who
    both use a default name stay separate. ``by="name"`` pools by name.
    """
    groups: dict[object, list[KillWindow]] = {}
    for w in report.windows:
        if clean_only and not w.summary.get("clean"):
            continue
        name = w.killer_name or f"#{w.kill.killer}"
        key = (name, w.session, w.kill.killer) if by == "session" else name
        groups.setdefault(key, []).append(w)
    out = []
    for key, ws in groups.items():
        S = [w.summary for w in ws]
        errs = np.array([s["aim_err_at_kill"] for s in S], dtype=float)
        peaks = np.array([s["peak_omega_pre"] for s in S], dtype=float)
        n = len(S)
        snap = sum(int(s["snap_then_lock"]) for s in S)
        occl = sum(1 for s in S if "occluded_track" in str(s["flags"]))
        pre = sum(int(s["preaim"]) for s in S)
        ts = [w.kill.t for w in ws]
        name, sid, pid = key if by == "session" else (key, -1, -1)
        out.append({
            "player": name, "session": sid, "pid": pid, "kills": n,
            "t_first": round(min(ts), 1), "t_last": round(max(ts), 1),
            "headshot_ratio": round(sum(int(s["headshot"]) for s in S) / n, 3),
            "med_aim_err_kill": round(float(np.nanmedian(errs)), 2) if np.isfinite(errs).any() else math.nan,
            "med_peak_omega": round(float(np.nanmedian(peaks)), 1) if np.isfinite(peaks).any() else math.nan,
            "snap_lock": snap, "occluded_track": occl, "preaim": pre,
            "flag_rate": round((snap + occl + pre) / n, 3),
        })
    out.sort(key=lambda r: (-(r["snap_lock"] + r["occluded_track"] + r["preaim"]), -r["kills"]))
    return out


def _fmt(v: object) -> object:
    if isinstance(v, (bool, np.bool_)):
        return int(v)
    if isinstance(v, (float, np.floating)):
        return "" if not math.isfinite(v) else round(float(v), 4)
    if isinstance(v, np.integer):
        return int(v)
    return v


def write_csvs(report: AimReport, out_dir: str | Path, stem: str = "aim") -> tuple[Path, Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    p_ticks, p_win, p_play = out / f"{stem}_ticks.csv", out / f"{stem}_windows.csv", out / f"{stem}_players.csv"
    hz = round(report.clock.hz, 2)
    with p_ticks.open("w", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        wr.writerow(TICK_COLUMNS)
        for w in report.windows:
            T = w.ticks
            if not T:
                continue
            fixed = {"schema": SCHEMA_VERSION, "window": w.index, "killer_pid": w.kill.killer,
                     "killer": w.killer_name, "session": w.session, "victim_pid": w.kill.victim,
                     "victim": w.victim_name, "tick_hz": hz}
            for i in range(len(T["t"])):
                wr.writerow([_fmt(fixed[c] if c in fixed else T[c][i]) for c in TICK_COLUMNS])
    with p_win.open("w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, WINDOW_COLUMNS, extrasaction="ignore")
        wr.writeheader()
        for w in report.windows:
            wr.writerow({c: _fmt(w.summary.get(c, "")) for c in WINDOW_COLUMNS})
    rows = player_table(report)
    with p_play.open("w", newline="", encoding="utf-8") as f:
        cols = ["player", "session", "pid", "kills", "t_first", "t_last", "headshot_ratio", "med_aim_err_kill", "med_peak_omega",
                "snap_lock", "occluded_track", "preaim", "flag_rate"]
        wr = csv.DictWriter(f, cols)
        wr.writeheader()
        for r in rows:
            wr.writerow({c: _fmt(r[c]) for c in cols})
    return p_ticks, p_win, p_play
