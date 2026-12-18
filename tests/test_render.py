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


def test_hud_draws_player_state():
    import numpy as np
    pytest.importorskip("PIL")
    from aos_render.headless.overlay import Hud, HudInfo
    hud = Hud((320, 180))
    base = dict(t=1.0, t_rel=0.0, name="A", pid=1, team_name="Blue", team_rgb=0x0000FF,
                weapon="Rifle", tool="Gun", kills=0, status="", respawn_in=0.0, stalled=False, feed=[])
    blank = np.zeros((180, 320, 3), dtype=np.uint8)
    plain = hud.draw(blank.copy(), HudInfo(**base))
    full = hud.draw(blank.copy(), HudInfo(**base, hp=20, clip=0, reserve=30, blocks=12, grenades=1,
                                          damage=[(0.1, 90.0), (0.5, None)]))
    assert full[-30:, 200:].any() and not plain[-30:, 200:].any()   # bottom-right panel
    assert full[2, 160, 0] > 60 and full[2, 160, 1] == 0 and plain[2, 160, 0] == 0   # red edge


def test_damage_direction_from_sidecar():
    import numpy as np
    from types import SimpleNamespace
    from aos_demo.meta import Meta
    from aos_render.headless.pov import _apply_player_state
    meta = Meta({}, [{"t": 0.0, "ev": "state", "p": [[1, 100, 10, 50, 50, 3]]},
                     {"t": 1.0, "ev": "hp", "player": 1, "hp": 70, "fall": False, "src": [10.0, 20.0, 5.0]}], {})
    info = SimpleNamespace()
    pose = SimpleNamespace(pos=np.array([10.0, 10.0, 5.0]), ori=np.array([1.0, 0.0, 0.0]))
    sess = SimpleNamespace(t_join=0.0)
    _apply_player_state(info, meta.player_state(1), sess, 1.2, pose)
    assert info.hp == 70 and info.clip == 10 and info.blocks == 50
    (age, ang), = info.damage
    assert 0 < age < 1
    # attacker at +y while looking +x: AoS z points down, so +y is to the right (+90)
    assert abs(abs(ang) - 90.0) < 1e-6


def test_damage_from_straight_above_has_no_direction():
    import numpy as np
    from types import SimpleNamespace
    from aos_demo.meta import Meta
    from aos_render.headless.pov import _apply_player_state
    meta = Meta({}, [{"t": 0.0, "ev": "state", "p": [[1, 100, 10, 50, 50, 3]]},
                     {"t": 1.0, "ev": "hp", "player": 1, "hp": 40, "src": [10.1, 10.0, -4.0]}], {})
    info = SimpleNamespace()
    pose = SimpleNamespace(pos=np.array([10.0, 10.0, 5.0]), ori=np.array([1.0, 0.0, 0.0]))
    _apply_player_state(info, meta.player_state(1), SimpleNamespace(t_join=0.0), 1.1, pose)
    assert info.damage[0][1] is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_render_from_prestate_matches_fresh(tmp_path: Path):
    """A batch can replay a demo once and hand each clip a copy of the state plus a shared renderer;
    the video must be identical to a render that replays from the top."""
    import copy
    from aos_demo.state import new_state
    from aos_render.headless.gl_renderer import GLVoxelRenderer
    from aos_render.headless.pov import RenderOptions, render_pov
    d = simple_demo()
    sess = find_session(d, "Alice")
    opts = RenderOptions(fps=10, size=(160, 90), start=1.0, end=2.5, hud=False)
    render_pov(d, sess, tmp_path / "fresh.mp4", opts)
    ws, ci = new_state(d), 0
    while ci < len(d.records) and d.records[ci].t <= 0.5:
        ws.apply(d.records[ci])
        ci += 1
    r = GLVoxelRenderer(opts.size, opts.fov, opts.fog_end)
    for name in ("a.mp4", "b.mp4"):                    # the renderer is reused across clips
        render_pov(d, sess, tmp_path / name, opts, prestate=(copy.deepcopy(ws), ci), renderer=r)
    r.release()
    fresh = (tmp_path / "fresh.mp4").read_bytes()
    assert (tmp_path / "a.mp4").read_bytes() == fresh == (tmp_path / "b.mp4").read_bytes()
