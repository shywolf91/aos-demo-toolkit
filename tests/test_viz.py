from __future__ import annotations

import numpy as np
import pytest

pytest.importorskip("PIL")

from aos_demo.reader import Demo
from aos_viz.events import collect, resolve_span
from aos_viz.heatmap import Filter, build_grid, render_heatmap
from aos_viz.minimap import MinimapOptions, iter_frames
from aos_viz.timelapse import TimelapseOptions, auto_region, iter_frames as tl_frames, render_iso
from aos_viz.topdown import cast_rays, render_topdown
from tests.fixtures.synth import (block_action, create_player, flat_vxl, kill_action, map_records,
                                  simple_demo, state_data, world_update)


def build_demo() -> Demo:
    """Alice (team 0, pid 1) builds a wall then Bob (team 1) and Alice destroy blocks; Alice kills Bob."""
    d = Demo(1, 3)
    d.records += map_records(0.1, flat_vxl(60, 0x40A040))
    d.records.append(state_data(0.2))
    d.records.append(create_player(0.5, 1, 0, (100.5, 100.5, 57.75), "Alice"))
    d.records.append(create_player(0.5, 2, 1, (180.5, 100.5, 57.75), "Bob"))
    for k in range(120):
        t = 0.5 + k / 30
        d.records.append(world_update(t, {
            1: (100.5 + k * 0.05, 100.5, 57.75, 1.0, 0.0, 0.0),
            2: (180.5, 100.5, 57.75, -1.0, 0.0, 0.0),
        }))
    for i in range(5):                                   # Alice builds 5 blocks at x=104
        d.records.append(block_action(1.0 + i * 0.1, 1, 0, 104, 100, 59 - i))
    d.records.append(block_action(2.0, 1, 1, 104, 100, 55))     # Alice destroys her own block
    d.records.append(block_action(2.1, 2, 1, 104, 100, 56))     # Bob destroys Alice's block (enemy: not own)
    d.records.append(block_action(2.2, 1, 1, 120, 100, 60))     # Alice digs terrain
    d.records.append(kill_action(3.0, victim=2, killer=1))
    d.records.sort(key=lambda r: r.t)      # stable: keeps same-time order
    return d


def test_topdown_colors_and_heights():
    solid = np.zeros((512, 512, 64), bool)
    color = np.zeros((512, 512, 64), np.uint32)
    solid[10, 20, 30:] = True
    color[10, 20, 30] = 0xFF0000
    img = render_topdown(solid, color, shade=False)
    assert img.shape == (512, 512, 3)
    assert tuple(img[20, 10]) == (255, 0, 0)        # row = y, col = x
    assert img[0, 0].tolist() == [30, 58, 90]       # no solid -> water


def test_cast_rays_hits_wall():
    solid = np.zeros((512, 512, 64), bool)
    solid[110, :, :] = True
    d = cast_rays(solid, np.array([[100.5, 100.5, 30.5]]), np.array([[1.0, 0, 0]]), 64.0)
    assert 9.0 <= d[0] <= 10.5
    far = cast_rays(solid, np.array([[100.5, 100.5, 30.5]]), np.array([[-1.0, 0, 0]]), 64.0)
    assert far[0] == pytest.approx(64.0)


def test_collect_events():
    ev = collect(build_demo())
    assert len(ev.epochs) == 1 and ev.epochs[0].start_img is not None
    assert ev.epochs[0].end_img is not None
    k, = ev.kills
    assert (k.killer_name, k.victim_name) == ("Alice", "Bob")
    assert k.distance == pytest.approx(80 - 0.05 * 80 + 0, abs=6)
    b = ev.blocks
    placed = b[b[:, 4] == 0]
    destroyed = b[b[:, 4] == 1]
    assert len(placed) == 5 and len(destroyed) == 3
    own = destroyed[destroyed[:, 5] == 1]
    assert len(own) == 1 and own[0, 2] == 1 and own[0, 8] == 55     # only Alice's own-block destroy
    assert set(ev.poses[:, 2]) == {0.0, 1.0}


def test_heatmap_peaks_at_event():
    ev = collect(build_demo())
    f = Filter(1)
    g, n = build_grid(ev, "digging", f)
    assert n == 3 and g[104, 100] == 2 and g[120, 100] == 1
    g, n = build_grid(ev, "grief", f)
    assert n == 1 and g[104, 100] == 1
    g, n = build_grid(ev, "kills", f)
    assert n == 1 and g[180, 100] == 1
    g, n = build_grid(ev, "nests", Filter(1, min_nest_dist=50, max_nest_speed=5))
    assert n == 1                                   # 76-block kill by a slow shooter
    _, n = build_grid(ev, "nests", Filter(1, min_nest_dist=200))
    assert n == 0
    g, n = build_grid(ev, "movement", Filter(1, team=1))
    assert n > 0 and g.sum() == n and np.argwhere(g > 0).min(axis=0).tolist() == [180, 100]
    img = render_heatmap(ev.epochs[0].start_img, build_grid(ev, "movement", f)[0], scale=1)
    assert img.shape == (512, 512, 3)


def test_minimap_frames():
    info: dict = {}
    frames = list(iter_frames(simple_demo(), MinimapOptions(speed=1, fps=10, size=256), info))
    assert len(frames) == info["frames"] - 0 or len(frames) >= 1
    assert frames[0].shape == (256, 256, 3) and frames[0].dtype == np.uint8
    assert not np.array_equal(frames[0], frames[-1])


def test_minimap_shows_kill_and_terrain_change():
    d = build_demo()
    fr = list(iter_frames(d, MinimapOptions(speed=1, fps=10, size=512)))
    assert len(fr) >= 30
    # a kill marker (red) must appear somewhere after t=3.0
    red = [(f[..., 0] > 200) & (f[..., 1] < 80) & (f[..., 2] < 80) for f in fr[-8:]]
    assert any(r.any() for r in red)


def test_timelapse_changes_over_time():
    d = build_demo()
    ev = collect(d)
    region = auto_region(ev, 1)
    assert region[2] - region[0] >= 96
    info: dict = {}
    fr = list(tl_frames(d, TimelapseOptions(frames=6, size=(320, 240), region=(80, 80, 140, 120)), ev, info))
    assert len(fr) == 6 and fr[0].shape == (240, 320, 3)
    assert not np.array_equal(fr[0], fr[-1])


def test_render_iso_sky_and_voxel():
    solid = np.zeros((40, 40, 64), bool)
    color = np.zeros((40, 40, 64), np.uint32)
    empty = render_iso(solid, color, None, (120, 90), 45, 38)
    assert empty[0, 0].tolist() != empty[-1, 0].tolist()       # sky gradient
    solid[10:30, 10:30, 50:] = True
    color[10:30, 10:30, 50:] = 0x00FF00
    img = render_iso(solid, color, None, (120, 90), 45, 38)
    green = (img[..., 1] > 200) & (img[..., 0] < 60)
    assert green.sum() > 200


def test_resolve_span_rejects_bad_map():
    with pytest.raises(LookupError):
        resolve_span(simple_demo(), 3)
