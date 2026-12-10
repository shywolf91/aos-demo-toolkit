"""GPU-free (llvmpipe) backend and CPU limits."""
from __future__ import annotations

import os
import sys
import time

import numpy as np
import pytest

from aos_render.headless.backend import CpuLimiter, find_mesa_dll, is_software

moderngl = pytest.importorskip("moderngl")


def test_is_software():
    assert is_software("Gallium 0.4 on llvmpipe (LLVM 3.6, 128 bits)")
    assert is_software("llvmpipe (LLVM 15.0.7, 256 bits)")
    assert not is_software("NVIDIA GeForce RTX 4070 SUPER/PCIe/SSE2")


def test_cpu_limiter_caps_busy_loop():
    lim = CpuLimiter(cores=0.5, window=10.0)
    w0, c0 = time.perf_counter(), time.process_time()
    for _ in range(20):
        t = time.perf_counter()
        while time.perf_counter() - t < 0.01:   # 10 ms of pure CPU per "frame"
            pass
        lim.tick()
    ratio = (time.process_time() - c0) / (time.perf_counter() - w0)
    assert ratio < 0.65


def _cpu_backend_available() -> bool:
    if sys.platform == "win32":
        return find_mesa_dll() is not None
    return sys.platform.startswith("linux")


@pytest.mark.skipif(not _cpu_backend_available(),
                    reason="no Mesa llvmpipe (set AOS_MESA_DLL on Windows)")
def test_cpu_backend_matches_flat_ground():
    from aos_demo.vxl import VXLMap, decode_vxl
    from aos_render.headless.gl_renderer import GLVoxelRenderer
    from tests.fixtures.synth import flat_vxl
    r = GLVoxelRenderer((64, 36), backend="cpu", threads=2)
    assert r.backend.backend == "cpu" and is_software(r.backend.renderer)
    r.upload_map(VXLMap(*decode_vxl(flat_vxl(60, 0x00FF00))))
    img = r.draw(np.array([256.5, 256.5, 57.75]), np.array([1.0, 0, 0]), [], fog=0x0000FF)
    r.release()
    assert img[2, 32, 2] > 200 and img[2, 32, 1] < 50     # sky / fog on top
    assert img[-2, 32, 1] > 150                            # green ground at the bottom
