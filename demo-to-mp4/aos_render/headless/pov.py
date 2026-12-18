"""Player-POV frame loop: demo records -> world state -> GL frames -> ffmpeg."""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from aos_demo import packets as P
from aos_demo.reader import Demo
from aos_demo.state import new_state
from aos_demo.timeline import Session, build_tracks

from .ffmpeg_writer import FFmpegWriter
from .gl_renderer import GLVoxelRenderer, camera_basis, player_boxes

FIRE_PERIOD = {0: 0.5, 1: 0.11, 2: 1.0}   # seconds between shots (rifle, SMG, shotgun)

KILL_FEED_SECS = 8.0
DAMAGE_SECS = 0.8       # how long the damage marker stays up
CHAT_FEED_SECS = 12.0
DRAW_RADIUS = 160.0


@dataclass(slots=True)
class RenderOptions:
    fps: int = 30
    size: tuple[int, int] = (1280, 720)
    fov: float = 90.0            # horizontal degrees
    fog_end: float = 128.0
    hud: bool = True
    crf: int = 20
    preset: str = "veryfast"         # x264 only
    codec: str = "auto"              # see ffmpeg_writer.CODECS
    start: float | None = None   # absolute demo seconds; clamps to the session
    end: float | None = None
    drop_floating: bool = True
    models_dir: str | None = None   # KV6 dir; None = auto-detect the AoS install
    use_models: bool = True          # False = simple boxes
    viewmodel: bool = True           # draw the POV player's own weapon
    reveal: bool = False             # ghost players through walls (review aid, not game-accurate)
    esp: bool = False                # spectator ESP: box + name on every player (review aid)
    meta: str | None = None          # server recorder sidecar (.meta.json): HP/ammo/damage HUD
    backend: str = "auto"            # "gpu", "cpu" (Mesa llvmpipe, no GPU needed) or "auto"
    threads: int | None = None       # CPU mode: rasterizer + encoder threads (None = half the cores, max 8)
    max_cpu: float | None = None     # CPU mode: average ceiling, % of the whole machine (None = no cap)
    low_priority: bool | None = None # None = on in CPU mode, off on GPU
    mesa_dll: str | None = None      # Windows CPU mode: path to Mesa's opengl32.dll


@dataclass(slots=True)
class RenderResult:
    out: Path
    t_start: float
    t_end: float
    frames: int
    end_reason: str
    seconds: float
    cpu_seconds: float = 0.0     # renderer process CPU time (all threads; ffmpeg excluded)
    backend: str = ""


class NoPoseError(RuntimeError):
    pass


def render_pov(demo: Demo, session: Session, out: str | Path, opts: RenderOptions | None = None,
               progress: Callable[[int, int, float], None] | None = None,
               prestate=None, renderer=None) -> RenderResult:
    """prestate: (world state, next record index) already replayed to at or before the start, so a batch
    walks each demo once instead of from the top for every clip. renderer: an open GLVoxelRenderer to reuse
    (the caller releases it). Both are optional; without them this works exactly as before."""
    opts = opts or RenderOptions()
    pid = session.pid
    t_start = session.first_pose if session.first_pose is not None else session.t_join
    if opts.start is not None:
        t_start = max(t_start, opts.start)
    if session.t_left is not None:
        t_end, end_reason = session.t_left, "player disconnected"
    else:
        t_end, end_reason = demo.duration, "end of demo"
    if opts.end is not None and opts.end < t_end:
        t_end, end_reason = opts.end, "requested end time"
    if t_end <= t_start:
        raise NoPoseError(f"nothing to render: start {t_start:.2f}s >= end {t_end:.2f}s")

    tracks = build_tracks(demo, t_start, t_end)
    target = tracks.get(pid)
    if target is None or len(target) == 0:
        raise NoPoseError(
            f"player {session.name!r} (id {pid}) has no positions in this demo. "
            "If this is the demo's own recorder, its position is never sent back to it "
            "by the server, so its POV cannot be reconstructed.")

    recs = demo.records
    n = len(recs)
    if prestate is not None:
        ws, ci = prestate
    else:
        ws = new_state(demo)
        ws.drop_floating = opts.drop_floating
        ci = 0
    while ci < n and recs[ci].t <= t_start:
        ws.apply(recs[ci])
        ci += 1

    own_renderer = renderer is None
    if own_renderer:
        renderer = GLVoxelRenderer(opts.size, opts.fov, opts.fog_end,
                                   backend=opts.backend, threads=opts.threads, mesa_dll=opts.mesa_dll)
    from .backend import CpuLimiter, lower_priority
    cpu_mode = renderer.backend.backend == "cpu"
    print(f"renderer: {renderer.backend.backend.upper()} ({renderer.backend.renderer}"
          + (f", {renderer.backend.threads} threads" if cpu_mode else "") + ")", file=sys.stderr)
    if opts.low_priority if opts.low_priority is not None else cpu_mode:
        lower_priority()
    limiter = CpuLimiter.from_percent(opts.max_cpu) if opts.max_cpu else None
    enc_threads = None
    if cpu_mode:
        enc_threads = max(1, (renderer.backend.threads or 2) // 2)
    models = None
    if opts.use_models:
        from .kv6 import find_model_dir
        from .models import ModelSet
        mdir = find_model_dir(opts.models_dir)
        if mdir is None:
            print("warning: Ace of Spades kv6 models not found (pass --models DIR); "
                  "drawing players as boxes", file=sys.stderr)
        else:
            models = ModelSet.load(mdir)
            renderer.load_models(models)
            renderer.set_reveal(opts.reveal)
    walk: dict[int, tuple[np.ndarray, float, float]] = {}   # pid -> (last pos, phase, moving)
    hud = None
    if opts.hud:
        from .overlay import Hud
        hud = Hud(opts.size)
    pstate = None
    if opts.meta and hud is not None:
        from aos_demo.meta import load_meta
        pstate = load_meta(opts.meta).player_state(pid)

    nframes = int((t_end - t_start) * opts.fps) + 1
    uploaded_epoch = -1
    black = np.zeros((opts.size[1], opts.size[0], 3), dtype=np.uint8)
    last_frame = black
    t_wall = time.perf_counter()
    t_cpu = time.process_time()
    out = Path(out)
    with FFmpegWriter(out, opts.size, opts.fps, crf=opts.crf, preset=opts.preset,
                      codec=opts.codec, threads=enc_threads) as ff:
        for k in range(nframes):
            if limiter is not None:
                limiter.tick()
            T = t_start + k / opts.fps
            while ci < n and recs[ci].t <= T:
                ws.apply(recs[ci])
                ci += 1
            if len(ws.feed) > 64:
                del ws.feed[:-32]

            if ws.map is None:
                ff.write(last_frame)
                continue
            if ws.map_epoch != uploaded_epoch:
                renderer.upload_map(ws.map)
                ws.map.pop_dirty()
                uploaded_epoch = ws.map_epoch
            else:
                renderer.update_columns(ws.map.pop_dirty())

            me = ws.players.get(pid)
            pose = target.sample(T, not_before=ws.map_start_t)
            if pose is None:
                frame = np.empty_like(black)
                frame[:] = ((ws.fog >> 16) & 255, (ws.fog >> 8) & 255, ws.fog & 255)
                if hud is not None:
                    frame = hud.draw(frame, _hud_info(ws, session, me, T, t_start, None, False,
                                                      "waiting for spawn"))
                ff.write(frame)
                last_frame = frame
                continue
            dead = bool(me is not None and not me.alive)

            boxes = []
            groups = []
            viewmodel = []
            if models is not None:
                groups += _ctf_groups(models, ws, pose.pos)
            esp_targets = []
            for opid, p in ws.players.items():
                if opid == pid or p.team not in (0, 1):
                    continue
                tr = tracks.get(opid)
                if tr is None:
                    continue
                ps = tr.sample(T, not_before=ws.map_start_t)
                if ps is None:
                    continue
                if opts.esp and p.alive and hud is not None:
                    tgt = _esp_target(renderer, ws, pose, p, ps)
                    if tgt is not None:
                        esp_targets.append(tgt)
                if np.hypot(ps.pos[0] - pose.pos[0], ps.pos[1] - pose.pos[1]) > DRAW_RADIUS:
                    continue
                if models is None:
                    boxes += player_boxes(ps.pos, ps.ori, ws.team_color(p.team), p.crouch, not p.alive)
                    continue
                lp, phase, moving = walk.get(opid, (ps.pos, 0.0, 0.0))
                step = float(np.hypot(*(ps.pos[:2] - lp[:2])))
                if step > 3.0:      # respawn / teleport
                    step = 0.0
                speed = step * opts.fps
                moving += (min(speed / 4.0, 1.0) - moving) * 0.3
                phase += step * 2.2
                walk[opid] = (ps.pos.copy(), phase, moving)
                insts = models.player(ps.pos, ps.ori, ws.team_color(p.team), p.color, p.crouch,
                                      p.sprint, p.weapon, p.tool, not p.alive, phase, moving)
                kind = 0 if not p.alive else (1 if me is not None and p.team == me.team else 2)
                groups.append((ps.pos + np.array([0.0, 0.0, 1.0]), 2.6, insts, kind))

            if models is not None and opts.viewmodel and me is not None and not dead:
                f, r, u = camera_basis(pose.ori)
                kick = 0.0
                if me.firing and me.tool == 2:
                    per = FIRE_PERIOD.get(me.weapon, 0.5)
                    ph = ((T - me.fire_since) % per) / per
                    kick = max(0.0, 1.0 - ph * 4.0)
                lp, phase, moving = walk.get(pid, (pose.pos, 0.0, 0.0))
                step = float(np.hypot(*(pose.pos[:2] - lp[:2])))
                step = 0.0 if step > 3.0 else step
                walk[pid] = (pose.pos.copy(), phase + step * 2.2, moving)
                viewmodel = models.viewmodel(pose.pos, f, r, u, me.weapon, me.tool, me.color,
                                             ws.team_color(me.team), kick, phase)

            frame = renderer.draw(pose.pos, pose.ori, boxes, ws.fog, tint=0.55 if dead else 0.0,
                                  groups=groups, viewmodel=viewmodel)

            if hud is not None:
                info = _hud_info(ws, session, me, T, t_start, pose, dead,
                                 "DEAD" if dead else "", opts.reveal)
                info.esp = esp_targets
                if pstate is not None and not dead:
                    _apply_player_state(info, pstate, session, T, pose)
                frame = hud.draw(frame, info)

            ff.write(frame)
            last_frame = frame
            if progress is not None and (k % 30 == 0 or k == nframes - 1):
                progress(k + 1, nframes, time.perf_counter() - t_wall)

    if own_renderer:
        renderer.release()
    return RenderResult(out, t_start, t_end, nframes, end_reason, time.perf_counter() - t_wall, cpu_seconds=time.process_time() - t_cpu, backend=renderer.backend.backend)


def _bright(rgb: int) -> tuple[int, int, int]:
    """Team colour scaled so its strongest channel is 255 (readable on screen)."""
    c = [(rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255]
    m = max(c)
    if m == 0:
        return (220, 220, 220)
    # full-strength hue, lifted 30% toward white so dark blues stay legible
    return tuple(min(255, int(v * 255 / m * 0.7 + 255 * 0.3)) for v in c)


def _esp_target(renderer, ws, pose, p, ps):
    """Screen-space box for player ``p`` at pose ``ps``, or None if behind the camera."""
    from aos_demo.vxl import line_of_sight
    from .overlay import EspTarget
    f, r, u = camera_basis(pose.ori)
    eye = pose.pos
    x, y, z = ps.pos
    feet = z + (1.35 if p.crouch else 2.25)
    xs, ys = [], []
    for cx in (x - 0.45, x + 0.45):
        for cy in (y - 0.45, y + 0.45):
            for cz in (z - 0.45, feet):
                v = np.array([cx, cy, cz]) - eye
                d = float(v @ f)
                if d < 0.1:
                    return None
                xs.append(float(v @ r) / (d * renderer.tan_x))
                ys.append(float(v @ u) / (d * renderer.tan_y))
    W, H = renderer.w, renderer.h
    x0, x1 = (min(xs) + 1) / 2 * W, (max(xs) + 1) / 2 * W
    y0, y1 = (1 - max(ys)) / 2 * H, (1 - min(ys)) / 2 * H
    if x1 < 0 or x0 > W or y1 < 0 or y0 > H:
        return None
    visible = False
    if ws.map is not None:
        for tz in (z, z + 1.0):
            if line_of_sight(ws.map.solid, eye, (x, y, tz)):
                visible = True
                break
    dist = float(np.linalg.norm(ps.pos - eye))
    return EspTarget((x0, y0, x1, y1), p.name, _bright(ws.team_color(p.team)), visible, dist)


def _ctf_groups(models, ws, eye) -> list:
    out = []
    for team in (0, 1):
        col = ws.team_color(team)
        bp = ws.base_pos[team]
        if bp is not None and np.hypot(bp[0] - eye[0], bp[1] - eye[1]) < DRAW_RADIUS:
            out.append((np.array(bp) - [0, 0, 1.5], 3.0, models.tent(bp, col)))
        ip = ws.intel_pos[team]
        if ip is not None and np.hypot(ip[0] - eye[0], ip[1] - eye[1]) < DRAW_RADIUS:
            out.append((np.array(ip) - [0, 0, 0.4], 1.0, models.intel(ip, col)))
    return [g for g in out if g[2]]


def _hud_info(ws, session: Session, me, T: float, t_start: float, pose, dead: bool, status: str,
              reveal: bool = False):
    from .overlay import HudInfo
    team = me.team if me else session.team
    feed = [(f.kind, f.text) for f in ws.feed
            if T - f.t <= (KILL_FEED_SECS if f.kind == "kill" else CHAT_FEED_SECS)]
    return HudInfo(
        t=T, t_rel=T - t_start, name=session.name, pid=session.pid,
        team_name=ws.team_names[team] if team in (0, 1) else "Spectator",
        team_rgb=ws.team_color(team),
        weapon=P.WEAPONS.get(me.weapon, "?") if me else "?",
        tool=P.TOOLS.get(me.tool, "?") if me else "?",
        kills=me.kills if me else 0,
        status=status, respawn_in=(me.respawn_at - T) if (me and dead) else 0.0,
        stalled=bool(pose is not None and pose.stalled), feed=feed,
        firing=bool(me is not None and me.firing and me.alive), reveal=reveal)


def _apply_player_state(info, pstate, session: Session, T: float, pose) -> None:
    """Fill HP/ammo and recent damage from the sidecar track."""
    snap = pstate.at(T, not_before=session.t_join)
    info.hp, info.clip, info.reserve = snap.hp, snap.clip, snap.reserve
    info.blocks, info.grenades = snap.blocks, snap.grenades
    marks = []
    f, r, _ = camera_basis(pose.ori)
    for dmg in pstate.damage_between(T - DAMAGE_SECS, T):
        age = (T - dmg.t) / DAMAGE_SECS
        ang = None
        if dmg.src is not None:
            v = np.asarray(dmg.src, dtype=float) - pose.pos
            if np.hypot(v[0], v[1]) >= 0.5:      # straight above/below: no direction
                ang = float(np.degrees(np.arctan2(v @ r, v @ f)))
        marks.append((age, ang))
    info.damage = marks


def print_progress(done: int, total: int, elapsed: float) -> None:
    rate = done / elapsed if elapsed > 0 else 0.0
    eta = (total - done) / rate if rate > 0 else 0.0
    sys.stderr.write(f"\r  frame {done}/{total}  {100 * done / total:5.1f}%  {rate:6.1f} fps  ETA {eta:6.0f}s ")
    sys.stderr.flush()
    if done == total:
        sys.stderr.write("\n")
