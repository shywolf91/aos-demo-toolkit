"""Rotating ``.demo`` writer for the live recorder.

Files are client demos in the ``aos_replay`` v1 format: ``<BB`` header, then
``<fH`` + raw S->C packet per record. A file starts:

* at the first MapStart after connecting (t = 0 is the ENet connect, as in
  ``record.py``),
* at every later MapStart (map change: the server re-sends the map), and
* on a split (``max_minutes``, or recording resumed after the server was
  empty). A mid-map file can't start with the server's map download, which
  happened long ago, so it starts with a **keyframe**: the original MapStart ..
  StateData segment, followed by every state-changing packet since (block
  edits, roster, intel, kills), compacted, all at t = 0. Playing it rebuilds
  the live state the same way a client that joined at map start did. The
  sidecar header records how many records the keyframe has.

Disk I/O runs on a writer thread; the network loop only appends to a buffer.
Finished files are written as ``*.part`` and renamed (optionally gzipped)
when they close, like the server recorder (``piqueserver_recorder``).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import queue
import re
import struct
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("aos_liverec.sink")

_REC = struct.Struct("<fH")

MAP_START = 18
MAP_CHUNK = 19
STATE_DATA = 15
CHAT = 17

# Packets that change persistent world state; kept for keyframes.
KEEP_IDS = frozenset({3, 4, 7, 8, 9, 10, 11, 12, 13, 14, 16, 20, 21, 22, 23, 24, 25, 27, 29, 30, 60})
# Per player "latest value wins": only the last one per (id, pid) is needed.
LATEST_WINS = frozenset({3, 4, 7, 8, 30})
# Records that concern one player id (at byte 1).
PID_IDS = frozenset({3, 4, 7, 8, 9, 10, 12, 16, 29, 30})
RESPAWN_IDS = frozenset({9, 12})
PLAYER_LEFT = 20
KILL = 16

FILE_NAME_FIELDS = ("date", "time", "server", "map", "n", "name")
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe(s: str) -> str:
    """File-name-safe text: letters, digits, '.', '_' and '-' only."""
    return _SAFE.sub("-", s).strip("-.") or "x"


def compact(log_records: list[bytes]) -> list[bytes]:
    """Drop records a keyframe doesn't need; order of the rest is kept.

    * earlier copies of latest-wins packets (InputData, WeaponInput, SetTool,
      SetColor, ChangeWeapon) for the same player,
    * kills of players who respawned or left since,
    * anything about a player id before that id's last PlayerLeft (the
      PlayerLeft itself stays: the player may be in the join segment).
    """
    last_left: dict[int, int] = {}
    last_respawn: dict[int, int] = {}
    last_latest: dict[tuple[int, int], int] = {}
    for i, d in enumerate(log_records):
        pid_ = d[1] if len(d) > 1 else -1
        if d[0] == PLAYER_LEFT:
            last_left[pid_] = i
        elif d[0] in RESPAWN_IDS:
            last_respawn[pid_] = i
        if d[0] in LATEST_WINS:
            last_latest[(d[0], pid_)] = i
    out = []
    for i, d in enumerate(log_records):
        k = d[0]
        pid_ = d[1] if len(d) > 1 else -1
        if k in PID_IDS and i < last_left.get(pid_, -1):
            continue
        if k in LATEST_WINS and last_latest.get((k, pid_)) != i:
            continue
        if k == KILL and (max(last_respawn.get(pid_, -1), last_left.get(pid_, -1)) > i):
            continue
        out.append(d)
    return out


@dataclass(slots=True)
class KeyState:
    """What a keyframe needs: the current map's join segment and state log."""
    segment: list[bytes] = field(default_factory=list)   # MapStart .. StateData
    log: list[bytes] = field(default_factory=list)       # KEEP_IDS after StateData
    complete: bool = False                               # StateData seen
    map_hash: str = ""
    _compacted_len: int = 0

    def feed(self, d: bytes) -> None:
        k = d[0]
        if k == MAP_START:
            self.segment = [d]
            self.log = []
            self.complete = False
            self.map_hash = ""
            self._compacted_len = 0
            return
        if not self.segment:
            return
        if not self.complete:
            self.segment.append(d)
            if k == STATE_DATA:
                self.complete = True
                h = hashlib.blake2b(digest_size=4)
                for r in self.segment:
                    if r[0] == MAP_CHUNK:
                        h.update(r[1:])
                self.map_hash = h.hexdigest()
            return
        if k in KEEP_IDS:
            self.log.append(d)
            if len(self.log) > 20000 and len(self.log) > 2 * self._compacted_len:
                self.log = compact(self.log)
                self._compacted_len = len(self.log)

    def keyframe(self) -> list[bytes]:
        return self.segment + compact(self.log) if self.complete else []


@dataclass(slots=True)
class _File:
    part: Path
    stem_fields: dict
    t0: float                     # monotonic time of t = 0
    unix0: float
    header: dict
    events: list = field(default_factory=list)
    records: int = 0
    raw_bytes: int = 2
    last_t: float = 0.0
    map_hash: str = ""


class DemoSink:
    def __init__(self, out_dir: Path, server_label: str, aos_version: int = 3, *,
                 file_name: str = "{date}_{time}Z_{server}_{map}", compress: bool = False,
                 sidecar: bool = True, flush_interval: float = 2.0, max_minutes: float = 0.0,
                 split_on_map: bool = True) -> None:
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.server = safe(server_label)
        self.aos_version = aos_version
        self.file_name = file_name
        try:
            file_name.format(**{k: "x" for k in FILE_NAME_FIELDS})
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(f"file_name: unknown or bad field ({exc}); use {FILE_NAME_FIELDS}") from None
        self.compress = compress
        self.sidecar = sidecar
        self.flush_interval = flush_interval
        self.max_seconds = max_minutes * 60.0
        self.split_on_map = split_on_map
        self.key = KeyState()
        self.cur: _File | None = None
        self.paused = False
        self.connect_time: float | None = None
        self.session: dict = {}
        self._buf = bytearray()
        self._last_flush = time.monotonic()
        self._pending_split: str | None = None
        self._n = 0
        self._conn_files = 0              # files opened on this connection
        self._q: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._writer, name="liverec-writer", daemon=True)
        self._thread.start()
        self._q.put(("recover",))

    # ---------------------------------------------------------- session hooks
    def connected(self, now: float, session: dict) -> None:
        """New ENet connection; ``session`` goes into every file's header."""
        self.connect_time = now
        self.session = dict(session)
        self.key = KeyState()
        self._conn_files = 0

    def disconnected(self, now: float, reason: str) -> None:
        self.event(now, "disconnect", reason=reason)
        self.close(reason)
        self.connect_time = None
        self.key = KeyState()

    def update_session(self, **kw) -> None:
        self.session.update(kw)
        if self.cur:
            self.cur.header.setdefault("recorder", {}).update(kw)

    # ------------------------------------------------------------- recording
    def record(self, now: float, d: bytes) -> None:
        if not d:
            return
        k = d[0]
        if k == MAP_START:
            # split_on_map = false keeps one file across maps (until max_minutes)
            if not (self.cur and not self.split_on_map) and not self.paused:
                self.close("map change")
                first = self._conn_files == 0 and self.connect_time is not None
                self._open(self.connect_time if first else now, "connect" if first else "map",
                           keyframe=[])
        self.key.feed(d)
        if self.cur:
            self._write(now - self.cur.t0, d)
            if k == STATE_DATA:
                self.cur.map_hash = self.key.map_hash
        if self._pending_split and self.key.complete:
            reason, self._pending_split = self._pending_split, None
            self._split_now(now, reason)

    def tick(self, now: float) -> None:
        if (self.cur and self.max_seconds > 0 and self.key.complete
                and now - self.cur.t0 >= self.max_seconds):
            self._split_now(now, "time")
        if now - self._last_flush >= self.flush_interval:
            self.flush()

    def split(self, now: float, reason: str = "manual") -> None:
        if self.key.complete:
            self._split_now(now, reason)
        else:
            self._pending_split = reason

    def pause(self, now: float, reason: str) -> None:
        """Stop writing (e.g. server empty); state tracking goes on."""
        if self.paused:
            return
        self.event(now, "pause", reason=reason)
        self.close(reason)
        self.paused = True

    def resume(self, now: float, reason: str) -> None:
        if not self.paused:
            return
        self.paused = False
        if self.key.complete:
            self._open(now, reason, keyframe=self.key.keyframe())
        # else: the next MapStart / StateData opens a file

    def event(self, now: float, ev: str, **kw) -> None:
        if self.cur and self.sidecar:
            row = {"t": round(now - self.cur.t0, 3), "ev": ev}
            row.update(kw)
            self.cur.events.append(row)

    def close(self, reason: str = "closed") -> None:
        f = self.cur
        if f is None:
            return
        self.cur = None
        self.flush()
        summary = {"end_reason": reason, "records": f.records, "duration": round(f.last_t, 3),
                   "map": f.map_hash or self.key.map_hash, "raw_bytes": f.raw_bytes}
        self._q.put(("close", f, summary))

    def shutdown(self, reason: str = "shutdown") -> None:
        self.close(reason)
        self._q.put(None)
        self._thread.join(timeout=120)

    # ------------------------------------------------------------- internals
    def _split_now(self, now: float, reason: str) -> None:
        if self.paused:
            return
        kf = self.key.keyframe()
        self.event(now, "split", reason=reason)
        self.close("split: " + reason)
        self._open(now, reason, keyframe=kf)

    def _open(self, t0: float, reason: str, keyframe: list[bytes]) -> None:
        self._n += 1
        self._conn_files += 1
        unix0 = time.time() - (time.monotonic() - t0)
        dt = datetime.fromtimestamp(unix0, timezone.utc)
        fields = {"date": dt.strftime("%Y-%m-%d"), "time": dt.strftime("%H-%M-%S"),
                  "server": self.server, "n": f"{self._n:04d}",
                  "name": safe(str(self.session.get("name", "")))}
        part = self.out_dir / f".{dt.strftime('%Y%m%dT%H%M%S')}_{os.getpid()}_{self._n}.demo.part"
        header = {"format": "aos-liverec", "format_version": 1, "aos_version": self.aos_version,
                  "server": self.session.get("server", self.server),
                  "address": self.session.get("address"),
                  "start_utc": dt.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                  "t0_unix": round(unix0, 3), "start_reason": reason,
                  "keyframe_records": len(keyframe),
                  "recorder": {k: v for k, v in self.session.items()
                               if k not in ("server", "address")}}
        self.cur = _File(part, fields, t0, unix0, header, map_hash=self.key.map_hash)
        self._buf += struct.pack("<BB", 1, self.aos_version)
        self._q.put(("open", part))
        for d in keyframe:
            self._write(0.0, d)
        log.info("recording %s (%s%s)", part.name, reason,
                 f", keyframe {len(keyframe)} records" if keyframe else "")

    def _write(self, t: float, d: bytes) -> None:
        f = self.cur
        if f is None:
            return
        if t < 0:
            t = 0.0
        n = len(d)
        if n > 0xFFFF:
            return
        self._buf += _REC.pack(t, n)
        self._buf += d
        f.records += 1
        f.raw_bytes += 6 + n
        f.last_t = t
        if len(self._buf) >= 1 << 20:
            self.flush()

    def flush(self) -> None:
        self._last_flush = time.monotonic()
        if self._buf:
            self._q.put(("write", bytes(self._buf)))
            self._buf.clear()

    # ----------------------------------------------------------- writer thread
    def _writer(self) -> None:
        fh = None
        while True:
            op = self._q.get()
            if op is None:
                if fh:
                    fh.close()
                return
            try:
                if op[0] == "open":
                    if fh:
                        fh.close()
                    fh = open(op[1], "wb")
                elif op[0] == "write":
                    if fh:
                        fh.write(op[1])
                        fh.flush()
                elif op[0] == "close":
                    if fh:
                        fh.close()
                        fh = None
                    self._finish(op[1], op[2])
                elif op[0] == "recover":
                    self._recover()
            except OSError:
                log.exception("writer: %s failed", op[0])

    def _final_stem(self, f: _File, map_hash: str) -> str:
        fields = dict(f.stem_fields, map=("map-" + map_hash) if map_hash else "map-unknown")
        stem = safe(self.file_name.format(**fields))
        cand, i = stem, 1
        while any((self.out_dir / (cand + ext)).exists() for ext in (".demo", ".demo.gz")):
            i += 1
            cand = f"{stem}-{i}"
        return cand

    def _finish(self, f: _File, summary: dict) -> None:
        if not f.part.exists():
            return
        if f.records == 0:
            f.part.unlink(missing_ok=True)
            return
        stem = self._final_stem(f, summary.get("map", ""))
        if self.compress:
            dst = self.out_dir / (stem + ".demo.gz")
            tmp = dst.with_name(dst.name + ".tmp")
            with open(f.part, "rb") as src, open(tmp, "wb") as raw, \
                    gzip.GzipFile(filename=stem + ".demo", mode="wb", fileobj=raw, mtime=0) as gz:
                while chunk := src.read(1 << 20):
                    gz.write(chunk)
            os.replace(tmp, dst)
            f.part.unlink(missing_ok=True)
        else:
            dst = self.out_dir / (stem + ".demo")
            os.replace(f.part, dst)
        sha = hashlib.sha256()
        with open(dst, "rb") as fh:
            while chunk := fh.read(1 << 20):
                sha.update(chunk)
        summary = dict(summary, file=dst.name, bytes=dst.stat().st_size, sha256=sha.hexdigest(),
                       start_utc=f.header["start_utc"], server=f.header["server"],
                       start_reason=f.header["start_reason"])
        if self.sidecar:
            meta = self.out_dir / (stem + ".meta.json")
            summary["meta"] = meta.name
            with open(meta, "w", encoding="utf-8") as fh:
                json.dump({"header": f.header, "events": f.events, "summary": summary}, fh,
                          indent=1)
        with open(self.out_dir / "index.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, separators=(",", ":"), sort_keys=True) + "\n")
        log.info("finished %s (%d records, %.0f s, %s)", dst.name, f.records, f.last_t,
                 summary["end_reason"])

    def _recover(self) -> None:
        """Rename ``.part`` files a killed process left behind (keeps their data)."""
        for part in sorted(self.out_dir.glob(".*.demo.part")):
            try:
                if time.time() - part.stat().st_mtime < 5:
                    continue
                dst = self.out_dir / (part.name.lstrip(".").replace(".demo.part", "_recovered.demo"))
                os.replace(part, dst)
                with open(self.out_dir / "index.jsonl", "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"file": dst.name, "end_reason": "recovered",
                                         "bytes": dst.stat().st_size}, sort_keys=True) + "\n")
                log.warning("recovered unfinished demo %s", dst.name)
            except OSError:
                log.exception("could not recover %s", part)
