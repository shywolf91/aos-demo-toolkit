"""Colour and image helpers shared by the visualisations (numpy only)."""
from __future__ import annotations

import numpy as np

# inferno-like stops, dark -> bright
_HEAT_STOPS = np.array([
    (0, 0, 4), (40, 11, 84), (101, 21, 110), (159, 42, 99),
    (212, 72, 66), (245, 125, 21), (250, 193, 39), (252, 255, 164)], dtype=np.float64)

_LUT: np.ndarray | None = None


def heat_lut() -> np.ndarray:
    """(256, 3) uint8 colour ramp."""
    global _LUT
    if _LUT is None:
        x = np.linspace(0, 1, len(_HEAT_STOPS))
        xi = np.linspace(0, 1, 256)
        _LUT = np.stack([np.interp(xi, x, _HEAT_STOPS[:, c]) for c in range(3)], axis=1).astype(np.uint8)
    return _LUT


def rgb_tuple(rgb: int) -> tuple[int, int, int]:
    return (rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255


def bright(rgb: int) -> tuple[int, int, int]:
    """Team colour at full strength, lifted toward white so dark blues stay legible."""
    c = rgb_tuple(rgb)
    m = max(c)
    if m == 0:
        return (220, 220, 220)
    return tuple(min(255, int(v * 255 / m * 0.7 + 255 * 0.3)) for v in c)  # type: ignore[return-value]


def gaussian_blur(a: np.ndarray, sigma: float) -> np.ndarray:
    """Separable Gaussian blur of a 2D float array (zero padded)."""
    if sigma <= 0:
        return a.astype(np.float64)
    r = max(1, int(np.ceil(3 * sigma)))
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    k /= k.sum()
    out = a.astype(np.float64)
    for axis in (0, 1):
        pad = [(0, 0), (0, 0)]
        pad[axis] = (r, r)
        p = np.pad(out, pad)
        n = out.shape[axis]
        acc = np.zeros_like(out)
        for i, w in enumerate(k):
            acc += w * (p[i:i + n] if axis == 0 else p[:, i:i + n])
        out = acc
    return out
