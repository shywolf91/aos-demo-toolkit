"""piqueserver_recorder/scripts/demo_recorder.py against a fake Piqueserver.

The fakes produce real 0.75 packet bytes, so the output is checked with the
toolkit's own reader and WorldState rather than by byte offsets.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import struct
import types
import zlib
from pathlib import Path

import pytest

from aos_demo.meta import find_meta, load_meta
from aos_demo.reader import read_demo
from aos_demo.state import new_state
from tests.fixtures.synth import block_action, create_player, flat_vxl, state_data, world_update

_PATH = Path(__file__).resolve().parents[1] / "piqueserver_recorder" / "scripts" / "demo_recorder.py"
_spec = importlib.util.spec_from_file_location("demo_recorder", _PATH)
dr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dr)


# ---------------------------------------------------------------- fake pyspades
class _Pkt:
    def generate(self):
        return bytearray(self.raw())


class Raw(_Pkt):
    def __init__(self, data: bytes):
        self.data = data
        self.id = data[0] if data else None

    def raw(self):
        return self.data


class Broken(_Pkt):
    def raw(self):
        raise RuntimeError("cannot serialise")


class ExistingPlayer(_Pkt):
    def raw(self):
        b, g, r = self.color
        return (bytes([9]) + struct.pack("<BbBBI3B", self.player_id, self.team, self.weapon,
                                         self.tool, self.kills, b, g, r)
                + self.name.encode() + b"\0")


class MapStart(_Pkt):
    def raw(self):
        return bytes([18]) + struct.pack("<I", self.size)


class MapChunk(_Pkt):
    def raw(self):
        return bytes([19]) + self.data


class WorldUpdate(_Pkt):
    id = 2

    def raw(self):
        return bytes([2]) + b"".join(struct.pack("<3f3f", *p, *o) for p, o in self.items)


class ChatMessage(_Pkt):
    player_id = 0

    def raw(self):
        return bytes([17, self.player_id, self.chat_type]) + self.value.encode() + b"\0"


LOADERS = types.SimpleNamespace(ExistingPlayer=ExistingPlayer, MapStart=MapStart,
                                MapChunk=MapChunk, ChatMessage=ChatMessage,
                                WorldUpdate=WorldUpdate)


class IDPool:
    def __init__(self):
        self.next = 0

    def pop(self):
        self.next += 1
        return self.next - 1


class FakeServerConnection:
    """The two pyspades methods the recorder borrows, reduced to their output."""

    def _send_connection_data(self):
        self.saved_loaders = [bytearray(state_data(0.0, own=self.player_id).data)]

    def send_chat(self, value, global_message=False):
        msg = ChatMessage()
        msg.chat_type = 1 if global_message else 2
        msg.player_id = 35 if global_message else 0
        msg.value = ("[*] " if global_message else "") + value
        self.send_contained(msg)


class FakeMapGen:
    def __init__(self, vxl: bytes):
        self.data = zlib.compress(vxl, 5)

    def get_size(self):
        return 1.5 * 1024 * 1024

    def data_left(self):
        return bool(self.data)

    def read(self, size):
        out, self.data = self.data[:size], self.data[size:]
        return out


class Vec:
    def __init__(self, *v):
        self.v = v

    def get(self):
        return self.v


class BaseProtocol:
    name = "Test Server #1"
    version = 3

    max_players = 32

    def __init__(self, *args, **kwargs):
        self.connections, self.players, self.map = {}, {}, None
        self.player_ids = IDPool()
        self.map_info = types.SimpleNamespace(rot_info=types.SimpleNamespace(name="hallway"))
        self.sent = []

    def broadcast_contained(self, contained, unsequenced=False, sender=None, team=None,
                            save=False, rule=None):
        self.sent.append(contained)

    def broadcast_chat(self, message, global_message=None, sender=None, team=None):
        pass

    def update_network(self):
        pass

    def on_map_leave(self):
        pass

    def set_map(self, map_obj):
        self.map = map_obj
        self.players = {}


class FakeWeapon:
    def __init__(self):
        self.clip, self.current_stock = 10, 50

    def get_ammo(self):
        return self.clip


class SetHP:
    id = 5

    def __init__(self, hp, src=(0.0, 0.0, 0.0), fall=False):
        self.hp, self.not_fall = hp, int(not fall)
        self.source_x, self.source_y, self.source_z = src


class WeaponReload:
    id = 28

    def __init__(self, pid, clip, reserve):
        self.player_id, self.clip_ammo, self.reserve_ammo = pid, clip, reserve


class Restock:
    id = 26


class BaseConnection:
    hit_result = None

    def __init__(self, protocol, pid, name, team=0, pos=(100.0, 100.0, 50.0)):
        self.protocol, self.player_id, self.name = protocol, pid, name
        self.team = types.SimpleNamespace(id=team)
        self.weapon, self.tool, self.kills, self.hp = 0, 2, 0, 100
        self.blocks, self.grenades = 50, 3
        self.weapon_object = FakeWeapon()
        self.private = []
        self.color = (10, 20, 30)
        self.address = ("203.0.113.7", 32887)
        self.world_object = types.SimpleNamespace(position=Vec(*pos), orientation=Vec(1.0, 0.0, 0.0))

    def on_chat_sent(self, value, global_message):
        pass

    def send_contained(self, contained, sequence=False):
        self.private.append(contained)

    def on_unvalidated_hit(self, hit_amount, hit_player, kill_type, grenade):
        pass

    def on_hit(self, hit_amount, hit_player, kill_type, grenade):
        return self.hit_result

    def on_login(self, name):
        pass

    def on_disconnect(self):
        pass


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    clock, loops, shutdowns, warnings = Clock(), [], [], []
    deps = types.SimpleNamespace(
        loaders=LOADERS,
        make_color=lambda r, g, b: (b, g, r),
        ProgressiveMapGenerator=FakeMapGen,
        ServerConnection=FakeServerConnection,
        network_fps=10,
        looping_call=lambda fn, interval: loops.append(fn),
        add_shutdown=shutdowns.append,
        clock=clock,
        utcnow=lambda: datetime.datetime(2026, 12, 10, 14, 3, 22, tzinfo=datetime.timezone.utc),
        info=lambda msg: None,
        warn=warnings.append,
        command=None,
    )

    def build(**opts):
        opts.setdefault("directory", str(tmp_path))
        opts.setdefault("min_players", 1)
        opts.setdefault("ups", 10)
        P, C = dr.make_classes(BaseProtocol, BaseConnection, dr.Settings(**opts), deps)
        return P(), C

    env = types.SimpleNamespace(clock=clock, loops=loops, shutdowns=shutdowns,
                                warnings=warnings, build=build, dir=tmp_path)
    yield env
    for fn in shutdowns:        # stop writer threads even when a test fails
        fn()


def join(proto, C, pid, name, team=0, pos=(100.0, 100.0, 50.0)):
    conn = C(proto, pid, name, team, pos)
    proto.connections[pid] = proto.players[pid] = conn
    return conn


def ticks(proto, clock, n, ups=10):
    """n beats of the recorder's own loop (Settings ups, default 10 in these tests)."""
    for _ in range(n):
        clock.t += 1.0 / ups
        proto.demo_recorder.beat()


def finish(env):
    for fn in env.shutdowns:
        fn()
    env.shutdowns.clear()


# ---------------------------------------------------------------------- tests
def test_full_map_cycle(env):
    proto, C = env.build()
    proto.set_map(flat_vxl())
    assert proto.demo_recorder.rec is None            # nobody connected yet
    alice = join(proto, C, 1, "Alice", pos=(100.5, 100.5, 57.75))
    env.loops[0]()                                     # periodic: starts recording
    rec = proto.demo_recorder.rec
    assert rec is not None and rec.loading

    # During the map transfer: state changes are queued, positions dropped.
    proto.broadcast_contained(Raw(world_update(0, {1: (1, 2, 3, 1, 0, 0)}).data), unsequenced=True)
    proto.broadcast_contained(Raw(block_action(0, 1, 0, 5, 5, 61).data), save=True)
    ticks(proto, env.clock, 30)
    assert not rec.loading

    bob = join(proto, C, 2, "Bob", team=1, pos=(110.5, 100.5, 57.75))
    proto.broadcast_contained(Raw(create_player(0, 2, 1, (110.5, 100.5, 57.75), "Bob").data), save=True)
    proto.broadcast_contained(Raw(world_update(0, {1: (100.5, 100.5, 57.75, 1, 0, 0),
                                                    2: (110.5, 100.5, 57.75, -1, 0, 0)}).data))
    proto.broadcast_contained(Raw(b"\x0e\x01\x02\x03\x04"), rule=lambda p: True)   # per-player
    proto.broadcast_contained(Broken())                # recorder error must not reach the server
    assert isinstance(proto.sent[-1], Broken) and env.warnings

    alice.on_chat_sent("hello all", True)
    bob.on_chat_sent("team only", False)
    proto.broadcast_chat("server says hi", True)
    alice.on_unvalidated_hit(49, bob, 0, None)
    alice.on_hit(49, bob, 0, None)
    alice.hit_result = False                           # a script cancels this one
    alice.on_hit(25, bob, 1, None)
    env.clock.t += 5
    env.loops[0]()                                     # flush

    # Map change: the first file closes, a new one starts at once.
    proto.on_map_leave()
    proto.set_map(flat_vxl(50))
    assert proto.demo_recorder.rec is not None
    ticks(proto, env.clock, 30)
    finish(env)

    names = ["2026-12-10_14-03-22Z_Test_Server_1_hallway.demo",
             "2026-12-10_14-03-22Z_Test_Server_1_hallway-2.demo"]
    assert sorted(p.name for p in env.dir.glob("*.demo")) == sorted(names)
    demos = [env.dir / n for n in names]
    assert not list(env.dir.glob("*.part"))

    demo = read_demo(demos[0])
    ids = [r.pid for r in demo.records]
    assert demo.file_version == 1 and demo.aos_version == 3 and not demo.trailing
    first_state = ids.index(15)
    assert ids[0] == 18 and set(ids[1:first_state - 1]) == {19} and ids[first_state - 1] == 9
    assert ids[first_state + 1] == 13                  # queued BlockAction follows StateData
    assert 2 not in ids[:first_state]                  # no WorldUpdate before the keyframe
    assert 14 not in ids                               # rule= packet skipped
    assert ids.count(17) == 3
    assert all(a.t <= b.t for a, b in zip(demo.records, demo.records[1:]))

    ws = new_state(demo)
    ws.apply_all(demo.records)
    ws.finish_map()
    assert ws.own_pid == 33
    assert ws.map is not None and ws.map.solid[200, 200, 60] and not ws.map.solid[200, 200, 59]
    assert ws.players[1].name == "Alice" and ws.players[2].name == "Bob"

    meta = json.loads(demos[0].with_name(demos[0].stem + ".meta.json").read_text())
    assert meta["header"]["viewer_id"] == 33 and meta["header"]["map"] == "hallway"
    hits = [e for e in meta["events"] if e["ev"] in ("hit_raw", "hit")]
    assert [(e["ev"], e.get("accepted")) for e in hits] == [("hit_raw", None), ("hit", True), ("hit", False)]
    assert hits[0]["dist"] == 10.0 and hits[0]["shooter"] == 1 and hits[0]["victim"] == 2
    s = meta["summary"]
    assert s["end_reason"] == "map_change" and s["complete"] is True
    assert s["dropped_while_loading"] == 1 and s["skipped_rule"] == 1 and s["chat"] == 3
    assert s["hits"] == 2 and s["hits_raw"] == 1

    index = [json.loads(line) for line in (env.dir / "index.jsonl").read_text().splitlines()]
    assert [i["file"] for i in index] == [p.name for p in demos]
    assert index[1]["end_reason"] == "shutdown"
    assert len(index[0]["sha256"]) == 64 and index[0]["bytes"] == demos[0].stat().st_size


def test_no_ips_unless_enabled(env):
    proto, C = env.build()
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    env.loops[0]()
    c2 = join(proto, C, 2, "Bob")
    c2.on_login("Bob")
    finish(env)
    meta = json.loads(next(env.dir.glob("*.meta.json")).read_text())
    login = [e for e in meta["events"] if e["ev"] == "login"][0]
    assert login["name"] == "Bob" and "ip" not in login


def test_split_on_max_length_and_stop_when_empty(env):
    proto, C = env.build(max_length=1)
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    env.loops[0]()
    env.clock.t += 61
    env.loops[0]()                                     # split
    proto.connections.clear()
    env.loops[0]()                                     # empty: stop
    assert proto.demo_recorder.rec is None
    finish(env)
    index = [json.loads(line) for line in (env.dir / "index.jsonl").read_text().splitlines()]
    assert [i["end_reason"] for i in index] == ["max_length", "empty"]


def test_min_players_gate(env):
    proto, C = env.build(min_players=2)
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    env.loops[0]()
    assert proto.demo_recorder.rec is None
    join(proto, C, 2, "Bob")
    env.loops[0]()
    assert proto.demo_recorder.rec is not None


def test_backlog_closes_recording(env):
    proto, C = env.build(max_buffer_mb=1)
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    env.loops[0]()
    ticks(proto, env.clock, 30)
    proto.demo_recorder.rec.buf += bytes(2 * 1024 * 1024)
    env.loops[0]()
    assert proto.demo_recorder.rec is None
    finish(env)
    assert json.loads((env.dir / "index.jsonl").read_text())["end_reason"] == "disk_backlog"


def test_admin_command(env):
    proto, C = env.build()
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    r = proto.demo_recorder
    assert r.command("status").startswith("Not recording")
    assert r.command("on") == "Demo recording on." and r.rec is not None
    assert r.command("split") == "Started a new demo file."
    assert r.command("off") == "Demo recording off." and r.rec is None
    env.loops[0]()
    assert r.rec is None                               # stays off


def test_recovers_crashed_part_files(env, tmp_path):
    (tmp_path / "old.demo.part").write_bytes(struct.pack("<BB", 1, 3) + struct.pack("<fH", 0.5, 2) + b"\x14\x01")
    (tmp_path / "old.meta.jsonl.part").write_text('{"t":0,"ev":"header","map":"x"}\n{"t":1,"ev":"hi')
    proto, _ = env.build()
    proto.demo_recorder.writer.drain()
    assert (tmp_path / "old.demo").exists() and not (tmp_path / "old.demo.part").exists()
    meta = json.loads((tmp_path / "old.meta.json").read_text())
    assert meta["header"]["map"] == "x" and meta["events"] == []
    assert json.loads((tmp_path / "index.jsonl").read_text())["end_reason"] == "recovered"


@pytest.mark.parametrize("vid", [0, 31, 34, 35, 128, 255])
def test_viewer_id_rejected(vid):
    with pytest.raises(ValueError):
        dr.Settings(viewer_id=vid)


@pytest.mark.parametrize("vid", [32, 33, 127])
def test_viewer_id_accepted(vid):
    assert dr.Settings(viewer_id=vid).viewer_id == vid


def test_unknown_option_rejected():
    with pytest.raises(TypeError):
        dr.Settings(directroy="x")


def test_player_state_sidecar(env):
    proto, C = env.build()
    proto.set_map(flat_vxl())
    alice = join(proto, C, 1, "Alice", pos=(100.0, 100.0, 50.0))
    env.loops[0]()
    ticks(proto, env.clock, 30)                        # map sent; first state sample at t=0
    alice.weapon_object.clip = 7                       # fired 3 shots
    alice.send_contained(SetHP(60, src=(110.0, 100.0, 50.0)))
    alice.hp = 60
    ticks(proto, env.clock, 6)                         # next sample picks up clip 7
    alice.send_contained(WeaponReload(1, 10, 47))
    alice.weapon_object.clip, alice.weapon_object.current_stock = 10, 47
    alice.send_contained(SetHP(45, fall=True))
    alice.hp = 45
    ticks(proto, env.clock, 6)
    alice.send_contained(Restock())
    alice.hp, alice.blocks = 100, 50
    ticks(proto, env.clock, 6)
    assert len(alice.private) == 4                     # the server still sent everything
    finish(env)

    demo_path = next(env.dir.glob("*.demo"))
    meta = load_meta(find_meta(demo_path))
    kinds = [e["ev"] for e in meta.events]
    assert {"state", "hp", "reload", "restock"} <= set(kinds)
    assert meta.summary["hp_events"] == 2 and meta.summary["state_rows"] >= 3
    first = meta.events_of("state")[0]
    assert first["p"] == [[1, 100, 10, 50, 50, 3]]     # full snapshot at the start

    ps = meta.player_state(1)
    hp_ev = meta.events_of("hp")
    t_hit, t_fall = hp_ev[0]["t"], hp_ev[1]["t"]
    snap = ps.at(t_hit)
    assert snap.hp == 60 and snap.blocks == 50 and snap.grenades == 3
    assert ps.at(t_fall).hp == 45 and ps.at(t_fall).clip == 10 and ps.at(t_fall).reserve == 47
    assert [(d.lost, d.src, d.fall) for d in ps.damage] == [(40, (110.0, 100.0, 50.0), False),
                                                            (15, None, True)]
    assert ps.at(meta.events_of("restock")[0]["t"]).hp == 100
    assert ps.at(t_hit, not_before=t_hit + 0.01).hp is None   # id reused by someone else
    assert meta.player_state(9) is None


def test_player_state_can_be_disabled(env):
    proto, C = env.build(player_state=False)
    proto.set_map(flat_vxl())
    alice = join(proto, C, 1, "Alice")
    env.loops[0]()
    ticks(proto, env.clock, 30)
    alice.send_contained(SetHP(60))
    finish(env)
    meta = load_meta(find_meta(next(env.dir.glob("*.demo"))))
    assert not meta.events_of("state", "hp")


def test_demo_folder_deleted_while_running(env):
    import shutil
    proto, C = env.build()
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    proto.demo_recorder.writer.drain()
    shutil.rmtree(env.dir)                             # an operator clears old demos
    env.loops[0]()
    ticks(proto, env.clock, 30)
    finish(env)
    assert len(list(env.dir.glob("*.demo"))) == 1 and (env.dir / "index.jsonl").exists()


# ------------------------------------------------- merged from demorec.py ideas
def _wu_positions(demo):
    """[(t, {pid: (x, y, z)})] for every WorldUpdate in a demo (0.75 layout)."""
    out = []
    for r in demo.records:
        if r.pid == 2:
            n = (len(r.data) - 1) // 24
            rows = {i: struct.unpack_from("<3f", r.data, 1 + 24 * i) for i in range(n)}
            out.append((r.t, {i: p for i, p in rows.items() if any(p)}))
    return out


def test_own_world_updates_when_server_sends_none(env):
    """aloha's customups sends WorldUpdates per player, never as a broadcast."""
    proto, C = env.build(ups=20)
    proto.set_map(flat_vxl())
    alice = join(proto, C, 1, "Alice", pos=(100.0, 101.0, 50.0))
    join(proto, C, 3, "Spec", team=-1)
    proto.players[3].team.spectator = True
    env.loops[0]()
    ticks(proto, env.clock, 40, ups=20)                # map sent, then 20 own updates/s
    alice.world_object.position = Vec(120.0, 101.0, 50.0)
    ticks(proto, env.clock, 20, ups=20)
    finish(env)
    demo = read_demo(next(env.dir.glob("*.demo")))
    wus = _wu_positions(demo)
    assert len(wus) >= 30
    assert all(len(r.data) == 1 + 24 * 4 for r in demo.records if r.pid == 2)   # ids 0..3
    assert wus[0][1] == {1: (100.0, 101.0, 50.0)}      # spectator and empty slots are zero
    assert wus[-1][1] == {1: (120.0, 101.0, 50.0)}
    meta = load_meta(find_meta(next(env.dir.glob("*.demo"))))
    assert meta.summary["own_world_updates"] == len(wus) and meta.summary["server_world_updates"] == 0


def test_auto_prefers_server_world_updates(env):
    proto, C = env.build(ups=20)
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    env.loops[0]()
    wu = Raw(world_update(0, {1: (5, 6, 7, 1, 0, 0)}).data)
    for i in range(60):                                # server broadcasts at 10 Hz
        if i % 2 == 0:
            proto.broadcast_contained(wu, unsequenced=True)
        ticks(proto, env.clock, 1, ups=20)
    s = proto.demo_recorder.rec.stats
    assert s["own_world_updates"] == 0 and s["server_world_updates"] > 0
    ticks(proto, env.clock, 40, ups=20)                # server stops sending: fall back
    assert s["own_world_updates"] > 0


def test_world_updates_server_and_own_modes(env):
    proto, C = env.build(world_updates="server")
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    env.loops[0]()
    ticks(proto, env.clock, 60)
    assert proto.demo_recorder.rec.stats["own_world_updates"] == 0
    finish(env)

    proto, C = env.build(world_updates="own")
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    proto.demo_recorder.periodic()
    ticks(proto, env.clock, 30)
    proto.broadcast_contained(Raw(world_update(0, {1: (5, 6, 7, 1, 0, 0)}).data))
    s = proto.demo_recorder.rec.stats
    assert s["skipped_server_world_updates"] == 1 and s["own_world_updates"] > 0


def test_pool_viewer_id(env):
    proto, C = env.build(viewer_id="pool")
    assert proto.demo_recorder.viewer_id == 0 and proto.max_players == 31
    assert proto.player_ids.pop() == 1                 # players never get the viewer's id
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    env.loops[0]()
    ticks(proto, env.clock, 30)
    finish(env)
    demo = read_demo(next(env.dir.glob("*.demo")))
    ws = new_state(demo)
    ws.apply_all(demo.records)
    assert ws.own_pid == 0


def test_compress_and_aloha_file_names(env):
    proto, C = env.build(compress=True, file_name="{date}_{time}_{ip_num}_{port}")
    proto.ip, proto.port = "1.2.3.4", 32887
    proto.set_map(flat_vxl())
    join(proto, C, 1, "Alice")
    env.loops[0]()
    ticks(proto, env.clock, 30)
    finish(env)
    gz = env.dir / "2026-12-10_14-03-22_67305985_32887.demo.gz"
    assert gz.exists() and not list(env.dir.glob("*.part")) and not list(env.dir.glob("*.demo"))
    demo = read_demo(gz)
    assert demo.aos_version == 3 and not demo.trailing and demo.records[0].pid == 18
    meta = load_meta(find_meta(gz))
    s = meta.summary
    assert s["file"] == gz.name and s["bytes"] == gz.stat().st_size and s["raw_bytes"] > s["bytes"]
    import hashlib
    assert s["sha256"] == hashlib.sha256(gz.read_bytes()).hexdigest()


def test_recover_crashed_part_with_compress(env, tmp_path):
    (tmp_path / "old.demo.part").write_bytes(struct.pack("<BB", 1, 3) + struct.pack("<fH", 0.5, 2) + b"\x14\x01")
    proto, _ = env.build(compress=True)
    proto.demo_recorder.writer.drain()
    assert read_demo(tmp_path / "old.demo.gz").records[0].pid == 20


def test_keep_days_prunes_old_files(env, tmp_path):
    import os
    import time as _time
    old = _time.time() - 10 * 86400
    for name in ("a.demo", "a.meta.json", "b.demo.gz", "index.jsonl"):
        (tmp_path / name).write_bytes(b"x")
        os.utime(tmp_path / name, (old, old))
    (tmp_path / "new.demo").write_bytes(b"x")
    proto, _ = env.build(keep_days=7)
    proto.demo_recorder.writer.drain()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["index.jsonl", "new.demo"]
    (tmp_path / "live.demo.part").write_bytes(b"x")    # a recording in progress
    os.utime(tmp_path / "live.demo.part", (old, old))
    dr.prune_old(str(tmp_path), 7, lambda m: None)
    assert (tmp_path / "live.demo.part").exists()


@pytest.mark.parametrize("bad", [{"world_updates": "both"}, {"file_name": "{nope}"},
                                 {"viewer_id": "pools"}])
def test_bad_new_options_rejected(bad):
    with pytest.raises(ValueError):
        dr.Settings(**bad)
