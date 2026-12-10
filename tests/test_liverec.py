"""Tests for the live recorder client (live-recorder/aos_liverec).

ENet runs against a fake server on a loopback UDP socket; the range coder is
checked against a datagram the C ENet library compressed (synthetic payload
from a local test server). The demo sink is checked with aos_demo: files
parse, and a keyframed split rebuilds the same live map and roster.
"""
from __future__ import annotations

import hashlib
import json
import random
import socket
import struct
import time
from pathlib import Path

import numpy as np
import pytest

from aos_demo.meta import load_meta
from aos_demo.reader import read_demo
from aos_demo.state import new_state
from aos_liverec import enet as E
from aos_liverec import rangecoder
from aos_liverec.client import Recorder, Settings, _Conn, client_string, parse_address
from aos_liverec.identity import MAX_NAME, NameGenerator, make_profile
from aos_liverec.sink import DemoSink, compact
from tests.fixtures.synth import (block_action, create_player, flat_vxl, kill_action, map_records,
                                  player_left, state_data, weapon_input, world_update)

# A datagram body compressed by C ENet 1.3.17 (pyenet) and its plaintext's digest.
C_ENET_Z = bytes.fromhex(
    "867a829685ad2241ee7366492f4cf2036bffc358b8366a90d31138b4f4723bb5ddf3a561961919e1a8734d544f5c"
    "0dc87e0dc2c5ada7c21b9b9af88e8bf19bcae12c134c7645167ea7fe14874fe3fcc28b9b23f95cd034bb366768c6"
    "5b64e9733aa2ed12f78ea06491c242969ddd89f4fcd43da13b2f")
C_ENET_D_LEN = 775
C_ENET_D_SHA256 = "37e370140bc84adfc92d9871959eef117a2c9989fcba8703e3d39c7512888693"


# ------------------------------------------------------------- range coder
def test_rangecoder_matches_c_enet():
    d = rangecoder.decompress(C_ENET_Z, 4092)
    assert d is not None and len(d) == C_ENET_D_LEN
    assert hashlib.sha256(d).hexdigest() == C_ENET_D_SHA256
    # the port is exact both ways: compressing gives C's bytes back
    assert rangecoder.compress(d, len(d)) == C_ENET_Z


@pytest.mark.parametrize("seed", range(4))
def test_rangecoder_roundtrip(seed):
    rng = random.Random(seed)
    alphabet = bytes(rng.sample(range(256), rng.randint(2, 256)))
    data = bytes(rng.choice(alphabet) for _ in range(rng.randint(1, 20000)))   # long: model resets
    z = rangecoder.compress(data, 1 << 20)
    assert rangecoder.decompress(z, 1 << 20) == data


def test_rangecoder_limits():
    assert rangecoder.compress(bytes(range(256)), 10) is None       # would not shrink
    z = rangecoder.compress(b"a" * 500, 1000)
    assert rangecoder.decompress(z, 100) is None                    # output over limit
    assert rangecoder.decompress(b"", 100) is None


# --------------------------------------------------------------- ENet peer
class FakeServer:
    """Just enough of an ENet server to drive one client peer."""

    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self.client = None
        self.acked: list[tuple[int, int]] = []
        self.received: list[tuple[int, int, int, bytes]] = []   # (cmd, ch, seq, raw)
        self.sessions: set[int] = set()

    def pump(self, peer, seconds=0.3, until=None):
        events = []
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            events += peer.service(0.01)
            try:
                dgram, addr = self.sock.recvfrom(65535)
            except (socket.timeout, ConnectionResetError, OSError):
                dgram = None
            if dgram:
                self.client = addr
                self._parse(dgram)
            if until and until(events):
                break
        return events

    def _parse(self, dgram):
        (raw,) = struct.unpack_from(">H", dgram)
        h = 4 if raw & E.HEADER_FLAG_SENT_TIME else 2
        if (raw & 0xFFF) != E.MAX_PEER_ID:
            self.sessions.add((raw >> 12) & 3)
        body = dgram[h:]
        if raw & E.HEADER_FLAG_COMPRESSED:
            body = rangecoder.decompress(body, 4096)
        pos = 0
        while pos + 4 <= len(body):
            cmd, ch, seq = struct.unpack_from(">BBH", body, pos)
            size = E.COMMAND_SIZES[cmd & 0x0F]
            extra = 0
            if cmd & 0x0F == E.SEND_RELIABLE:
                extra = struct.unpack_from(">H", body, pos + 4)[0]
            raw_cmd = body[pos:pos + size + extra]
            if cmd & 0x0F == E.ACKNOWLEDGE:
                self.acked.append((ch, struct.unpack_from(">H", body, pos + 4)[0]))
            self.received.append((cmd, ch, seq, raw_cmd))
            pos += size + extra

    def send(self, *cmds, compress=False, session=1):
        body = b"".join(cmds)
        flags = E.HEADER_FLAG_SENT_TIME
        if compress:
            body = rangecoder.compress(body, 4096)
            flags |= E.HEADER_FLAG_COMPRESSED
        hdr = struct.pack(">HH", 0 | (session << 12) | flags, 1234)
        self.sock.sendto(hdr + body, self.client)

    def close(self):
        self.sock.close()


def reliable(seq, data, ch=0):
    return struct.pack(">BBHH", E.SEND_RELIABLE | E.FLAG_ACKNOWLEDGE, ch, seq, len(data)) + data


def unreliable(rel, unrel, data, ch=0):
    return struct.pack(">BBHHH", E.SEND_UNRELIABLE, ch, rel, unrel, len(data)) + data


def fragment(seq, start, count, number, total, offset, data):
    return (struct.pack(">BBHHHIIII", E.SEND_FRAGMENT | E.FLAG_ACKNOWLEDGE, 0, seq, start,
                        len(data), count, number, total, offset) + data)


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.close()


def connect(server, peer):
    peer.connect()
    server.pump(peer, 0.5, until=lambda ev: any(r[0] & 0x0F == E.CONNECT for r in server.received))
    cmd = next(r for r in server.received if r[0] & 0x0F == E.CONNECT)
    raw = cmd[3]
    assert cmd[0] == E.CONNECT | E.FLAG_ACKNOWLEDGE and cmd[1] == 0xFF and len(raw) == 48
    fields = struct.unpack_from(">HBBIIIIIIIII", raw, 4)
    data = struct.unpack_from(">I", raw, 44)[0]
    verify = (struct.pack(">BBHHBBIIIIIIII", E.VERIFY_CONNECT | E.FLAG_ACKNOWLEDGE, 0xFF, 1,
                          7, 1, 2, 1400, 32768, 1, 0, 0, fields[8], fields[9], fields[10])
              + raw[40:44])                 # connectID echoed raw
    server.send(verify, session=0)
    events = server.pump(peer, 0.5, until=lambda ev: any(e.kind == E.EV_CONNECT for e in ev))
    return fields, data, events


def test_enet_connect_receive_disconnect(server):
    params = E.ConnectParams(incoming_bandwidth=100000, outgoing_bandwidth=100000)
    peer = E.Peer(("127.0.0.1", server.port), 3, params)
    fields, data, events = connect(server, peer)
    assert data == 3                                    # AoS version in CONNECT data
    assert fields[0] == 0 and fields[1:3] == (0xFF, 0xFF)
    assert fields[4] == 4096                             # window from 100000 B/s, as C ENet
    assert fields[6:8] == (100000, 100000)
    assert [e.kind for e in events] == [E.EV_CONNECT] and peer.state == "connected"
    assert (0xFF, 1) in server.acked                     # VERIFY_CONNECT acked

    server.send(reliable(2, b"second"))                  # out of order: held
    server.send(reliable(1, b"first"))
    server.send(unreliable(3, 1, b"after third"))        # waits for reliable 3
    server.send(reliable(3, b"third"))
    big = bytes(range(256)) * 12                          # 3072 bytes in 3 fragments
    for n in (2, 0, 1):
        server.send(fragment(4 + n, 4, 3, n, len(big), n * 1024, big[n * 1024:(n + 1) * 1024]))
    server.send(reliable(7, b"compressed " * 40), compress=True)
    server.send(reliable(1, b"first"))                    # duplicate: acked, not delivered
    server.send(unreliable(7, 1, b"u1"), unreliable(7, 1, b"u1 again"), unreliable(7, 2, b"u2"))
    events = server.pump(peer, 1.0, until=lambda ev: sum(e.kind == E.EV_RECEIVE for e in ev) >= 8)
    got = [e.data for e in events if e.kind == E.EV_RECEIVE]
    assert got == [b"first", b"second", b"third", b"after third", big, b"compressed " * 40,
                   b"u1", b"u2"]
    acked = {s for ch, s in server.acked if ch == 0}
    assert {1, 2, 3, 4, 5, 6, 7} <= acked
    assert server.sessions == {2}                         # client uses the session it was given

    peer.send(b"\x11hello")                               # a reliable send reaches the server
    server.pump(peer, 0.3)
    sent = [r for r in server.received if r[0] & 0x0F == E.SEND_RELIABLE]
    assert sent and sent[-1][3][6:] == b"\x11hello"

    server.send(struct.pack(">BBHI", E.DISCONNECT | E.FLAG_ACKNOWLEDGE, 0xFF, 2, 10))
    events = server.pump(peer, 0.5, until=lambda ev: any(e.kind == E.EV_DISCONNECT for e in ev))
    assert [e.data for e in events if e.kind == E.EV_DISCONNECT] == [10]
    assert peer.state == "disconnected"
    peer.close()


def test_enet_connect_timeout(server, monkeypatch):
    peer = E.Peer(("127.0.0.1", server.port), 3)
    peer.connect()
    peer.connect_started -= 11                           # pretend 11 s passed with no VERIFY
    events = peer.service(0.01)
    assert [(e.kind, e.data) for e in events] == [(E.EV_DISCONNECT, E.DISCONNECT_TIMEOUT)]
    peer.close()


# ---------------------------------------------------------------- identity
def test_profiles_answer_like_the_real_clients():
    os_ = make_profile("openspades")
    assert os_.handshake_reply(bytes([31]) + struct.pack("<I", 42)) == bytes([32]) + struct.pack("<I", 42)
    assert os_.version_reply(bytes([33])) == b"\x22o\x00\x01\x05Windows 10\x00"
    assert client_string(os_) == "OpenSpades v0.1.5 on Windows 10"
    # OpenSpades only claims extensions the server offered (and it implements: 192)
    assert os_.ext_reply(bytes([60, 2, 0xC1, 1, 0xC2, 1])) == bytes([60, 0])
    assert os_.ext_reply(bytes([60, 1, 192, 1])) == bytes([60, 1, 192, 1])
    join = os_.join_packet(5, "SilentFox")
    assert join[:12] == struct.pack("<BBbBBI3B", 9, 0, -1, 0, 2, 0, 0, 0, 0)
    assert join[12:] == b"SilentFox".ljust(16, b"\0")

    vox = make_profile("voxlap")
    assert vox.handshake_reply(bytes([31, 42, 0, 0, 0])) is None
    assert vox.version_reply(bytes([33])) is None and vox.ext_reply(bytes([60, 0])) is None
    assert client_string(vox) == "Probably Voxlap v0.75 on Windows"
    assert vox.join_packet(5, "abc")[1] == 5 and vox.join_packet(5, "abc").endswith(b"abc\0")

    bs = make_profile("betterspades", os_info="BetterSpades (Linux) 1234abc")
    assert bs.version_reply(bytes([33])) == b"\x22B\x00\x01\x05BetterSpades (Linux) 1234abc\x00"
    assert bs.ext_reply(bytes([60, 0])) == bytes([60, 4, 0x00, 1, 0xC0, 1, 0xC1, 1, 0xC2, 1])

    enhanced = os_.version_enhanced(bytes([33, 0, 1]))
    assert len(enhanced) == 2 and enhanced[1].startswith(enhanced[0])
    with pytest.raises(ValueError):
        make_profile("nope")


def test_names_are_plausible_unique_and_remembered(tmp_path):
    hist = tmp_path / "names.txt"
    gen = NameGenerator(hist, rng=random.Random(1))
    names = [gen.generate() for _ in range(300)]
    assert len({n.lower() for n in names}) == 300
    assert all(3 <= len(n) <= MAX_NAME and n.isascii() and n.isprintable() for n in names)
    again = NameGenerator(hist, rng=random.Random(1))       # same seed, but history blocks reuse
    assert not {again.generate().lower() for _ in range(50)} & {n.lower() for n in names}

    listed = tmp_path / "list.txt"
    listed.write_text("# comment\nAlpha\nBravo\n", encoding="utf-8")
    g2 = NameGenerator(tmp_path / "h2.txt", listed, rng=random.Random(2))
    assert {g2.generate(), g2.generate()} == {"Alpha", "Bravo"}
    assert g2.generate() not in ("Alpha", "Bravo")           # list used up: generated names
    assert g2.generate(avoid={"x"}) != ""


def test_parse_address():
    assert parse_address("aos://16777343:32887") == ("127.0.0.1", 32887)
    assert parse_address("aos://16777343") == ("127.0.0.1", 32887)
    assert parse_address("example.org:1234") == ("example.org", 1234)
    assert parse_address("10.0.0.2") == ("10.0.0.2", 32887)


# -------------------------------------------------------------------- sink
def _session_records():
    """A short map: download, StateData (we are pid 0), two players, edits."""
    t = 0.1
    recs = map_records(t, flat_vxl())
    recs.append(state_data(0.3, own=0))
    recs.append(create_player(0.4, 0, -1, (0, 0, 0), "Watcher"))
    recs.append(create_player(0.5, 1, 0, (100.5, 100.5, 57.75), "Alice"))
    recs.append(create_player(0.5, 2, 1, (110.5, 100.5, 57.75), "Bob"))
    recs.append(create_player(0.5, 3, 1, (120.5, 100.5, 57.75), "Carol"))
    for k in range(30):
        recs.append(world_update(0.6 + k / 30, {1: (100.5, 100.5, 57.75, 1, 0, 0)}))
    recs.append(block_action(1.0, 1, 0, 100, 100, 59))       # build
    recs.append(block_action(1.1, 2, 1, 120, 120, 60))       # dig
    recs.append(weapon_input(1.2, 1, 1))
    recs.append(weapon_input(1.3, 1, 0))
    recs.append(kill_action(1.4, 2, 1))                      # Bob dies ...
    recs.append(create_player(1.9, 2, 1, (110.5, 100.5, 57.75), "Bob"))   # ... and respawns
    recs.append(kill_action(2.0, 1, 2))                      # Alice dies, stays dead
    recs.append(player_left(2.1, 3))                          # Carol leaves
    recs.append(block_action(2.2, 2, 0, 130, 130, 59))
    return recs


def _run_sink(sink, recs, start, until=None):
    for r in recs:
        if until is not None and r.t > until:
            break
        sink.record(start + r.t, r.data)
        sink.tick(start + r.t)


def test_compact_keeps_what_a_keyframe_needs():
    recs = [r.data for r in _session_records() if r.data[0] in (9, 12, 13, 16, 20, 4)]
    out = compact(recs)
    kills = [d for d in out if d[0] == 16]
    assert kills == [kill_action(0, 1, 2).data]               # Bob respawned: his death goes
    assert [d for d in out if d[0] == 4] == [weapon_input(0, 1, 0).data]   # latest only
    assert all(not (d[0] == 12 and d[1] == 3) for d in out)   # Carol's spawn before she left
    assert player_left(0, 3).data in out                      # but the leave stays
    assert sum(d[0] == 13 for d in out) == 3                  # every block edit stays


def test_sink_keyframed_split_rebuilds_live_state(tmp_path):
    sink = DemoSink(tmp_path, "test server", 3, max_minutes=0, sidecar=True)
    t0 = 1000.0
    sink.connected(t0, {"server": "test", "address": "127.0.0.1:1", "name": "Watcher"})
    recs = _session_records()
    _run_sink(sink, recs, t0, until=2.15)
    sink.record(t0 + 2.12, bytes([17, 1, 0]) + b"chat is not kept\0")
    sink.split(t0 + 2.15, "manual")
    _run_sink(sink, [r for r in recs if r.t > 2.15], t0)
    sink.record(t0 + 2.5, world_update(0, {2: (110.5, 100.5, 57.75, 1, 0, 0)}).data)
    sink.shutdown()

    demos = sorted(tmp_path.glob("*.demo"))
    assert len(demos) == 2 and all("test-server" in p.name for p in demos)
    first, second = (read_demo(p) for p in demos)
    assert first.records[0].data[0] == 18 and first.records[0].t == pytest.approx(0.1)

    live = new_state(first)
    live.apply_all(first.records)
    kf = [r for r in second.records if r.t == 0.0]
    assert not any(r.data[0] in (2, 17) for r in kf)          # no world updates or chat
    rebuilt = new_state(second)
    rebuilt.apply_all(kf)
    rebuilt.finish_map()
    assert np.array_equal(rebuilt.map.solid, live.map.solid)
    assert np.array_equal(rebuilt.map.color[live.map.solid], live.map.color[live.map.solid])
    assert {p: (v.name, v.team) for p, v in rebuilt.players.items()} == \
           {p: (v.name, v.team) for p, v in live.players.items()}
    assert rebuilt.own_pid == 0

    meta = json.loads(demos[1].with_name(demos[1].name[:-5] + ".meta.json").read_text())
    assert meta["header"]["keyframe_records"] == len(kf)
    assert meta["header"]["start_reason"] == "manual"
    m = load_meta(demos[0].with_name(demos[0].name[:-5] + ".meta.json"))
    assert m.summary["end_reason"] == "split: manual" and m.demo_file == demos[0].name
    index = [json.loads(ln) for ln in (tmp_path / "index.jsonl").read_text().splitlines()]
    assert [i["file"] for i in index] == [p.name for p in demos]


def test_sink_map_change_time_split_pause_and_gzip(tmp_path):
    sink = DemoSink(tmp_path, "srv", 3, max_minutes=1 / 60, compress=True, sidecar=False)
    t0 = 50.0
    sink.connected(t0, {"name": "x"})
    _run_sink(sink, _session_records(), t0)                    # map 1, 2.2 s: splits at 1 s, 2 s
    sink.pause(t0 + 3, "few players")
    _run_sink(sink, [r for r in _session_records() if r.t < 0.5], t0 + 4)   # map 2 while paused
    sink.resume(t0 + 6, "players")
    sink.record(t0 + 6.5, world_update(0, {1: (1, 2, 3, 1, 0, 0)}).data)
    sink.disconnected(t0 + 7, "kicked")
    sink.record(t0 + 8, bytes([2]))                            # after disconnect: not written
    sink.shutdown()

    files = sorted(tmp_path.glob("*.demo.gz"))
    assert len(files) == 4 and not list(tmp_path.glob("*.meta.json"))
    index = [json.loads(ln) for ln in (tmp_path / "index.jsonl").read_text().splitlines()]
    assert [i["start_reason"] for i in index] == ["connect", "time", "time", "players"]
    assert [i["end_reason"] for i in index] == ["split: time", "split: time", "few players",
                                                "kicked"]
    import gzip
    last = read_demo_bytes(gzip.decompress(files[-1].read_bytes()))
    assert last.records[0].data[0] == 18 and last.records[-1].data[0] == 2
    assert not list(tmp_path.glob("*.part")) and not list(tmp_path.glob(".*.part"))


def read_demo_bytes(raw):
    from aos_demo.reader import parse_demo
    return parse_demo(raw)


# ------------------------------------------------------------------ client
class FakePeer:
    def __init__(self):
        self.sent: list[bytes] = []
        self.rtt, self.rtt_var, self.state = 0.05, 0.01, "connected"

    def send(self, data, channel=0, reliable=True):
        self.sent.append(data)

    def disconnect(self, data=0):
        self.state = "disconnecting"


def test_recorder_joins_spectator_and_answers_handshake(tmp_path):
    s = Settings("127.0.0.1", 1, label="t", out_dir=tmp_path, join_delay=(1.0, 1.0),
                 min_players=1, empty_grace=5.0, max_minutes=0,
                 name_history=tmp_path / "names.txt")
    rec = Recorder(s)
    c = _Conn(FakePeer(), make_profile("openspades"), "Watcher", 0.0)
    rec._connected(c, 10.0)

    rec._packet(c, 10.1, map_records(0, flat_vxl())[0].data)
    rec._packet(c, 10.2, bytes([31]) + struct.pack("<I", 42))
    rec._packet(c, 10.3, bytes([33]))
    rec._packet(c, 10.4, bytes([60, 1, 0xC1, 1]))
    for r in map_records(0, flat_vxl())[1:]:
        rec._packet(c, 10.5, r.data)
    rec._packet(c, 11.0, state_data(0, own=4).data)
    assert c.peer.sent == [bytes([32]) + struct.pack("<I", 42),
                           b"\x22o\x00\x01\x05Windows 10\x00", bytes([60, 0])]
    rec._timers(c, 11.5)
    assert len(c.peer.sent) == 3                            # waits join_delay like a person
    rec._timers(c, 12.1)
    join = c.peer.sent[-1]
    assert join[0] == 9 and struct.unpack_from("<b", join, 2)[0] == -1
    assert join[12:].rstrip(b"\0") == b"Watcher"

    rec._packet(c, 12.3, create_player(0, 4, 0, (1, 2, 3), "Watcher1").data)   # forced onto a team
    assert c.name == "Watcher1"
    rec._timers(c, 16.0)
    assert c.peer.sent[-1] == bytes([29, 4, 0xFF])          # ChangeTeam back to spectator
    rec._packet(c, 16.5, create_player(0, 4, -1, (0, 0, 0), "Watcher1").data)
    assert c.team == -1 and c.team_fix_at is None

    # nobody else on the server: pause after the grace period, resume when someone joins
    rec._timers(c, 17.0)
    rec._timers(c, 22.5)
    assert rec.sink.paused
    rec._packet(c, 23.0, create_player(0, 1, 0, (5, 5, 5), "Alice").data)
    rec._timers(c, 23.1)
    assert not rec.sink.paused

    # map change: rejoin spectator after the new StateData
    rec._packet(c, 30.0, map_records(0, flat_vxl())[0].data)
    assert not c.joined
    for r in map_records(0, flat_vxl())[1:]:
        rec._packet(c, 30.1, r.data)
    rec._packet(c, 30.5, state_data(0, own=4).data)
    rec._timers(c, 31.6)
    assert c.joined and c.peer.sent[-1][0] == 9
    rec.sink.disconnected(32.0, "test")
    rec.sink.shutdown()
    assert len(list(tmp_path.glob("t/*.demo")) + list(tmp_path.glob("*.demo"))) >= 2
    assert "Watcher1" in (tmp_path / "names.txt").read_text()


def test_backoff_policy(tmp_path):
    rec = Recorder(Settings("127.0.0.1", 1, out_dir=tmp_path, reconnect_min=5, reconnect_max=60,
                            banned_retry=999))
    try:
        assert rec._backoff(1, 0) == 999                     # banned
        assert 30 * 0.7 <= rec._backoff(4, 0) <= 60 * 1.3     # full: at least 30 s
        rec.failures = 0
        first = rec._backoff(0, 0)
        assert 5 * 0.7 <= first <= 5 * 1.3
        for _ in range(10):
            d = rec._backoff(0, 0)
        assert d <= 60 * 1.3
        rec._backoff(0, 500)                                 # long session resets the count
        assert rec.failures == 1
    finally:
        rec.sink.shutdown()
