"""Animated top-down minimap replay: paths, sightlines, kills, flag runs, live terrain."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

import numpy as np

from aos_demo import packets as P
from aos_demo.reader import Demo
from aos_demo.state import new_state
from aos_demo.timeline import build_tracks
from aos_demo.vxl import W

from .colors import bright, gaussian_blur, heat_lut
from .events import resolve_span
from .topdown import cast_rays, render_topdown
from .video import FrameSink, even

GOLD = (255, 205, 40)
RED = (235, 50, 40)


@dataclass(slots=True)
class MinimapOptions:
    fps: float = 20.0
    speed: float = 10.0            # demo seconds per video second
    size: int = 768                # pixels of the longest side of the region
    map_index: int | None = None   # 1-based; default = the longest map
    start: float | None = None     # absolute demo seconds
    end: float | None = None
    region: tuple[int, int, int, int] | None = None   # x0, y0, x1, y1 in blocks
    trail_secs: float = 20.0
    sightlines: bool = True
    sight_range: float = 80.0
    names: bool = False
    heat: bool = False             # accumulate a live movement heatmap under the players
    heat_sigma: float = 3.0
    crf: int = 20


@dataclass(slots=True)
class MinimapResult:
    out: Path
    map_index: int
    t_start: float
    t_end: float
    frames: int
    seconds: float


def _font(size: int):
    from PIL import ImageFont
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def iter_frames(demo: Demo, opts: MinimapOptions | None = None,
                info: dict | None = None) -> Iterator[np.ndarray]:
    """Yield RGB frames (uint8, H x W x 3). ``info`` receives map_index/t0/t1/size/frames."""
    from PIL import Image, ImageDraw

    opts = opts or MinimapOptions()
    map_index, t0, t1 = resolve_span(demo, opts.map_index, opts.start, opts.end)
    x0, y0, x1, y1 = opts.region or (0, 0, W, W)
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(W, x1), min(W, y1)
    if x1 - x0 < 8 or y1 - y0 < 8:
        raise ValueError("region too small")
    sc = opts.size / max(x1 - x0, y1 - y0)
    out_w, out_h = even((int(round((x1 - x0) * sc)), int(round((y1 - y0) * sc))))
    frame_dt = opts.speed / opts.fps
    nframes = int((t1 - t0) / frame_dt) + 1
    if info is not None:
        info.update(map_index=map_index, t0=t0, t1=t1, size=(out_w, out_h), frames=nframes)

    def px(x: float, y: float) -> tuple[float, float]:
        return (x - x0) * sc, (y - y0) * sc

    tracks = build_tracks(demo, t0, t1)
    ws = new_state(demo)
    recs = demo.records
    n = len(recs)
    ci = 0
    # apply everything up to the start of the range (map download + earlier edits)
    while ci < n and recs[ci].t <= t0:
        ws.apply(recs[ci])
        ci += 1

    font = _font(max(12, int(out_h / 40)))
    small = _font(max(10, int(out_h / 56)))
    r_dot = max(3, int(sc * 1.1 + 2))
    sub = min(0.25, frame_dt)
    trail_len = max(2, int(opts.trail_secs / sub))
    trails: dict[int, deque] = {}
    marks: list[tuple[float, str, tuple]] = []        # (t, kind, data)
    kills = [0, 0]
    base_img = None
    base_np = None
    base_stamp = None
    heat = np.zeros((W, W))
    heat_scale = 1e-9
    prev_T = None

    for k in range(nframes):
        T = t0 + k * frame_dt
        while ci < n and recs[ci].t <= T:
            r = recs[ci]
            if r.data:
                pid = r.data[0]
                if pid == P.KILL_ACTION and ws.map is not None:
                    kl = P.parse_kill(r.data)
                    if kl is not None:
                        _record_kill(kl, r.t, ws, tracks, marks, kills)
                elif pid == P.INTEL_CAPTURE and len(r.data) >= 2:
                    tr = tracks.get(r.data[1])
                    ps = tr.sample(r.t, not_before=ws.map_start_t) if tr else None
                    if ps is not None:
                        marks.append((r.t, "capture", (float(ps.pos[0]), float(ps.pos[1]))))
            ws.apply(r)
            ci += 1
        if ws.map is None:
            continue
        stamp = (ws.map_epoch, ws.map.version)
        if base_img is None or ws.map.dirty or stamp != base_stamp:
            ws.map.pop_dirty()
            td = render_topdown(ws.map.solid, ws.map.color)[y0:y1, x0:x1]
            base_np = td
            base_img = Image.fromarray(td).resize((out_w, out_h), Image.BILINEAR if sc < 1 else Image.NEAREST)
            base_stamp = stamp

        # ---- sample every live player (several sub-steps so trails stay smooth)
        times = [T] if prev_T is None else list(np.arange(prev_T + sub, T + 1e-9, sub)) or [T]
        prev_T = T
        live: dict[int, tuple] = {}
        for pid, p in ws.players.items():
            tr = tracks.get(pid)
            if tr is None or p.team not in (0, 1):
                continue
            carry = ws.intel_holder[1 - p.team] == pid
            if not p.alive:
                trails.pop(pid, None)
                continue
            dq = trails.setdefault(pid, deque(maxlen=trail_len))
            for tt in times:
                ps = tr.sample(tt, not_before=ws.map_start_t)
                if ps is None:
                    continue
                if dq and (ps.pos[0] - dq[-1][0]) ** 2 + (ps.pos[1] - dq[-1][1]) ** 2 > 36.0:
                    dq.clear()        # respawn / teleport: do not draw a line across the map
                dq.append((float(ps.pos[0]), float(ps.pos[1]), carry))
                if opts.heat:
                    hx, hy = int(ps.pos[0]), int(ps.pos[1])
                    if 0 <= hx < W and 0 <= hy < W:
                        heat[hx, hy] += 1.0
            ps = tr.sample(T, not_before=ws.map_start_t)
            if ps is not None:
                live[pid] = (p, ps)

        if opts.heat and base_np is not None:
            hm = gaussian_blur(heat, opts.heat_sigma).T[y0:y1, x0:x1]
            nz = hm[hm > 1e-9]
            if nz.size:
                heat_scale = max(heat_scale * 0.98, float(np.percentile(nz, 99.5)))   # slow-decay max: no flicker
            v = np.clip(hm / heat_scale, 0, 1) ** 0.7
            col = heat_lut()[(v * 255).astype(np.uint8)].astype(np.float64)
            al = (np.clip(v * 1.6, 0, 1) * 0.85)[..., None]
            comp = np.clip(base_np.astype(np.float64) * 0.55 * (1 - al) + col * al, 0, 255).astype(np.uint8)
            frame_base = Image.fromarray(comp).resize((out_w, out_h), Image.BILINEAR if sc < 1 else Image.NEAREST)
        else:
            frame_base = base_img
        ov = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
        od = ImageDraw.Draw(ov)
        # trails
        for pid, dq in trails.items():
            p = ws.players.get(pid)
            if p is None or pid not in live:
                continue
            col = bright(ws.team_color(p.team))
            pts = list(dq)
            for j in range(1, len(pts)):
                a = j / len(pts)
                carry = pts[j][2]
                c = (*GOLD, int(70 + 185 * a)) if carry else (*col, int(25 + 190 * a))
                od.line([px(pts[j - 1][0], pts[j - 1][1]), px(pts[j][0], pts[j][1])], fill=c,
                        width=max(2, int(sc * 1.4)) if carry else max(1, int(sc * 0.8)))
        # sightlines
        if opts.sightlines and live:
            ids = list(live)
            org = np.array([live[i][1].pos for i in ids])
            dirs = np.array([live[i][1].ori for i in ids])
            nrm = np.linalg.norm(dirs, axis=1, keepdims=True)
            dirs = dirs / np.where(nrm < 1e-9, 1.0, nrm)
            dist = cast_rays(ws.map.solid, org, dirs, opts.sight_range)
            for i, pid in enumerate(ids):
                p = live[pid][0]
                col = bright(ws.team_color(p.team))
                ex = org[i, 0] + dirs[i, 0] * dist[i]
                ey = org[i, 1] + dirs[i, 1] * dist[i]
                od.line([px(org[i, 0], org[i, 1]), px(ex, ey)], fill=(*col, 90), width=1)
        # kill / capture marks
        marks[:] = [m for m in marks if T - m[0] < 6.0]
        for mt, kind, data in marks:
            a = max(0.0, 1.0 - (T - mt) / 6.0)
            if kind == "kill":
                vx, vy, kx, ky = data
                if not np.isnan(kx) and T - mt < 1.0:
                    od.line([px(kx, ky), px(vx, vy)], fill=(*RED, int(200 * (1 - (T - mt)))), width=max(1, int(sc * 0.8)))
                cx, cy = px(vx, vy)
                s = r_dot * 1.2
                w = max(2, int(sc))
                od.line([(cx - s, cy - s), (cx + s, cy + s)], fill=(*RED, int(255 * a)), width=w)
                od.line([(cx - s, cy + s), (cx + s, cy - s)], fill=(*RED, int(255 * a)), width=w)
            elif kind == "capture":
                cx, cy = px(*data)
                rr = r_dot * (1.5 + 3 * (1 - a))
                od.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), outline=(*GOLD, int(255 * a)), width=max(2, int(sc)))
        img = Image.alpha_composite(frame_base.convert("RGBA"), ov).convert("RGB")
        d = ImageDraw.Draw(img)

        # bases and intel
        for team in (0, 1):
            col = bright(ws.team_color(team))
            bp = ws.base_pos[team]
            if bp is not None:
                bx, by = px(bp[0], bp[1])
                d.rectangle((bx - r_dot, by - r_dot, bx + r_dot, by + r_dot), outline=col, width=2)
            holder = ws.intel_holder[team]
            fp = ws.intel_pos[team]
            if holder >= 0 and holder in live:
                fx, fy = px(float(live[holder][1].pos[0]), float(live[holder][1].pos[1]))
            elif fp is not None:
                fx, fy = px(fp[0], fp[1])
            else:
                continue
            d.rectangle((fx - r_dot * 0.8, fy - r_dot * 0.8, fx + r_dot * 0.8, fy + r_dot * 0.8),
                        fill=col, outline=(255, 255, 255), width=1)
        # players
        for pid, (p, ps) in live.items():
            col = bright(ws.team_color(p.team))
            cx, cy = px(float(ps.pos[0]), float(ps.pos[1]))
            if ws.intel_holder[1 - p.team] == pid:
                d.ellipse((cx - r_dot - 3, cy - r_dot - 3, cx + r_dot + 3, cy + r_dot + 3), outline=GOLD, width=2)
            d.ellipse((cx - r_dot, cy - r_dot, cx + r_dot, cy + r_dot), fill=col, outline=(255, 255, 255), width=1)
            o = ps.ori[:2]
            nn = float(np.hypot(*o))
            if nn > 1e-6:
                d.line([(cx, cy), (cx + o[0] / nn * r_dot * 2.2, cy + o[1] / nn * r_dot * 2.2)], fill=(255, 255, 255), width=1)
            if opts.names:
                d.text((cx + r_dot + 2, cy - r_dot), p.name, fill=(255, 255, 255), font=small, stroke_width=1,
                       stroke_fill=(0, 0, 0))
        # header
        mm, ss = divmod(int(T), 60)
        hh, mm = divmod(mm, 60)
        stamp_txt = f"{hh}:{mm:02d}:{ss:02d}  x{opts.speed:g}   {ws.team_names[0]} {kills[0]} - {kills[1]} {ws.team_names[1]}"
        d.rectangle((0, 0, out_w, font.size + 8 if hasattr(font, "size") else 24), fill=(0, 0, 0))
        d.text((6, 3), stamp_txt, fill=(255, 255, 255), font=font)
        yield np.asarray(img)


def _record_kill(kl, t: float, ws, tracks, marks: list, kills: list[int]) -> None:
    victim, killer, ktype, _ = kl
    if killer != victim and ktype not in (4, 5, 6):
        kpl = ws.players.get(killer)
        if kpl is not None and kpl.team in (0, 1):
            kills[kpl.team] += 1
    vt = tracks.get(victim)
    vp = vt.sample(t, not_before=ws.map_start_t) if vt else None
    if vp is None:
        return
    kx = ky = float("nan")
    if killer != victim and ktype not in (4, 5, 6):
        kt = tracks.get(killer)
        kp = kt.sample(t, not_before=ws.map_start_t) if kt else None
        if kp is not None:
            kx, ky = float(kp.pos[0]), float(kp.pos[1])
    marks.append((t, "kill", (float(vp.pos[0]), float(vp.pos[1]), kx, ky)))


def render_minimap(demo: Demo, out: str | Path, opts: MinimapOptions | None = None,
                   progress: Callable[[int, int, float], None] | None = None) -> MinimapResult:
    opts = opts or MinimapOptions()
    info: dict = {}
    gen = iter_frames(demo, opts, info)
    t_wall = time.perf_counter()
    sink = None
    frames = 0
    try:
        for frame in gen:
            if sink is None:
                sink = FrameSink(out, (frame.shape[1], frame.shape[0]), opts.fps, opts.crf)
            sink.write(frame)
            frames += 1
            if progress is not None and frames % 10 == 0:
                progress(frames, info.get("frames", frames), time.perf_counter() - t_wall)
    finally:
        if sink is not None:
            sink.close()
    if sink is None:
        raise RuntimeError("no frames produced (map never finished loading in this time range?)")
    return MinimapResult(Path(out), info["map_index"], info["t0"], info["t1"], frames,
                         time.perf_counter() - t_wall)
