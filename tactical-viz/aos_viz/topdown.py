"""Top-down colour rendering of a VXL map plus a vectorised voxel ray cast."""
from __future__ import annotations

import numpy as np

from aos_demo.vxl import H, W

WATER = np.array([30, 58, 90], dtype=np.float64)


def render_topdown(solid: np.ndarray, color: np.ndarray, shade: bool = True) -> np.ndarray:
    """(512, 512, 3) uint8 image, row = y, column = x.

    Each column shows its highest solid voxel (smallest z), hill-shaded from the
    north-west. Columns with no solid voxel are water.
    """
    has = solid.any(axis=2)
    top = solid.argmax(axis=2)                                   # [x, y]
    xs, ys = np.meshgrid(np.arange(W), np.arange(W), indexing="ij")
    c = color[xs, ys, top].astype(np.uint32)
    rgb = np.stack([(c >> 16) & 255, (c >> 8) & 255, c & 255], axis=-1).astype(np.float64)
    if shade:
        up = np.where(has, (H - 1) - top, 0).astype(np.float64)   # z is inverted: up = 63 - z
        d = up - np.roll(up, (1, 1), axis=(0, 1))
        rgb *= np.clip(1.0 + 0.07 * d, 0.55, 1.4)[..., None]
    rgb = np.where(has[..., None], rgb, WATER)
    return np.clip(rgb, 0, 255).astype(np.uint8).transpose(1, 0, 2).copy()


def cast_rays(solid: np.ndarray, origins: np.ndarray, dirs: np.ndarray,
              max_dist: float = 64.0, step: float = 0.5) -> np.ndarray:
    """Distance from each origin along each (unit) direction to the first solid voxel.

    Leaving the map in x/y or dipping below the water line counts as a hit.
    Returns ``max_dist`` where nothing is hit. Inputs are (n, 3) in AoS coordinates.
    """
    n = len(origins)
    if n == 0:
        return np.zeros(0)
    s = np.arange(step, max_dist + step / 2, step)
    pts = origins[:, None, :] + dirs[:, None, :] * s[None, :, None]       # (n, K, 3)
    ix = np.floor(pts[..., 0]).astype(np.int64)
    iy = np.floor(pts[..., 1]).astype(np.int64)
    iz = np.floor(pts[..., 2]).astype(np.int64)
    inb = (ix >= 0) & (ix < W) & (iy >= 0) & (iy < W)
    zin = (iz >= 0) & (iz < H)
    sol = solid[np.clip(ix, 0, W - 1), np.clip(iy, 0, W - 1), np.clip(iz, 0, H - 1)] & inb & zin
    hit = sol | ~inb | (iz >= H)
    any_hit = hit.any(axis=1)
    first = hit.argmax(axis=1)
    return np.where(any_hit, s[first], max_dist)
