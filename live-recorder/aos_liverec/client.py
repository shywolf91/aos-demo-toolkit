"""The live recorder: connects to an AoS server as an ordinary client, joins
the spectator team, and records everything the server sends.

Per connection it
* picks a fresh random name and a client profile (``identity.py``),
* answers the extension handshake (31/33/60) the way that client does,
* joins team -1 a short, random delay after every StateData (first map and
  every map change), and moves back to spectator if the server puts it on a
  team,
* feeds every received packet to the ``DemoSink`` (new file per map, keyframed
  splits after ``max_minutes``, pause while the server has too few players),
* reconnects with backoff when the connection drops.
"""
from __future__ import annotations

import logging
import random
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import enet
from .identity import ClientProfile, NameGenerator, make_profile
from .sink import DemoSink

log = logging.getLogger("aos_liverec")

HANDSHAKE_INIT = 31
VERSION_GET = 33
EXT_INFO = 60
EXISTING_PLAYER = 9
CREATE_PLAYER = 12
STATE_DATA = 15
MAP_START = 18
PLAYER_LEFT = 20
CHANGE_TEAM = 29

DISCONNECT_REASONS = {0: "undefined", 1: "banned", 2: "too many connections", 3: "wrong version",
                      4: "server full", 5: "server shutdown", 10: "kicked", 20: "invalid name",
                      enet.DISCONNECT_TIMEOUT: "timeout", enet.DISCONNECT_REFUSED: "refused"}


def parse_address(addr: str) -> tuple[str, int]:
    """``host:port``, ``host`` (port 32887) or ``aos://<int>[:port]``, where the
    integer is the IPv4 address in little-endian order (the server list format)."""
    port = 32887
    if addr.startswith("aos://"):
        addr = addr[6:]
        if ":" in addr:
            addr, p = addr.rsplit(":", 1)
            port = int(p)
        n = int(addr)
        if not 0 <= n < 1 << 32:
            raise ValueError("aos:// address out of range")
        return ".".join(str((n >> (8 * i)) & 0xFF) for i in range(4)), port
    if addr.count(":") == 1:
        addr, p = addr.split(":")
        port = int(p)
    return addr, port


def client_string(p: ClientProfile) -> str:
    """What Piqueserver's /client prints for this profile."""
    if not p.answers_handshake:
        return "Probably Voxlap v0.75 on Windows"
    name = {"o": "OpenSpades", "B": "BetterSpades", "a": "ACE"}.get(p.client, f"Unknown({p.client})")
    return f"{name} v{'.'.join(map(str, p.version))} on {p.os_info}"


@dataclass(slots=True)
class Settings:
    host: str
    port: int = 32887
    label: str = ""
    aos_version: int = 3
    out_dir: Path = Path("demos")
    file_name: str = "{date}_{time}Z_{server}_{map}"
    compress: bool = False
    sidecar: bool = True
    max_minutes: float = 30.0
    split_on_map: bool = True
    min_players: int = 1
    empty_grace: float = 60.0
    profiles: tuple[str, ...] = ("openspades",)
    os_info: str | None = None
    names_file: Path | None = None
    name_history: Path | None = None
    join_delay: tuple[float, float] = (1.5, 4.0)
    reconnect_min: float = 5.0
    reconnect_max: float = 120.0
    banned_retry: float = 1800.0
    require_spectator: bool = True
    rtt_interval: float = 10.0
    once: bool = False               # stop after the first disconnect (tests)

    def __post_init__(self) -> None:
        if not self.label:
            self.label = f"{self.host}_{self.port}"
        for p in self.profiles:
            make_profile(p)                         # validate early
        if self.aos_version not in (3, 4):
            raise ValueError("aos_version must be 3 (0.75) or 4 (0.76)")


@dataclass(slots=True)
class _Conn:
    peer: enet.Peer
    profile: ClientProfile
    name: str
    started: float
    connected_at: float | None = None
    own_id: int | None = None
    join_at: float | None = None
    joined: bool = False
    team: int | None = None
    team_fixes: int = 0
    team_fix_at: float | None = None
    roster: dict = field(default_factory=dict)      # pid -> (name, team)
    empty_since: float | None = None
    next_rtt: float = 0.0
    maps: int = 0


class Recorder:
    def __init__(self, settings: Settings, stop: threading.Event | None = None) -> None:
        self.s = settings
        self.stop = stop or threading.Event()
        self.names = NameGenerator(settings.name_history, settings.names_file)
        self.sink = DemoSink(settings.out_dir, settings.label, settings.aos_version,
                             file_name=settings.file_name, compress=settings.compress,
                             sidecar=settings.sidecar, max_minutes=settings.max_minutes,
                             split_on_map=settings.split_on_map)
        self.rng = random.Random()
        self.failures = 0
        self.last_reason = ""

    # ------------------------------------------------------------------ main
    def run(self) -> None:
        try:
            while not self.stop.is_set():
                reason, code, lasted = self._session()
                if self.stop.is_set() or self.s.once:
                    break
                delay = self._backoff(code, lasted)
                log.info("disconnected (%s); reconnecting in %.0f s", reason, delay)
                self.stop.wait(delay)
        finally:
            self.sink.shutdown()

    def _backoff(self, code: int, lasted: float) -> float:
        if lasted > 120:
            self.failures = 0
        self.failures += 1
        if code == 1:
            log.warning("the server says this recorder is banned; retrying in %.0f min",
                        self.s.banned_retry / 60)
            return self.s.banned_retry
        if code == 3:
            log.error("wrong protocol version: is the server 0.75 or 0.76? (aos_version=%d)",
                      self.s.aos_version)
            return max(self.s.reconnect_max, 300.0)
        base = min(self.s.reconnect_max, self.s.reconnect_min * 2 ** (self.failures - 1))
        if code in (2, 4):
            base = max(base, 30.0)
        return base * self.rng.uniform(0.7, 1.3)

    def _session(self) -> tuple[str, int, float]:
        profile = make_profile(self.rng.choice(self.s.profiles), self.s.os_info)
        name = self.names.generate()
        peer = enet.Peer((self.s.host, self.s.port), self.s.aos_version, profile.connect_params())
        c = _Conn(peer, profile, name, time.monotonic())
        log.info("connecting to %s:%d as %r (%s)", self.s.host, self.s.port, name,
                 client_string(profile))
        peer.connect()
        reason, code = "stopped", 0
        try:
            while True:
                if self.stop.is_set():
                    self._leave(c)
                    break
                events = peer.service(0.01)
                ended = None
                for ev in events:
                    if ev.kind == enet.EV_RECEIVE:
                        self._packet(c, ev.time, ev.data)
                    elif ev.kind == enet.EV_CONNECT:
                        self._connected(c, ev.time)
                    elif ev.kind == enet.EV_DISCONNECT:
                        ended = ev
                        break
                if ended is not None:
                    code = int(ended.data) if isinstance(ended.data, int) else 0
                    reason = DISCONNECT_REASONS.get(code, f"code {code}")
                    break
                self._timers(c, time.monotonic())
        finally:
            peer.close()
            now = time.monotonic()
            if c.connected_at is not None:
                self.sink.disconnected(now, reason)
        lasted = time.monotonic() - (c.connected_at or c.started)
        return reason, code, lasted

    def _leave(self, c: _Conn) -> None:
        c.peer.disconnect(0)
        end = time.monotonic() + 2.0
        while time.monotonic() < end and c.peer.state != "disconnected":
            for ev in c.peer.service(0.05):
                if ev.kind == enet.EV_RECEIVE:
                    self.sink.record(ev.time, ev.data)
        c.peer.disconnect_now(0)

    # --------------------------------------------------------------- events
    def _connected(self, c: _Conn, now: float) -> None:
        c.connected_at = now
        c.next_rtt = now + self.s.rtt_interval
        log.info("connected; downloading map")
        self.sink.connected(now, {"server": self.s.label, "address": f"{self.s.host}:{self.s.port}",
                                  "name": c.name, "client": c.profile.key,
                                  "client_string": client_string(c.profile)})

    def _packet(self, c: _Conn, now: float, d: bytes) -> None:
        if not d:
            return
        self.sink.record(now, d)
        k = d[0]
        p = c.profile
        if k == HANDSHAKE_INIT:
            self._send(c, p.handshake_reply(d))
        elif k == VERSION_GET:
            reply = p.version_reply(d)
            if reply is not None:
                self._send(c, reply)
            for pkt in p.version_enhanced(d):
                self._send(c, pkt)
        elif k == EXT_INFO:
            self._send(c, p.ext_reply(d))
        elif k == MAP_START:
            c.maps += 1
            c.joined = False
            c.join_at = None
            c.team = None
            if c.maps > 1:
                log.info("map change (map %d)", c.maps)
        elif k == STATE_DATA and len(d) >= 2:
            c.own_id = d[1]
            c.join_at = now + self.rng.uniform(*self.s.join_delay)
            self.sink.update_session(player_id=c.own_id)
        elif k == EXISTING_PLAYER and len(d) >= 12:
            pid, team = d[1], struct.unpack_from("<b", d, 2)[0]
            c.roster[pid] = (_name(d[12:]), team)
        elif k == CREATE_PLAYER and len(d) >= 16:
            pid, team = d[1], struct.unpack_from("<b", d, 3)[0]
            name = _name(d[16:])
            c.roster[pid] = (name, team)
            if pid == c.own_id and c.joined:
                self._own_team(c, now, team, name)
        elif k == PLAYER_LEFT and len(d) >= 2:
            c.roster.pop(d[1], None)

    def _own_team(self, c: _Conn, now: float, team: int, name: str) -> None:
        if name and name != c.name:
            log.info("server renamed us to %r", name)
            c.name = name
            self.names.remember(name)
            self.sink.update_session(name=name)
        if team != c.team:
            self.sink.event(now, "team", team=team)
        c.team = team
        if team == -1:
            c.team_fixes = 0
            c.team_fix_at = None
            log.info("spectating as %r (id %d)", c.name, c.own_id)
        elif self.s.require_spectator:
            log.warning("server put us on team %d; asking for spectator", team)
            c.team_fix_at = now + self.rng.uniform(1.0, 3.0)

    def _timers(self, c: _Conn, now: float) -> None:
        if c.connected_at is None:
            return
        if c.join_at is not None and now >= c.join_at and not c.joined and c.own_id is not None:
            c.join_at = None
            c.joined = True
            self._send(c, c.profile.join_packet(c.own_id, c.name, -1))
            self.sink.event(now, "join", team=-1, name=c.name)
        if c.team_fix_at is not None and now >= c.team_fix_at:
            c.team_fix_at = None
            c.team_fixes += 1
            if c.team_fixes > 3:
                log.error("server keeps us on team %s; reconnecting later", c.team)
                c.peer.disconnect(0)
            else:
                self._send(c, bytes([CHANGE_TEAM, c.own_id or 0, 0xFF]))
                c.team_fix_at = now + 10.0
        if now >= c.next_rtt:
            c.next_rtt = now + self.s.rtt_interval
            self.sink.event(now, "rtt", ms=round(c.peer.rtt * 1000, 1),
                            var=round(c.peer.rtt_var * 1000, 1), players=self._others(c))
        if c.joined and self.s.min_players > 0:
            if self._others(c) < self.s.min_players:
                if c.empty_since is None:
                    c.empty_since = now
                elif now - c.empty_since >= self.s.empty_grace and not self.sink.paused:
                    log.info("fewer than %d players for %.0f s: pausing", self.s.min_players,
                             self.s.empty_grace)
                    self.sink.pause(now, "few players")
            else:
                c.empty_since = None
                if self.sink.paused:
                    log.info("players are back: resuming")
                    self.sink.resume(now, "players")
        self.sink.tick(now)

    def _others(self, c: _Conn) -> int:
        return sum(1 for pid in c.roster if pid != c.own_id)

    def _send(self, c: _Conn, pkt: bytes | None) -> None:
        if pkt:
            c.peer.send(pkt)


def _name(b: bytes) -> str:
    """Player name for logs and rename checks only (the demo keeps raw bytes).
    Use aos_demo.text.decode for display; this package stays stdlib-only."""
    raw = b.split(b"\0", 1)[0]
    if raw.startswith(b"\xff"):
        return raw[1:].decode("utf-8", "replace")
    return raw.decode("ascii", "replace")
