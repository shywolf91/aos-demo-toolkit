from __future__ import annotations

import struct
import zlib

import numpy as np
import pytest

from aos_demo.reader import parse_demo, serialize_demo
from aos_demo.state import new_state
from aos_demo.timeline import build_tracks, find_session, list_sessions, slerp
from aos_demo.vxl import VXLMap, cube_line, decode_vxl
from tests.fixtures.synth import create_player, flat_vxl, rec, simple_demo, state_data


def test_roundtrip_bytes():
    raw = serialize_demo(simple_demo())
    assert serialize_demo(parse_demo(raw)) == raw


def test_truncated_tail_tolerated():
    raw = serialize_demo(simple_demo())
    d = parse_demo(raw[:-3])
    assert d.trailing and serialize_demo(d) == raw[:-3]


def test_flat_vxl_decode():
    solid, color = decode_vxl(flat_vxl(60, 0x123456))
    assert solid.shape == (512, 512, 64)
    assert not solid[:, :, :60].any() and solid[:, :, 60:].all()
    assert (color[:, :, 60] == 0x123456).all()


def test_state_builds_map_and_roster():
    ws = new_state(simple_demo())
    ws.apply_all(simple_demo().records[:-3])
    assert ws.map is not None and ws.map.solid[5, 5, 61]
    assert ws.players[1].name == "Alice" and ws.players[1].alive


def test_sessions_and_lookup():
    d = simple_demo()
    s = list_sessions(d)
    alice = [x for x in s if x.name == "Alice"][0]
    assert alice.pid == 1 and alice.t_left == pytest.approx(3.0)
    assert find_session(d, "alice").pid == 1
    assert find_session(d, 2).name == "Bob"
    assert find_session(d, "Bo").pid == 2
    with pytest.raises(LookupError):
        find_session(d, "Carol")


def test_pose_interpolation():
    d = simple_demo()
    tr = build_tracks(d, 0.0, 3.0)[1]
    p = tr.sample(0.5 + 1.5 / 30)
    assert p.pos[0] == pytest.approx(100.65, abs=1e-4)
    assert tr.sample(0.0) is None
    assert tr.sample(1.0, not_before=2.0) is None


def test_slerp_midpoint():
    v = slerp(np.array([1.0, 0, 0]), np.array([0, 1.0, 0]), 0.5)
    assert np.allclose(v, [np.sqrt(0.5), np.sqrt(0.5), 0])


def test_cube_line_endpoints():
    pts = cube_line(10, 10, 10, 13, 8, 11)
    assert pts[0] == (10, 10, 10) and pts[-1] == (13, 8, 11) and len(pts) == 7
    for a, b in zip(pts, pts[1:]):  # 6-connected
        assert sum(abs(p - q) for p, q in zip(a, b)) == 1


def test_cube_line_matches_pyspades_quirks():
    # Hand-traced against pyspades world_c.cpp: ties step z first, then y over x.
    assert cube_line(0, 0, 0, 1, 1, 1) == [(0, 0, 0), (0, 0, 1), (0, 1, 1), (1, 1, 1)]
    assert cube_line(5, 5, 5, 5, 5, 5) == [(5, 5, 5)]
    # Leaving the map stops the walk (x/y in [0, 512), z in [0, 64)).
    assert cube_line(0, 5, 5, -3, 5, 5) == [(0, 5, 5)]
    assert cube_line(5, 5, 62, 5, 5, 66) == [(5, 5, 62), (5, 5, 63)]
    # Lines are capped at 64 cells, dropping the endpoint.
    long = cube_line(0, 0, 10, 100, 0, 10)
    assert len(long) == 64 and long[-1] == (63, 0, 10)


def test_floating_block_drop():
    m = VXLMap(*decode_vxl(flat_vxl(60)))
    for z in range(50, 60):           # pillar on the ground
        m.set_block(10, 10, z, 0xFF0000)
    assert m.remove_block(10, 10, 58)  # cut near the base
    m.drop_floating(10, 10, 58)
    assert not m.solid[10, 10, 50:58].any() and m.solid[10, 10, 59]


def test_aos_text_codec():
    from aos_demo import text
    # Low bytes are CP-437 glyphs, not control characters; NUL terminates.
    assert text.decode(b"\x01hi\x1e\x7f\x00junk") == "☺hi▲⌂"
    assert text.decode(b"caf\x82") == "café"
    # \xff + valid UTF-8 is the UTF-8 variant; invalid UTF-8 stays CP-437.
    assert text.decode(b"\xff\xd0\x9f\x01\x09") == "П\x01\ufffd"
    assert text.decode(b"\xff\xff") == "\xa0\xa0"
    # Every byte round-trips; non-CP-437 text falls back to \xff + UTF-8.
    raw = bytes(range(1, 256))
    assert text.encode(text.decode(raw)) == raw
    assert text.encode("Привет") == b"\xff" + "Привет".encode()
    assert text.decode(text.encode("\xa0x")) == "\xa0x"


def _chunked_map(raw: bytes, piece: int = 256) -> list:
    comp = zlib.compress(raw, 9)
    out = [rec(0.1, bytes([18]) + struct.pack("<I", len(raw)))]
    out += [rec(0.1, bytes([19]) + comp[i:i + piece]) for i in range(0, len(comp), piece)]
    assert len(out) >= 3
    return out


def test_handshake_during_map_transfer():
    """Piqueserver sends HandShakeInit (31) after the first chunks; the map must survive it."""
    from aos_demo.reader import Demo
    recs = _chunked_map(flat_vxl(60))
    recs.insert(2, rec(0.15, bytes([31, 1, 2, 3, 4])))
    recs.insert(3, rec(0.15, bytes([60, 0])))
    recs += [state_data(0.2, own=7), create_player(0.5, 1, 0, (100.5, 100.5, 57.75), "Alice")]
    ws = new_state(Demo(1, 3, recs))
    ws.apply_all(recs)
    assert ws.unknown == 0 and ws.map_epoch == 1
    assert ws.map.solid[300, 300, 60] and not ws.map.solid[300, 300, 59]
    assert ws.own_pid == 7 and ws.players[1].name == "Alice"


def test_game_packet_still_ends_truncated_map():
    from aos_demo.reader import Demo
    recs = _chunked_map(flat_vxl(60))[:2] + [state_data(0.2)]
    ws = new_state(Demo(1, 3, recs))
    ws.apply_all(recs)
    assert ws._stream is None and ws.map is None and ws.unknown == 1


def test_recording_that_starts_mid_map_transfer():
    """A capture can begin halfway through a map download: the first chunks it holds have no zlib
    header. That map can't be rebuilt, but the stream must not raise, and the next map must load."""
    from aos_demo.reader import Demo
    first = _chunked_map(flat_vxl(50))
    recs = first[2:]                                   # no MapStart, no first chunk: headerless deflate data
    recs += [state_data(0.2, own=7)]
    recs += _chunked_map(flat_vxl(60))                # then a normal, complete map change
    recs += [state_data(1.2, own=7)]
    ws = new_state(Demo(1, 3, recs))
    ws.apply_all(recs)
    assert ws.map_epoch == 1
    assert ws.map.solid[300, 300, 60] and not ws.map.solid[300, 300, 59]
