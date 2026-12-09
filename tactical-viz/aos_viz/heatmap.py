"""Heatmaps over a top-down map: movement, kill zones, sniper nests, digging, building, grief.

All grids are (W, W) float arrays indexed ``[x, y]`` (map resolution, ``bin`` = 1).
Heuristics are labelled as such: ``nests`` is "long-range kills by a nearly
stationary shooter", ``grief`` is "destroyed a block placed by the destroyer's
own team" -- candidates for review, not verdicts.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from aos_demo.vxl import W

from .colors import gaussian_blur, heat_lut
from .events import Epoch, Events

KINDS = ("movement", "kills", "nests", "digging", "building", "grief")

TITLES = {
    "movement": "Player movement",
    "kills": "Kill zones (victim positions)",
    "nests": "Sniper nests (long-range kills from a stationary shooter)",
    "digging": "Digging (blocks destroyed)",
    "building": "Building (blocks placed)",
    "grief": "Grief candidates (own-team blocks destroyed)",
}


@dataclass(slots=True)
class Filter:
    epoch: int
    t0: float = float("-inf")
    t1: float = float("inf")
    team: int | None = None        # 0 / 1, None = both
    pid: int | None = None
    min_nest_dist: float = 50.0    # blocks
    max_nest_speed: float = 1.0    # blocks/s


def _splat(grid: np.ndarray, x: np.ndarray, y: np.ndarray, w: np.ndarray | None = None) -> None:
    ix = np.floor(x).astype(np.int64)
    iy = np.floor(y).astype(np.int64)
    ok = (ix >= 0) & (ix < W) & (iy >= 0) & (iy < W)
    np.add.at(grid, (ix[ok], iy[ok]), 1.0 if w is None else w[ok])


def build_grid(ev: Events, kind: str, f: Filter) -> tuple[np.ndarray, int]:
    """Return ``(grid, n_events)`` for one heatmap kind."""
    if kind not in KINDS:
        raise ValueError(f"unknown heatmap kind {kind!r}; expected one of {KINDS}")
    g = np.zeros((W, W))
    n = 0
    if kind == "movement":
        p = ev.poses
        if len(p):
            m = (p[:, 6] == f.epoch) & (p[:, 0] >= f.t0) & (p[:, 0] <= f.t1)
            if f.team is not None:
                m &= p[:, 2] == f.team
            if f.pid is not None:
                m &= p[:, 1] == f.pid
            _splat(g, p[m, 3].astype(np.float64), p[m, 4].astype(np.float64))
            n = int(m.sum())
    elif kind in ("kills", "nests"):
        xs, ys = [], []
        for k in ev.kills:
            if k.epoch != f.epoch or not (f.t0 <= k.t <= f.t1) or k.killer == k.victim:
                continue
            if f.team is not None and k.killer_team != f.team:
                continue
            if f.pid is not None and k.killer != f.pid:
                continue
            if kind == "kills":
                if not np.isnan(k.vx):
                    xs.append(k.vx); ys.append(k.vy)
            elif (not np.isnan(k.kx) and not np.isnan(k.vx) and k.distance >= f.min_nest_dist
                  and k.killer_speed <= f.max_nest_speed):
                xs.append(k.kx); ys.append(k.ky)
        _splat(g, np.asarray(xs), np.asarray(ys))
        n = len(xs)
    else:
        b = ev.blocks
        if len(b):
            m = (b[:, 1] == f.epoch) & (b[:, 0] >= f.t0) & (b[:, 0] <= f.t1)
            m &= b[:, 4] == (0 if kind == "building" else 1)
            if kind == "grief":
                m &= b[:, 5] == 1
            if f.team is not None:
                m &= b[:, 3] == f.team
            if f.pid is not None:
                m &= b[:, 2] == f.pid
            _splat(g, b[m, 6], b[m, 7])
            n = int(m.sum())
    return g, n


def render_heatmap(base: np.ndarray, grid: np.ndarray, sigma: float = 3.0, title: str = "",
                   n: int | None = None, scale: int = 2, dim: float = 0.5) -> np.ndarray:
    """Composite a blurred heat grid over a dimmed top-down map; returns uint8 RGB.

    ``base`` is the (512, 512, 3) top-down image (row = y); ``scale`` enlarges the output.
    """
    from PIL import Image, ImageDraw, ImageFont

    heat = gaussian_blur(grid, sigma).T                         # -> [y, x]
    nz = heat[heat > 1e-9]
    v = np.zeros_like(heat)
    if nz.size:
        v = np.clip(heat / max(np.percentile(nz, 99.5), 1e-9), 0, 1)
    v = v ** 0.7
    lut = heat_lut()
    col = lut[(v * 255).astype(np.uint8)].astype(np.float64)
    alpha = (np.clip(v * 1.6, 0, 1) * 0.9)[..., None]
    out = base.astype(np.float64) * dim * (1 - alpha) + col * alpha
    img = Image.fromarray(np.clip(out, 0, 255).astype(np.uint8))
    if scale != 1:
        img = img.resize((img.width * scale, img.height * scale), Image.BICUBIC)
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.load_default(size=max(12, 7 * scale))
    except TypeError:                                           # Pillow < 10.1
        font = ImageFont.load_default()
    label = title if n is None else f"{title}  (n={n})"
    d.rectangle((0, 0, img.width, 10 * scale + 8), fill=(0, 0, 0))
    d.text((6, 3), label, fill=(255, 255, 255), font=font)
    # colour bar
    bw = 120 * scale // 2
    bar = np.tile(lut[np.linspace(0, 255, bw).astype(int)][None, :, :], (6, 1, 1))
    img.paste(Image.fromarray(bar), (img.width - bw - 8, img.height - 14))
    return np.asarray(img)


def top_players(ev: Events, kind: str, f: Filter, limit: int = 10) -> list[tuple[str, int]]:
    """Who contributed most to a block / kill based heatmap (for the CLI summary)."""
    from collections import Counter
    c: Counter[str] = Counter()
    if kind in ("kills", "nests"):
        for k in ev.kills:
            if k.epoch == f.epoch and f.t0 <= k.t <= f.t1 and k.killer != k.victim:
                if kind == "nests" and not (not np.isnan(k.vx) and k.distance >= f.min_nest_dist
                                            and k.killer_speed <= f.max_nest_speed):
                    continue
                c[k.killer_name] += 1
    elif kind in ("digging", "building", "grief"):
        b = ev.blocks
        for row, name in zip(b, ev.block_names):
            if row[1] != f.epoch or not (f.t0 <= row[0] <= f.t1):
                continue
            if row[4] != (0 if kind == "building" else 1) or (kind == "grief" and row[5] != 1):
                continue
            c[name] += 1
    return c.most_common(limit)
