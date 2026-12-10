"""
demo_recorder: server-side ``.demo`` recorder for vanilla Piqueserver (AoS 0.75).

Records what a spectator would see into aos_replay v1 ``.demo`` files, one
file per map (and per ``max_length`` minutes), plus a ``.meta.json`` sidecar
with every HitPacket the server received, player HP/ammo, joins and leaves.
The recorder is not a connection: it sends nothing and, by default, takes no
player slot.

Install
-------
Copy this file into ``<config_dir>/scripts/`` and add ``"demo_recorder"`` to
``scripts`` in the server config.  Options (all optional)::

    [demo_recorder]
    directory = "demos"        # relative to the config dir, or absolute
    enabled = true
    min_players = 2            # connections needed before a recording starts
    max_length = 60            # minutes per file; 0 = one file per map
    flush_interval = 2.0       # seconds between disk writes
    max_buffer_mb = 64         # unwritten data allowed before giving up
    viewer_id = 33             # StateData player id of the demo viewer, or "pool"
    world_updates = "auto"     # "auto", "server" or "own" (see below)
    ups = 30                   # own WorldUpdates per second
    team_chat = true           # record team chat of both teams
    sidecar = true             # write <demo>.meta.json
    sidecar_ips = false        # put player IPs in the sidecar
    map_chunks_per_second = 100  # map transfer pace (a joining client: ~100)
    player_state = true        # HP/ammo/blocks/grenades of every player in the sidecar
    state_interval = 0.5       # seconds between player-state samples
    compress = false           # gzip finished demos to .demo.gz
    keep_days = 0              # delete finished demos older than this; 0 = never
    file_name = "{date}_{time}Z_{server}_{map}"
                               # also {port}, {ip}, {ip_num} (aloha's old demo names:
                               # "{date}_{time}_{ip_num}_{port}")

Admin command: ``/demo [status|on|off|split]``.

Outputs (in ``directory``)::

    2026-12-10_14-03-22Z_<server>_<map>.demo       aos_replay v1 (.demo.gz with compress)
    2026-12-10_14-03-22Z_<server>_<map>.meta.json  {"header", "events", "summary"}
    index.jsonl                                     one summary line per finished demo

Files are written as ``*.part`` and renamed when finished.  A ``.part`` left
by a crash is recovered (renamed, summarised) on the next start.

How it works
------------
* ``broadcast_contained`` is wrapped: every packet the server broadcasts is
  serialised once more and appended to an in-memory buffer.  Packets with a
  per-player ``rule`` are skipped: scripts use it for things only one player
  should see (markers.py sends fake blocks that way), which would corrupt the
  map of the recording.
* Positions and aim (WorldUpdate): vanilla Piqueserver broadcasts them, but
  some servers send them to each player directly (aloha.pk's customups), so
  they never pass through a broadcast.  With ``world_updates = "auto"`` the
  recorder uses the server's broadcast WorldUpdates while they arrive and
  builds its own, exactly as pyspades' ``update_network`` does, ``ups`` times
  a second when none has arrived for a second.  "server" only uses broadcasts;
  "own" always builds its own (and drops the broadcast ones).
* Player chat and server chat do not go through ``broadcast_contained`` in
  pyspades (they are sent per player), so ``on_chat_sent`` and
  ``broadcast_chat`` are wrapped too.
* A new recording starts like a joining client: MapStart, then the live map
  through pyspades' own ``ProgressiveMapGenerator`` (a few chunks per beat,
  the work one joining player costs), then ExistingPlayer for
  everyone and StateData with ``viewer_id``.  ``save=True`` broadcasts that
  arrive during the transfer are queued and written after it, as the server
  does for real clients; other packets are dropped until then.
* The game thread never touches the disk.  A ``LoopingCall`` hands the buffer
  to one writer thread every ``flush_interval`` seconds, so writes stay in
  order.  If the disk falls ``max_buffer_mb`` behind, the recording is closed
  instead of letting memory grow.  Compression (``compress``) and deleting old
  files (``keep_days``) also run on that thread.
* The recorder's own ``LoopingCall`` beats ``ups`` times a second: it sends map
  chunks, builds WorldUpdates when needed and samples player state.  It does
  not depend on ``update_network``, which some servers replace.  ``tick`` in
  the sidecar counts these beats.
* Every hook is wrapped so a recorder error is logged and never reaches the
  server.
* Player state for the sidecar: the SetHP, WeaponReload and Restock packets
  pyspades sends to one player are logged exactly (``hp``, ``reload``,
  ``restock`` events, with the damage source position), and every
  ``state_interval`` seconds each player's HP, clip, reserve, blocks and
  grenades are sampled; only rows that changed are written (``state``).
  These packets cannot go into the .demo itself: a viewer would apply every
  player's HP to its own HUD.

The viewer id
-------------
Real players get ids 0-31 on vanilla Piqueserver, so the viewer uses an id
outside that range (default 33, as VierEck's replay.py does when full) and
never collides with a player.  OpenSpades has 128 player slots (since at least
0.1.3) and bounds-checks against them; BetterSpades has 256.  aos_replay's
playback.py packs the id with a signed byte, hence the upper limit of 127.
34 and 35 are refused: pyspades uses 35 as the sender of server chat.  The
closed-source 0.75 Voxlap client and XRSpades have not been checked.

``viewer_id = "pool"`` instead reserves a real id from the server's pool when
the server starts, so any client accepts the demo, at the cost of one player
slot: ``max_players`` is lowered to 31 if it is higher (the pool would
otherwise hand id 32 to the 32nd player).

Must stay importable on the server's own interpreter: stdlib, pyspades,
piqueserver and twisted only, and no syntax newer than Python 3.7.
"""
from __future__ import annotations

import datetime
import gzip
import hashlib
import json
import os
import queue
import re
import socket
import struct
import threading
import time
import types

__version__ = "0.3.0"

DEMO_FILE_VERSION = 1
HEADER = struct.Struct("<BB")
REC_HEAD = struct.Struct("<fH")
MAP_CHUNK_SIZE = 8192
CHAT_ALL, CHAT_TEAM = 0, 1
WORLD_UPDATE = 2
SERVER_WU_TIMEOUT = 1.0        # seconds without a broadcast WorldUpdate before "auto" builds its own
MAX_PLAYERS_WITH_POOL_VIEWER = 31
WORLD_UPDATE_MODES = ("auto", "server", "own")
FILE_NAME_FIELDS = ("date", "time", "server", "map", "port", "ip", "ip_num")
SET_HP, RESTOCK, WEAPON_RELOAD = 5, 26, 28
PRIVATE_IDS = frozenset((SET_HP, RESTOCK, WEAPON_RELOAD))
RESERVED_IDS = frozenset((34, 35))
MAX_HOOK_ERRORS = 50           # per recording, before it is closed
_SAFE_NAME = re.compile(r"[^A-Za-z0-9.-]+")


# --------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------
class Settings(object):
    DEFAULTS = (
        ("directory", "demos"),
        ("enabled", True),
        ("min_players", 2),
        ("max_length", 60),
        ("flush_interval", 2.0),
        ("max_buffer_mb", 64),
        ("viewer_id", 33),
        ("world_updates", "auto"),
        ("ups", 30),
        ("team_chat", True),
        ("sidecar", True),
        ("sidecar_ips", False),
        ("map_chunks_per_second", 100),
        ("player_state", True),
        ("state_interval", 0.5),
        ("compress", False),
        ("keep_days", 0),
        ("file_name", "{date}_{time}Z_{server}_{map}"),
    )

    def __init__(self, **kwargs):
        for key, default in self.DEFAULTS:
            setattr(self, key, kwargs.pop(key, default))
        if kwargs:
            raise TypeError("unknown demo_recorder option(s): %s" % ", ".join(sorted(kwargs)))
        self.directory = str(self.directory)
        self.enabled = bool(self.enabled)
        self.min_players = max(0, int(self.min_players))
        self.max_length = max(0.0, float(self.max_length))
        self.flush_interval = max(0.1, float(self.flush_interval))
        self.max_buffer_mb = max(1.0, float(self.max_buffer_mb))
        self.team_chat = bool(self.team_chat)
        self.sidecar = bool(self.sidecar)
        self.sidecar_ips = bool(self.sidecar_ips)
        self.map_chunks_per_second = max(1.0, float(self.map_chunks_per_second))
        self.player_state = bool(self.player_state)
        self.state_interval = max(0.1, float(self.state_interval))
        self.compress = bool(self.compress)
        self.keep_days = max(0.0, float(self.keep_days))
        self.ups = min(60.0, max(1.0, float(self.ups)))
        self.world_updates = str(self.world_updates).lower()
        if self.world_updates not in WORLD_UPDATE_MODES:
            raise ValueError("demo_recorder world_updates must be one of %s, got %r"
                             % (", ".join(WORLD_UPDATE_MODES), self.world_updates))
        if str(self.viewer_id).lower() == "pool":
            self.viewer_id = "pool"
        else:
            self.viewer_id = int(self.viewer_id)
            if not 32 <= self.viewer_id <= 127 or self.viewer_id in RESERVED_IDS:
                raise ValueError("demo_recorder viewer_id must be 32-127 (not 34/35) or "
                                 "\"pool\", got %d" % self.viewer_id)
        self.file_name = str(self.file_name)
        try:
            self.file_name.format(**dict((k, "x") for k in FILE_NAME_FIELDS))
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError("demo_recorder file_name: unknown or bad field %s; use %s"
                             % (exc, ", ".join("{%s}" % k for k in FILE_NAME_FIELDS)))

    @property
    def max_buffer_bytes(self):
        return int(self.max_buffer_mb * 1024 * 1024)

    @classmethod
    def from_piqueserver(cls, config):
        section = config.section("demo_recorder")
        values = dict((k, section.option(k, default=v).get()) for k, v in cls.DEFAULTS)
        settings = cls(**values)
        if not os.path.isabs(settings.directory):
            settings.directory = os.path.join(config.config_dir, settings.directory)
        return settings


# --------------------------------------------------------------------------
# writer thread and file handling (everything here runs off the game loop)
# --------------------------------------------------------------------------
class Writer(object):
    """One daemon thread that runs file jobs strictly in submission order."""

    def __init__(self, warn):
        self.warn = warn
        self.pending = 0                       # bytes submitted but not yet written
        self._lock = threading.Lock()
        self._queue = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="demo_recorder-writer")
        self._thread.daemon = True
        self._thread.start()

    def submit(self, fn, *args, **kwargs):
        nbytes = kwargs.pop("nbytes", 0)
        with self._lock:
            self.pending += nbytes
        self._queue.put((fn, args, nbytes))

    def _run(self):
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                fn, args, nbytes = item
                try:
                    fn(*args)
                except Exception as exc:       # keep the thread alive
                    self.warn("demo_recorder: writer job %s failed: %r" % (getattr(fn, "__name__", fn), exc))
                finally:
                    with self._lock:
                        self.pending -= nbytes
            finally:
                self._queue.task_done()

    def drain(self):
        """Block until every submitted job has run (tests and shutdown)."""
        self._queue.join()

    def stop(self, timeout=15.0):
        self._queue.put(None)
        self._thread.join(timeout)


class DemoFiles(object):
    """The files of one recording.  Every method runs on the writer thread."""

    def __init__(self, root, stem, compress=False):
        self.root = root
        self.compress = compress
        self.demo = os.path.join(root, stem + (".demo.gz" if compress else ".demo"))
        self.demo_part = os.path.join(root, stem + ".demo.part")     # always plain
        self.meta = os.path.join(root, stem + ".meta.json")
        self.meta_part = os.path.join(root, stem + ".meta.jsonl.part")
        self.size = 0
        self.sha256 = hashlib.sha256()
        self._demo_fh = None
        self._meta_fh = None

    def write(self, demo_bytes, meta_lines):
        if demo_bytes:
            if self._demo_fh is None:
                os.makedirs(self.root, exist_ok=True)   # survives the folder being cleared
                self._demo_fh = open(self.demo_part, "ab")
            self._demo_fh.write(demo_bytes)
            self._demo_fh.flush()              # to the OS, so a crash keeps it
            self.sha256.update(demo_bytes)
            self.size += len(demo_bytes)
        if meta_lines:
            if self._meta_fh is None:
                os.makedirs(self.root, exist_ok=True)
                self._meta_fh = open(self.meta_part, "a", encoding="utf-8")
            self._meta_fh.write("".join(line + "\n" for line in meta_lines))
            self._meta_fh.flush()

    def finalize(self, summary, index_path):
        for fh in (self._demo_fh, self._meta_fh):
            if fh is not None:
                fh.close()
        self._demo_fh = self._meta_fh = None
        summary = dict(summary)
        if os.path.exists(self.demo_part):
            if self.compress:
                summary["raw_bytes"] = self.size
                self.size, self.sha256 = _gzip_file(self.demo_part, self.demo)
                os.remove(self.demo_part)
            else:
                os.replace(self.demo_part, self.demo)
        summary.update(file=os.path.basename(self.demo), bytes=self.size,
                       sha256=self.sha256.hexdigest())
        if os.path.exists(self.meta_part):
            summary["meta"] = os.path.basename(self.meta)
            _finish_meta(self.meta_part, self.meta, summary)
        _append_index(index_path, summary)


def _gzip_file(src, dst):
    """gzip src to dst (via a .tmp); returns (size, sha256) of dst.  zlib
    releases the GIL while compressing, so the game thread keeps running."""
    tmp = dst + ".tmp"
    with open(src, "rb") as fin, open(tmp, "wb") as raw:
        with gzip.GzipFile(filename=os.path.basename(dst)[:-3], mode="wb",
                           compresslevel=6, fileobj=raw) as gz:
            for block in iter(lambda: fin.read(1 << 20), b""):
                gz.write(block)
    digest, size = hashlib.sha256(), 0
    with open(tmp, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
            size += len(block)
    os.replace(tmp, dst)
    return size, digest


def prune_old(root, keep_days, warn, now=None):
    """Delete finished demos and sidecars older than keep_days (writer thread).
    Never touches .part files or index.jsonl."""
    if not keep_days or not os.path.isdir(root):
        return
    cutoff = (time.time() if now is None else now) - keep_days * 86400
    removed = 0
    for name in os.listdir(root):
        if not name.endswith((".demo", ".demo.gz", ".meta.json")):
            continue
        path = os.path.join(root, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except OSError:
            pass
    if removed:
        warn("demo_recorder: deleted %d file(s) older than %g days" % (removed, keep_days))


def _finish_meta(part_path, final_path, summary):
    header, events = {}, []
    with open(part_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:                 # torn last line after a crash
                continue
            if row.get("ev") == "header" and not header:
                header = row
            else:
                events.append(row)
    tmp = final_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"header": header, "events": events, "summary": summary}, fh,
                  separators=(",", ":"))
    os.replace(tmp, final_path)
    os.remove(part_path)


def _append_index(index_path, summary):
    os.makedirs(os.path.dirname(index_path) or ".", exist_ok=True)
    with open(index_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, separators=(",", ":"), sort_keys=True) + "\n")


def recover_orphans(root, index_path, warn, compress=False):
    """Finish ``.part`` files a crashed server left behind (writer thread)."""
    for name in sorted(os.listdir(root)):
        if not name.endswith(".demo.part"):
            continue
        stem = name[:-len(".demo.part")]
        files = DemoFiles(root, stem, compress)
        if os.path.exists(files.demo):
            warn("demo_recorder: not recovering %s, %s exists"
                 % (name, os.path.basename(files.demo)))
            continue
        with open(files.demo_part, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                files.sha256.update(block)
                files.size += len(block)
        files.finalize({"end_reason": "recovered", "complete": False}, index_path)
        warn("demo_recorder: recovered %s from an earlier crash" % os.path.basename(files.demo))


# --------------------------------------------------------------------------
# one recording (game-thread side: memory only)
# --------------------------------------------------------------------------
class Recording(object):
    def __init__(self, settings, writer, files, clock, aos_version, header):
        self.settings = settings
        self.writer = writer
        self.files = files
        self.clock = clock
        self.header = header
        self.t0 = clock()
        self.buf = bytearray(HEADER.pack(DEMO_FILE_VERSION, aos_version))
        self.meta = []
        self.loading = True
        self.map_gen = None
        self.snapshot = []                     # ExistingPlayer..., StateData
        self.saved = []                        # save=True broadcasts during the map transfer
        self.chunk_budget = 0.0                # map chunks owed (map_chunks_per_second)
        self.closed = False
        self.errors = 0
        self.stats = {"packets": 0, "dropped_while_loading": 0, "skipped_rule": 0,
                      "skipped_team": 0, "chat": 0, "hits_raw": 0, "hits": 0,
                      "hp_events": 0, "state_rows": 0, "server_world_updates": 0,
                      "own_world_updates": 0, "skipped_server_world_updates": 0}
        self.last_state = {}                   # pid -> last row written
        self.next_state = 0.0                  # recording time of the next sample
        self.event("header", **header)

    def now(self):
        return self.clock() - self.t0

    def _put(self, data):
        self.buf += REC_HEAD.pack(self.now(), len(data))
        self.buf += data
        self.stats["packets"] += 1

    def begin_map(self, map_start, map_gen, snapshot):
        self._put(map_start)
        self.map_gen = map_gen
        self.snapshot = snapshot

    def pump(self, make_chunk):
        """Send the next map chunks; called once per beat."""
        if not self.loading or self.map_gen is None:
            return
        gen = self.map_gen
        self.chunk_budget += self.settings.map_chunks_per_second / self.settings.ups
        while self.chunk_budget >= 1.0:
            self.chunk_budget -= 1.0
            if not gen.data_left():
                break
            chunk = gen.read(MAP_CHUNK_SIZE)
            if chunk:
                self._put(make_chunk(chunk))
        if not gen.data_left():
            for data in self.snapshot:
                self._put(data)
            for data in self.saved:
                self._put(data)
            self.snapshot = self.saved = None
            self.map_gen = None
            self.loading = False

    def packet(self, data, save):
        if self.loading:
            if save:
                self.saved.append(data)
            else:
                self.stats["dropped_while_loading"] += 1
            return
        self._put(data)

    def event(self, ev, **fields):
        if not self.settings.sidecar:
            return
        row = {"t": round(self.now(), 4), "ev": ev}
        row.update(fields)
        self.meta.append(json.dumps(row, separators=(",", ":"), default=str))

    def backlog(self):
        return len(self.buf) + self.writer.pending

    def flush(self):
        if not self.buf and not self.meta:
            return
        data, self.buf = bytes(self.buf), bytearray()
        meta, self.meta = self.meta, []
        self.writer.submit(self.files.write, data, meta, nbytes=len(data))

    def close(self, reason, index_path):
        if self.closed:
            return
        self.closed = True
        duration = self.now()
        self.event("end", reason=reason)
        self.flush()
        summary = dict(self.header)
        summary.update(self.stats)
        summary.update(duration=round(duration, 3), end_reason=reason,
                       complete=not self.loading)
        self.writer.submit(self.files.finalize, summary, index_path)


class _Capture(object):
    """Stands in for a ServerConnection so pyspades' own packet builders
    (StateData, server chat) produce the packets a spectator would get."""
    deaf = False

    def __init__(self, protocol, player_id, serialize):
        self.protocol = protocol
        self.player_id = player_id
        self.saved_loaders = None
        self.client_info = {}
        self.proto_extensions = {}
        self.out = []
        self._serialize = serialize

    def send_contained(self, contained, sequence=False):
        self.out.append(self._serialize(contained))


def _vec(obj):
    if obj is None:
        return None
    x, y, z = obj.get()
    return [round(x, 3), round(y, 3), round(z, 3)]


def _sanitize(name, limit=40):
    name = _SAFE_NAME.sub("_", str(name)).strip("._-")
    return name[:limit] or "x"


# --------------------------------------------------------------------------
# the controller attached to the protocol
# --------------------------------------------------------------------------
class DemoRecorder(object):
    def __init__(self, protocol, settings, deps):
        self.protocol = protocol
        self.settings = settings
        self.deps = deps
        self.root = settings.directory
        self.index_path = os.path.join(self.root, "index.jsonl")
        self.enabled = settings.enabled
        self.rec = None
        self.tick = 0
        self.loop = self.beat_loop = None
        self.viewer_id = settings.viewer_id if settings.viewer_id != "pool" else None
        self.last_server_wu = -1e9                     # clock() of the last broadcast WorldUpdate
        self._stems = set()
        os.makedirs(self.root, exist_ok=True)          # once, at server start
        self.writer = Writer(deps.warn)
        self.writer.submit(recover_orphans, self.root, self.index_path, deps.warn,
                           settings.compress)
        self.writer.submit(prune_old, self.root, settings.keep_days, deps.warn)

    # ---- plumbing --------------------------------------------------------
    def serialize(self, contained):
        return bytes(contained.generate())

    def safe(self, fn, *args):
        """Run a hook body; a recorder error must never reach the server."""
        try:
            return fn(*args)
        except Exception as exc:
            self.deps.warn("demo_recorder: %s failed: %r" % (getattr(fn, "__name__", fn), exc))
            rec = self.rec
            if rec is not None:
                rec.errors += 1
                if rec.errors >= MAX_HOOK_ERRORS:
                    self._stop("too_many_errors")
        return None

    def start_loop(self):
        """After the protocol's own __init__: reserve a pool id, start the loops."""
        if self.viewer_id is None:
            p = self.protocol
            self.viewer_id = p.player_ids.pop()
            limit = getattr(p, "max_players", MAX_PLAYERS_WITH_POOL_VIEWER)
            if limit > MAX_PLAYERS_WITH_POOL_VIEWER:
                p.max_players = MAX_PLAYERS_WITH_POOL_VIEWER
                self.deps.warn("demo_recorder: viewer_id = \"pool\" uses one player slot; "
                               "max_players lowered from %d to %d"
                               % (limit, MAX_PLAYERS_WITH_POOL_VIEWER))
            self.deps.info("demo_recorder: reserved player id %d for the demo viewer"
                           % self.viewer_id)
        self.loop = self.deps.looping_call(lambda: self.safe(self.periodic),
                                           self.settings.flush_interval)
        self.beat_loop = self.deps.looping_call(lambda: self.safe(self.beat),
                                                1.0 / self.settings.ups)
        self.deps.add_shutdown(self.shutdown)

    # ---- lifecycle -------------------------------------------------------
    def _map_name(self):
        info = getattr(self.protocol, "map_info", None)
        rot = getattr(info, "rot_info", None)
        return getattr(rot, "name", None) or getattr(info, "name", None) or "map"

    def _new_stem(self, started):
        p = self.protocol
        ip = getattr(p, "ip", None)
        try:
            ip_num = struct.unpack("<I", socket.inet_aton(str(ip)))[0] if ip else 0
        except (OSError, ValueError, struct.error):
            ip_num = 0
        fields = {
            "date": started.strftime("%Y-%m-%d"),
            "time": started.strftime("%H-%M-%S"),
            "server": _sanitize(getattr(p, "name", None) or "server"),
            "map": _sanitize(self._map_name()),
            "port": getattr(p, "port", None) or 0,
            "ip": _sanitize(ip or "0.0.0.0"),
            "ip_num": ip_num,
        }
        base = _sanitize(self.settings.file_name.format(**fields), limit=160)
        stem, n = base, 1
        while stem in self._stems:
            n += 1
            stem = "%s-%d" % (base, n)
        self._stems.add(stem)
        return stem

    def _existing_players(self):
        out = []
        loaders, make_color = self.deps.loaders, self.deps.make_color
        for player in list(self.protocol.players.values()):
            if player.name is None or player.team is None:
                continue
            ep = loaders.ExistingPlayer()
            ep.name = player.name
            ep.player_id = player.player_id
            ep.tool = player.tool or 0
            ep.weapon = player.weapon
            ep.kills = player.kills
            ep.team = player.team.id
            ep.color = make_color(*player.color)
            out.append(self.serialize(ep))
        return out

    def _state_data(self):
        stub = _Capture(self.protocol, self.viewer_id, self.serialize)
        self.deps.ServerConnection._send_connection_data(stub)
        return [bytes(d) for d in stub.saved_loaders] + stub.out

    def start(self, reason):
        if (self.rec is not None or self.viewer_id is None
                or getattr(self.protocol, "map", None) is None):
            return False
        started = self.deps.utcnow()
        stem = self._new_stem(started)
        header = {
            "recorder": "demo_recorder " + __version__,
            "server": getattr(self.protocol, "name", None),
            "map": self._map_name(),
            "started_utc": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "start_reason": reason,
            "viewer_id": self.viewer_id,
            "aos_version": self.protocol.version,
            "network_fps": self.deps.network_fps,
            "world_updates": self.settings.world_updates,
            "ups": self.settings.ups,
            "tick": self.tick,
        }
        snapshot = self._existing_players() + self._state_data()
        gen = self.deps.ProgressiveMapGenerator(self.protocol.map)
        map_start = self.deps.loaders.MapStart()
        map_start.size = int(gen.get_size())
        rec = Recording(self.settings, self.writer,
                        DemoFiles(self.root, stem, self.settings.compress),
                        self.deps.clock, self.protocol.version, header)
        rec.begin_map(self.serialize(map_start), gen, snapshot)
        self.rec = rec
        self.deps.info("demo_recorder: recording %s.demo (%s)" % (stem, reason))
        return True

    def _stop(self, reason):
        rec, self.rec = self.rec, None
        if rec is not None:
            rec.close(reason, self.index_path)
            if self.settings.keep_days:
                self.writer.submit(prune_old, self.root, self.settings.keep_days,
                                   self.deps.warn)
            self.deps.info("demo_recorder: closed %s (%s, %.0f s)"
                           % (os.path.basename(rec.files.demo), reason, rec.now()))

    def stop(self, reason):
        self._stop(reason)

    def split(self, reason):
        self._stop(reason)
        return self.start(reason)

    def _wanted(self):
        return (self.enabled and getattr(self.protocol, "map", None) is not None
                and len(self.protocol.connections) >= max(1, self.settings.min_players))

    def periodic(self):
        rec = self.rec
        if rec is None:
            if self._wanted() and self.writer.pending == 0:
                self.start("players")
            return
        if rec.backlog() > self.settings.max_buffer_bytes:
            self.deps.warn("demo_recorder: disk is %d MB behind, closing the recording"
                           % (rec.backlog() // (1024 * 1024)))
            self._stop("disk_backlog")
        elif not self.protocol.connections:
            self._stop("empty")
        elif self.settings.max_length and rec.now() >= self.settings.max_length * 60:
            self.split("max_length")
        else:
            rec.flush()

    def shutdown(self):
        self._stop("shutdown")
        self.writer.stop()

    # ---- hooks -----------------------------------------------------------
    def on_map_set(self):
        self._stop("map_change")
        if self._wanted():
            self.start("map_change")

    def beat(self):
        """The recorder's own clock, ``ups`` times a second."""
        self.tick += 1
        rec = self.rec
        if rec is None:
            return
        if not rec.loading and self._own_world_updates():
            self.world_update(rec)
        if (self.settings.player_state and self.settings.sidecar
                and rec.now() >= rec.next_state):
            rec.next_state = rec.now() + self.settings.state_interval
            self.sample_state(rec)
        if rec.loading:
            chunk_cls = self.deps.loaders.MapChunk

            def make_chunk(data):
                pkt = chunk_cls()
                pkt.data = data
                return self.serialize(pkt)
            rec.pump(make_chunk)

    def _own_world_updates(self):
        mode = self.settings.world_updates
        if mode == "own":
            return True
        if mode == "server":
            return False
        return self.deps.clock() - self.last_server_wu > SERVER_WU_TIMEOUT

    def world_update(self, rec):
        """What pyspades' update_network broadcasts, built here."""
        players = self.protocol.players
        if not players:
            return
        zero = ((0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
        items = []
        for i in range(max(players) + 1):
            item = zero
            player = players.get(i)
            try:
                if (player is not None and not getattr(player, "filter_visibility_data", False)
                        and not getattr(player.team, "spectator", False)):
                    wo = player.world_object
                    item = (tuple(wo.position.get()), tuple(wo.orientation.get()))
            except (AttributeError, TypeError):
                item = zero
            items.append(item)
        wu = self.deps.loaders.WorldUpdate()
        wu.items = items
        rec.packet(self.serialize(wu), False)
        rec.stats["own_world_updates"] += 1

    def on_broadcast(self, contained, team, save, rule):
        rec = self.rec
        if getattr(contained, "id", None) == WORLD_UPDATE:
            self.last_server_wu = self.deps.clock()
            if rec is not None:
                if self.settings.world_updates == "own":
                    rec.stats["skipped_server_world_updates"] += 1
                    return
                rec.stats["server_world_updates"] += 1
        if rec is None:
            return
        if rule is not None:
            rec.stats["skipped_rule"] += 1
            return
        if team is not None and not self.settings.team_chat:
            rec.stats["skipped_team"] += 1
            return
        rec.packet(self.serialize(contained), save)

    def on_player_chat(self, player, value, global_message):
        rec = self.rec
        if rec is None:
            return
        if not global_message and not self.settings.team_chat:
            rec.stats["skipped_team"] += 1
            return
        msg = self.deps.loaders.ChatMessage()
        msg.player_id = player.player_id
        msg.chat_type = CHAT_ALL if global_message else CHAT_TEAM
        msg.value = value
        rec.packet(self.serialize(msg), False)
        rec.stats["chat"] += 1

    def on_server_chat(self, message, global_message, team):
        rec = self.rec
        if rec is None:
            return
        if team is not None and not self.settings.team_chat:
            rec.stats["skipped_team"] += 1
            return
        stub = _Capture(self.protocol, self.viewer_id, self.serialize)
        self.deps.ServerConnection.send_chat(stub, message, global_message)
        for data in stub.out:
            rec.packet(data, False)
        rec.stats["chat"] += len(stub.out)

    def on_hit(self, ev, shooter, victim, amount, kill_type, grenade, returned=None):
        rec = self.rec
        if rec is None or not self.settings.sidecar:
            return
        s_obj = getattr(shooter, "world_object", None)
        v_obj = getattr(victim, "world_object", None)
        s_pos = _vec(getattr(s_obj, "position", None))
        v_pos = _vec(getattr(v_obj, "position", None))
        row = {
            "tick": self.tick,
            "shooter": shooter.player_id,
            "victim": victim.player_id,
            "kill_type": kill_type,
            "damage": amount,
            "weapon": getattr(shooter, "weapon", None),
            "grenade": grenade is not None,
            "shooter_hp": getattr(shooter, "hp", None),
            "victim_hp": getattr(victim, "hp", None),
            "shooter_pos": s_pos,
            "shooter_ori": _vec(getattr(s_obj, "orientation", None)),
            "victim_pos": v_pos,
        }
        if s_pos and v_pos:
            row["dist"] = round(sum((a - b) ** 2 for a, b in zip(s_pos, v_pos)) ** 0.5, 3)
        if ev == "hit":
            row["accepted"] = returned is not False
            if returned is not None and returned is not False:
                row["damage"] = returned
            rec.stats["hits"] += 1
        else:
            rec.stats["hits_raw"] += 1
        rec.event(ev, **row)

    def sample_state(self, rec):
        """Write [pid, hp, clip, reserve, blocks, grenades] for players whose
        values changed since the last sample."""
        rows = []
        seen = set()
        for player in list(self.protocol.players.values()):
            pid = player.player_id
            team = getattr(player, "team", None)
            if pid is None or team is None or getattr(team, "spectator", False):
                continue
            weapon = getattr(player, "weapon_object", None)
            row = [pid, player.hp,
                   weapon.get_ammo() if weapon is not None else None,
                   weapon.current_stock if weapon is not None else None,
                   player.blocks, player.grenades]
            seen.add(pid)
            if rec.last_state.get(pid) != row:
                rec.last_state[pid] = row
                rows.append(row)
        for pid in [p for p in rec.last_state if p not in seen]:
            del rec.last_state[pid]
        if rows:
            rec.stats["state_rows"] += len(rows)
            rec.event("state", tick=self.tick, p=rows)

    def on_private(self, player, contained):
        """A packet pyspades sends to one player only (SetHP, WeaponReload, Restock)."""
        rec = self.rec
        if rec is None or not self.settings.sidecar or not self.settings.player_state:
            return
        pid = player.player_id
        if pid is None:
            return
        pkt = contained.id
        if pkt == SET_HP:
            src = (contained.source_x, contained.source_y, contained.source_z)
            rec.stats["hp_events"] += 1
            rec.event("hp", tick=self.tick, player=pid, hp=contained.hp,
                      fall=not contained.not_fall,
                      src=[round(v, 3) for v in src] if any(src) else None)
        elif pkt == WEAPON_RELOAD:
            rec.event("reload", tick=self.tick, player=pid, clip=contained.clip_ammo,
                      reserve=contained.reserve_ammo)
        elif pkt == RESTOCK:
            rec.event("restock", tick=self.tick, player=pid)

    def on_login(self, player):
        rec = self.rec
        if rec is None:
            return
        fields = {"tick": self.tick, "player": player.player_id, "name": player.name}
        if self.settings.sidecar_ips and getattr(player, "address", None):
            fields["ip"] = player.address[0]
        rec.event("login", **fields)

    def on_leave(self, player):
        rec = self.rec
        if rec is None or player.player_id is None:
            return
        rec.event("leave", tick=self.tick, player=player.player_id, name=player.name)

    # ---- admin command ---------------------------------------------------
    def command(self, action):
        action = (action or "status").lower()
        if action in ("on", "start"):
            self.enabled = True
            if self.rec is None and not self.start("admin"):
                return "Demo recording enabled; it starts when a map is loaded."
            return "Demo recording on."
        if action in ("off", "stop"):
            self.enabled = False
            self._stop("admin")
            return "Demo recording off."
        if action == "split":
            if self.rec is None:
                return "Not recording."
            self.split("admin")
            return "Started a new demo file."
        rec = self.rec
        if rec is None:
            return "Not recording (%s)." % ("enabled" if self.enabled else "disabled")
        return "Recording %s: %.1f min, %d packets, %d hits%s." % (
            os.path.basename(rec.files.demo), rec.now() / 60, rec.stats["packets"],
            rec.stats["hits"], ", loading map" if rec.loading else "")


# --------------------------------------------------------------------------
# piqueserver glue
# --------------------------------------------------------------------------
def make_classes(protocol, connection, settings, deps):
    class DemoRecorderProtocol(protocol):
        demo_recorder = None

        def __init__(self, *args, **kwargs):
            # Must exist before the base __init__, which may already load a map.
            self.demo_recorder = DemoRecorder(self, settings, deps)
            protocol.__init__(self, *args, **kwargs)
            self.demo_recorder.start_loop()

        def broadcast_contained(self, contained, unsequenced=False, sender=None,
                                team=None, save=False, rule=None, *args, **kwargs):
            rec = self.demo_recorder
            if rec is not None and (rec.rec is not None
                                    or getattr(contained, "id", None) == WORLD_UPDATE):
                rec.safe(rec.on_broadcast, contained, team, save, rule)
            return protocol.broadcast_contained(self, contained, unsequenced, sender,
                                                team, save, rule, *args, **kwargs)

        def broadcast_chat(self, message, global_message=None, sender=None, team=None,
                           *args, **kwargs):
            rec = self.demo_recorder
            if rec is not None and rec.rec is not None:
                rec.safe(rec.on_server_chat, message, global_message, team)
            return protocol.broadcast_chat(self, message, global_message, sender, team,
                                           *args, **kwargs)

        def on_map_leave(self, *args, **kwargs):
            if self.demo_recorder is not None:
                self.demo_recorder.safe(self.demo_recorder.stop, "map_change")
            return protocol.on_map_leave(self, *args, **kwargs)

        def set_map(self, map_obj, *args, **kwargs):
            result = protocol.set_map(self, map_obj, *args, **kwargs)
            if self.demo_recorder is not None:
                self.demo_recorder.safe(self.demo_recorder.on_map_set)
            return result

    class DemoRecorderConnection(connection):
        def _demo(self):
            rec = getattr(self.protocol, "demo_recorder", None)
            return rec if rec is not None and rec.rec is not None else None

        def on_chat_sent(self, value, global_message, *args, **kwargs):
            rec = self._demo()
            if rec is not None:
                rec.safe(rec.on_player_chat, self, value, global_message)
            return connection.on_chat_sent(self, value, global_message, *args, **kwargs)

        def send_contained(self, contained, *args, **kwargs):
            if getattr(contained, "id", None) in PRIVATE_IDS:
                rec = self._demo()
                if rec is not None:
                    rec.safe(rec.on_private, self, contained)
            return connection.send_contained(self, contained, *args, **kwargs)

        def on_unvalidated_hit(self, hit_amount, hit_player, kill_type, grenade,
                               *args, **kwargs):
            rec = self._demo()
            if rec is not None:
                rec.safe(rec.on_hit, "hit_raw", self, hit_player, hit_amount, kill_type, grenade)
            return connection.on_unvalidated_hit(self, hit_amount, hit_player, kill_type,
                                                 grenade, *args, **kwargs)

        def on_hit(self, hit_amount, hit_player, kill_type, grenade, *args, **kwargs):
            returned = connection.on_hit(self, hit_amount, hit_player, kill_type, grenade,
                                         *args, **kwargs)
            rec = self._demo()
            if rec is not None:
                rec.safe(rec.on_hit, "hit", self, hit_player, hit_amount, kill_type,
                         grenade, returned)
            return returned

        def on_login(self, name, *args, **kwargs):
            result = connection.on_login(self, name, *args, **kwargs)
            rec = self._demo()
            if rec is not None:
                rec.safe(rec.on_login, self)
            return result

        def on_disconnect(self, *args, **kwargs):
            rec = self._demo()
            if rec is not None:
                rec.safe(rec.on_leave, self)
            return connection.on_disconnect(self, *args, **kwargs)

    return DemoRecorderProtocol, DemoRecorderConnection


def _load_deps():
    from piqueserver.config import config
    from pyspades import contained as loaders
    from pyspades.common import make_color
    from pyspades.mapgenerator import ProgressiveMapGenerator
    from pyspades.player import ServerConnection
    from twisted.internet import reactor
    from twisted.internet.task import LoopingCall
    from twisted.logger import Logger
    try:
        from pyspades.constants import NETWORK_FPS
    except ImportError:
        NETWORK_FPS = None
    try:
        from piqueserver.commands import command
    except ImportError:
        command = None

    log = Logger(namespace="demo_recorder")

    def looping_call(fn, interval):
        loop = LoopingCall(fn)
        loop.start(interval, now=False)
        return loop

    return types.SimpleNamespace(
        config=config,
        loaders=loaders,
        make_color=make_color,
        ProgressiveMapGenerator=ProgressiveMapGenerator,
        ServerConnection=ServerConnection,
        network_fps=NETWORK_FPS,
        looping_call=looping_call,
        add_shutdown=lambda fn: reactor.addSystemEventTrigger("before", "shutdown", fn),
        clock=time.monotonic,
        utcnow=lambda: datetime.datetime.now(datetime.timezone.utc),
        info=lambda msg: log.info("{msg}", msg=msg),
        warn=lambda msg: log.warn("{msg}", msg=msg),
        command=command,
    )


def _register_command(deps):
    if deps.command is None:
        return

    @deps.command("demo", admin_only=True)
    def demo(connection, action="status"):
        """Server-side demo recording: /demo [status|on|off|split]"""
        recorder = getattr(connection.protocol, "demo_recorder", None)
        if recorder is None:
            return "demo_recorder is not loaded."
        return recorder.command(action)


def apply_script(protocol, connection, config):
    deps = _load_deps()
    settings = Settings.from_piqueserver(deps.config)
    _register_command(deps)
    return make_classes(protocol, connection, settings, deps)

