from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from aos_demo.timeline import find_session
from tests.fixtures.synth import simple_demo

moderngl = pytest.importorskip("moderngl")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_render_stops_at_disconnect(tmp_path: Path):
    from aos_render.headless.pov import RenderOptions, render_pov
    d = simple_demo()
    res = render_pov(d, find_session(d, "Alice"), tmp_path / "a.mp4",
                     RenderOptions(fps=10, size=(160, 90)))
    assert res.end_reason == "player disconnected"
    assert res.t_end == pytest.approx(3.0)
    assert (tmp_path / "a.mp4").stat().st_size > 0


def test_horizon_sky_up():
    """Looking along +x from above flat ground: sky on top, ground at bottom."""
    import numpy as np
    from aos_demo.vxl import VXLMap, decode_vxl
    from aos_render.headless.gl_renderer import GLVoxelRenderer
    from tests.fixtures.synth import flat_vxl
    r = GLVoxelRenderer((64, 36))
    r.upload_map(VXLMap(*decode_vxl(flat_vxl(60, 0x00FF00))))
    img = r.draw(np.array([256.5, 256.5, 57.75]), np.array([1.0, 0, 0]), [], fog=0x0000FF)
    r.release()
    assert img[2, 32, 2] > 200 and img[2, 32, 1] < 50      # top row = fog/sky (blue)
    assert img[-2, 32, 1] > 150                             # bottom row = green ground


@pytest.mark.skipif(not os.environ.get("AOS_SAMPLES_DIR"), reason="AOS_SAMPLES_DIR not set")
def test_real_sample_sessions():
    from aos_demo.reader import read_demo
    from aos_demo.timeline import list_sessions
    p = Path(os.environ["AOS_SAMPLES_DIR"]) / "observer-44b554fe7201e540408ba49ce6d4fd0e.demo"
    if not p.exists():
        pytest.skip("sample missing")
    s = {x.name: x for x in list_sessions(read_demo(p))}
    assert s["Luccs"].t_left is not None and s["AoS Observer"].poses == 0
