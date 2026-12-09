"""Isometric 3D voxel time-lapse: watch forts being built and destroyed.

An orthographic, z-buffered point-splat renderer in pure numpy. Only exposed
voxels are drawn. Between two frames, voxels added are tinted yellow-green and
voxels removed are drawn as red ghosts, so changes stand out even at high speed.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

import numpy as np

from aos_demo.reader import Demo
from aos_demo.state import new_state
from aos_demo.vxl import H, W

from .events import Events, resolve_span
from .video import FrameSink, even

SKY_TOP = np.array([120, 160, 210], np.float64)
SKY_BOT = np.array([200, 220, 240], np.float64)
ADD_TINT = np.array([200, 255, 90], np.float64)
GHOST = np.array([235, 60, 45], np.float64)


@dataclass(slots=True)
class TimelapseOptions:
    fps: float = 24.0
    frames: int = 240                 # frames across the time range
    size: tuple[int, int] = (960, 720)
    map_index: int | None = None
    start: float | None = None
    end: float | None = None
    region: tuple[int, int, int, int] | None = None   # x0, y0, x1, y1 (blocks); default: auto
    max_region: int = 160             # auto region side limit (blocks), for speed
    yaw: float = 45.0                 # degrees; 45 = classic isometric
    pitch: float = 38.0               # degrees above the horizon
    orbit: float = 0.0                # extra degrees of yaw over the whole clip
    highlight: bool = True
    players: bool = True              # draw live players as team-coloured figures
    crf: int = 20


@dataclass(slots=True)
class TimelapseResult:
    out: Path
    map_index: int
    region: tuple[int, int, int, int]
    t_start: float
    t_end: float
    frames: int
    seconds: float


def auto_region(ev: Events, epoch: int, max_side: int = 160, pad: int = 12, min_side: int = 96,
                t0: float = float("-inf"), t1: float = float("inf")) -> tuple[int, int, int, int]:
    """Bounding box (2nd..98th percentile) of block activity on one map, clamped to the map."""
    b = ev.blocks
    m = (b[:, 1] == epoch) & (b[:, 0] >= t0) & (b[:, 0] <= t1) if len(b) else np.zeros(0, bool)
    if not m.any():
        return (W // 2 - min_side // 2, W // 2 - min_side // 2, W // 2 + min_side // 2, W // 2 + min_side // 2)
    xs, ys = b[m, 6], b[m, 7]
    lo_x, hi_x = np.percentile(xs, [2, 98])
    lo_y, hi_y = np.percentile(ys, [2, 98])
    cx, cy = (lo_x + hi_x) / 2, (lo_y + hi_y) / 2
    sx = min(max(hi_x - lo_x + 2 * pad, min_side), max_side)
    sy = min(max(hi_y - lo_y + 2 * pad, min_side), max_side)
    x0 = int(np.clip(cx - sx / 2, 0, W - sx))
    y0 = int(np.clip(cy - sy / 2, 0, W - sy))
    return x0, y0, int(x0 + sx), int(y0 + sy)


def _exposed(solid: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Solid voxels with at least one empty 6-neighbour. Crop edges (x/y) and the bottom count as solid."""
    s = solid
    up = np.zeros_like(s); up[:, :, 1:] = s[:, :, :-1]            # z-1 (above): empty at z=0
    dn = np.ones_like(s);  dn[:, :, :-1] = s[:, :, 1:]
    xm = np.ones_like(s);  xm[1:] = s[:-1]
    xp = np.ones_like(s);  xp[:-1] = s[1:]
    ym = np.ones_like(s);  ym[:, 1:] = s[:, :-1]
    yp = np.ones_like(s);  yp[:, :-1] = s[:, 1:]
    e = s & ~(up & dn & xm & xp & ym & yp)
    return e, up


def render_iso(solid: np.ndarray, color: np.ndarray, prev_solid: np.ndarray | None,
               size: tuple[int, int], yaw: float, pitch: float, highlight: bool = True,
               max_ghosts: int = 40000, markers: tuple[np.ndarray, np.ndarray] | None = None) -> np.ndarray:
    """Render a crop (``solid``/``color`` shaped (w, h, 64)) to an RGB image.

    ``markers`` = (eye positions (n, 3) in crop coordinates, rgb (n, 3)) draws players on top.
    The camera framing depends only on the crop box, so it is identical in every frame."""
    from PIL import Image, ImageDraw
    w_img, h_img = size
    gy = np.linspace(0, 1, h_img)[:, None, None]
    img = (SKY_TOP * (1 - gy) + SKY_BOT * gy) * np.ones((1, w_img, 1))
    img = img.astype(np.float64)

    ex, above_solid = _exposed(solid)
    xs, ys, zs = np.nonzero(ex)
    if highlight and prev_solid is not None:
        removed = prev_solid & ~solid
        rx, ry, rz = np.nonzero(removed)
        if len(rx) > max_ghosts:
            sel = np.random.default_rng(0).choice(len(rx), max_ghosts, replace=False)
            rx, ry, rz = rx[sel], ry[sel], rz[sel]
        added = ex & ~prev_solid
        is_add = added[xs, ys, zs]
    else:
        rx = ry = rz = np.zeros(0, np.int64)
        is_add = np.zeros(len(xs), bool)

    pts_x = np.concatenate([xs, rx]).astype(np.float64)
    pts_y = np.concatenate([ys, ry]).astype(np.float64)
    pts_z = np.concatenate([zs, rz]).astype(np.float64)
    if len(pts_x) == 0:
        pts_x = pts_y = pts_z = np.zeros(0)

    top = np.concatenate([~above_solid[xs, ys, zs], np.ones(len(rx), bool)])
    c = color[xs, ys, zs].astype(np.uint32)
    rgb = np.stack([(c >> 16) & 255, (c >> 8) & 255, c & 255], axis=1).astype(np.float64)
    rgb *= np.where(top, 1.0, 0.72)[:len(xs), None]
    if highlight:
        rgb[is_add] = rgb[is_add] * 0.35 + ADD_TINT * 0.65
    gh = np.broadcast_to(GHOST * 0.9, (len(rx), 3))
    rgb = np.concatenate([rgb, gh])

    # orthographic projection; height h = 63 - z
    cw, ch = solid.shape[0] / 2, solid.shape[1] / 2
    ya, pa = np.radians(yaw), np.radians(pitch)

    def project(px_, py_, pz_):
        a = (px_ - cw) * np.cos(ya) - (py_ - ch) * np.sin(ya)          # screen right
        b = (px_ - cw) * np.sin(ya) + (py_ - ch) * np.cos(ya)          # away from camera
        hgt = (H - 1) - pz_
        return a, hgt * np.cos(pa) + b * np.sin(pa), b * np.cos(pa) - hgt * np.sin(pa)   # right, up, depth(far=+)

    # fit the whole crop box (not the data) into the frame so the camera never jitters
    bx = np.array([0, solid.shape[0]] * 4, float)
    by = np.array([0, 0, solid.shape[1], solid.shape[1]] * 2, float)
    bz = np.array([0] * 4 + [H - 1] * 4, float)
    ca, cu, _ = project(bx, by, bz)
    scale = min(w_img * 0.96 / (ca.max() - ca.min() + 2), h_img * 0.96 / (cu.max() - cu.min() + 2))
    mid_a, mid_u = (ca.max() + ca.min()) / 2, (cu.max() + cu.min()) / 2

    def to_screen(a, u):
        return (a - mid_a) * scale + w_img / 2, h_img / 2 - (u - mid_u) * scale

    a, up, depth = project(pts_x, pts_y, pts_z)
    sx, sy = to_screen(a, up)

    sw = max(1, int(np.ceil(scale * 1.45)))
    sh = max(1, int(np.ceil(scale * 1.05)) + 1)
    order = np.argsort(-depth, kind="stable")                           # far -> near; last write wins
    sx, sy, rgb = sx[order], sy[order], rgb[order]
    ix = np.floor(sx - sw / 2).astype(np.int64)
    iy = np.floor(sy - sh / 2).astype(np.int64)
    out = img.astype(np.uint8)
    if len(sx) == 0:
        return _draw_markers(out, markers, project, to_screen, scale)
    col8 = np.clip(rgb, 0, 255).astype(np.uint8)
    for dy in range(sh):
        yy = iy + dy
        oky = (yy >= 0) & (yy < h_img)
        for dx in range(sw):
            xx = ix + dx
            ok = oky & (xx >= 0) & (xx < w_img)
            out[yy[ok], xx[ok]] = col8[ok]
    return _draw_markers(out, markers, project, to_screen, scale)


def _draw_markers(out: np.ndarray, markers, project, to_screen, scale: float) -> np.ndarray:
    if markers is None or len(markers[0]) == 0:
        return out
    from PIL import Image, ImageDraw
    pos, rgb = markers
    im = Image.fromarray(out)
    d = ImageDraw.Draw(im)
    r = max(5.0, scale * 2.6)
    for (x, y, z), c in zip(pos, rgb):
        fx, fy = to_screen(*project(np.array([x]), np.array([y]), np.array([z + 2.25]))[:2])
        hx, hy = to_screen(*project(np.array([x]), np.array([y]), np.array([z - 0.3]))[:2])
        col = tuple(int(v) for v in c)
        d.line([(fx[0], fy[0]), (hx[0], hy[0])], fill=col, width=max(3, int(r * 0.7)))
        d.ellipse((hx[0] - r, hy[0] - r, hx[0] + r, hy[0] + r), fill=col, outline=(255, 255, 255), width=1)
    return np.asarray(im)


def iter_frames(demo: Demo, opts: TimelapseOptions | None = None, ev: Events | None = None,
                info: dict | None = None) -> Iterator[np.ndarray]:
    """Yield RGB frames. ``ev`` (from :func:`events.collect`) is needed only to auto-pick the region."""
    from PIL import Image, ImageDraw

    opts = opts or TimelapseOptions()
    map_index, t0, t1 = resolve_span(demo, opts.map_index, opts.start, opts.end)
    if opts.region is not None:
        region = opts.region
    elif ev is not None:
        region = auto_region(ev, map_index, opts.max_region, t0=t0, t1=t1)
    else:
        raise ValueError("pass region= or ev= so the viewed area can be chosen")
    x0, y0, x1, y1 = region
    size = even(opts.size)
    if info is not None:
        info.update(map_index=map_index, t0=t0, t1=t1, region=region, frames=opts.frames, size=size)

    ws = new_state(demo)
    recs = demo.records
    n = len(recs)
    ci = 0
    while ci < n and recs[ci].t <= t0:
        ws.apply(recs[ci])
        ci += 1

    from aos_demo.timeline import build_tracks

    from .colors import bright
    from .minimap import _font
    tracks = build_tracks(demo, t0, t1) if opts.players else {}
    font = _font(max(12, size[1] // 32))
    prev = None
    for k in range(opts.frames):
        T = t0 + (t1 - t0) * (k + 1) / opts.frames
        while ci < n and recs[ci].t <= T:
            ws.apply(recs[ci])
            ci += 1
        if ws.map is None:
            continue
        ws.map.pop_dirty()
        solid = ws.map.solid[x0:x1, y0:y1, :]
        color = ws.map.color[x0:x1, y0:y1, :]
        yaw = opts.yaw + opts.orbit * k / max(1, opts.frames - 1)
        markers = None
        if tracks:
            pos, cols = [], []
            for pid, p in ws.players.items():
                tr = tracks.get(pid)
                if tr is None or not p.alive or p.team not in (0, 1):
                    continue
                ps = tr.sample(T, not_before=ws.map_start_t)
                if ps is None or not (x0 <= ps.pos[0] < x1 and y0 <= ps.pos[1] < y1):
                    continue
                pos.append((ps.pos[0] - x0, ps.pos[1] - y0, ps.pos[2]))
                cols.append(bright(ws.team_color(p.team)))
            markers = (np.array(pos).reshape(-1, 3), np.array(cols).reshape(-1, 3))
        frame = render_iso(solid, color, prev, size, yaw, opts.pitch, opts.highlight, markers=markers)
        prev = solid.copy()
        img = Image.fromarray(frame)
        d = ImageDraw.Draw(img)
        mm, ss = divmod(int(T), 60)
        hh, mm = divmod(mm, 60)
        d.rectangle((0, 0, size[0], size[1] // 20 + 10), fill=(0, 0, 0))
        d.text((6, 3), f"{hh}:{mm:02d}:{ss:02d}   map {map_index}   region {x0},{y0}-{x1},{y1}", fill=(255, 255, 255), font=font)
        yield np.asarray(img)


def render_timelapse(demo: Demo, out: str | Path, opts: TimelapseOptions | None = None,
                     ev: Events | None = None,
                     progress: Callable[[int, int, float], None] | None = None) -> TimelapseResult:
    opts = opts or TimelapseOptions()
    info: dict = {}
    t_wall = time.perf_counter()
    sink = None
    frames = 0
    try:
        for frame in iter_frames(demo, opts, ev, info):
            if sink is None:
                sink = FrameSink(out, (frame.shape[1], frame.shape[0]), opts.fps, opts.crf)
            sink.write(frame)
            frames += 1
            if progress is not None and frames % 5 == 0:
                progress(frames, opts.frames, time.perf_counter() - t_wall)
    finally:
        if sink is not None:
            sink.close()
    if sink is None:
        raise RuntimeError("no frames produced (map never finished loading in this time range?)")
    return TimelapseResult(Path(out), info["map_index"], info["region"], info["t0"], info["t1"], frames,
                           time.perf_counter() - t_wall)
