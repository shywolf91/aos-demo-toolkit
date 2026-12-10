"""World state simulation: apply ``.demo`` records in order."""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Iterable

from . import packets as P
from .reader import Demo, Record
from .vxl import DEFAULT_BUILD_COLOR, MapStream, VXLDecodeError, VXLMap

DEFAULT_TEAM_COLORS = (0x0000FF, 0x00FF00)
DEFAULT_FOG = 0x80E8FF


@dataclass(slots=True)
class Player:
    pid: int
    name: str
    team: int = P.TEAM_SPECTATOR
    weapon: int = 0
    tool: int = 2
    kills: int = 0
    color: int = DEFAULT_BUILD_COLOR
    alive: bool = False
    keys: int = 0          # InputData bitfield
    wkeys: int = 0         # WeaponInput: bit0 primary (fire), bit1 secondary
    fire_since: float = 0.0
    respawn_at: float = 0.0

    @property
    def crouch(self) -> bool:
        return bool(self.keys & 0x20)

    @property
    def sprint(self) -> bool:
        return bool(self.keys & 0x80)

    @property
    def firing(self) -> bool:
        return bool(self.wkeys & 1)


@dataclass(slots=True)
class FeedItem:
    t: float
    text: str
    kind: str  # "kill" | "chat"


@dataclass
class WorldState:
    aos_version: int = 3
    map: VXLMap | None = None
    map_epoch: int = 0
    map_start_t: float = float("-inf")   # time of the latest MapStart
    players: dict[int, Player] = field(default_factory=dict)
    own_pid: int = -1
    fog: int = DEFAULT_FOG
    team_colors: list[int] = field(default_factory=lambda: list(DEFAULT_TEAM_COLORS))
    team_names: list[str] = field(default_factory=lambda: ["Blue", "Green"])
    feed: list[FeedItem] = field(default_factory=list)
    gamemode: int = -1
    # CTF objects, index = team (0/1): ground position or None while carried
    intel_pos: list = field(default_factory=lambda: [None, None])
    intel_holder: list = field(default_factory=lambda: [-1, -1])
    base_pos: list = field(default_factory=lambda: [None, None])
    unknown: int = 0
    floating_removed: int = 0
    drop_floating: bool = True
    _stream: MapStream | None = None

    # ------------------------------------------------------------------ api
    def apply_all(self, records: Iterable[Record]) -> None:
        for r in records:
            self.apply(r)

    def finish_map(self) -> None:
        if self._stream is None:
            return
        raw = self._stream.data()
        self._stream = None
        try:
            self.map = VXLMap.from_bytes(raw)
            self.map_epoch += 1
        except VXLDecodeError:
            self.unknown += 1

    def map_ends_at(self, pid: int) -> bool:
        """True if a packet with this id ends the map download in progress.

        Any packet other than MapChunk does, except the handshake/extension
        packets a server may send while chunks are still arriving.
        """
        s = self._stream
        if s is None or pid == P.MAP_CHUNK:
            return False
        return s.done or pid not in P.MAP_TRANSFER_PASSTHROUGH

    def apply(self, rec: Record) -> None:
        d = rec.data
        if not d:
            return
        pid = d[0]
        if self.map_ends_at(pid):
            self.finish_map()
        h = _HANDLERS.get(pid)
        if h is None:
            return
        try:
            h(self, rec.t, d)
        except (struct.error, IndexError):
            self.unknown += 1

    def team_color(self, team: int) -> int:
        if team in (0, 1):
            return self.team_colors[team]
        return 0x808080

    def name_of(self, pid: int) -> str:
        p = self.players.get(pid)
        return p.name if p else f"#{pid}"

    # ------------------------------------------------------------ handlers
    def _map_start(self, t: float, d: bytes) -> None:
        self._stream = MapStream()
        self.players.clear()
        self.map_start_t = t

    def _map_chunk(self, t: float, d: bytes) -> None:
        if self._stream is None:
            self._stream = MapStream()
        self._stream.feed(d[1:])

    def _state_data(self, t: float, d: bytes) -> None:
        self.own_pid = d[1]
        self.fog = P.bgr(d[2], d[3], d[4])
        self.team_colors = [P.bgr(d[5], d[6], d[7]), P.bgr(d[8], d[9], d[10])]
        self.team_names = [P.cstr(d[11:21]), P.cstr(d[21:31])]
        self.gamemode = d[31] if len(d) > 31 else -1
        if self.gamemode == 0 and len(d) >= 32 + 52:
            flags = d[35]
            for team in (0, 1):
                o = 36 + 12 * team
                if flags & (1 << team):
                    self.intel_holder[team] = d[o]
                    self.intel_pos[team] = None
                else:
                    self.intel_holder[team] = -1
                    self.intel_pos[team] = struct.unpack_from("<3f", d, o)
            self.base_pos = [struct.unpack_from("<3f", d, 60), struct.unpack_from("<3f", d, 72)]

    def _fog(self, t: float, d: bytes) -> None:
        self.fog = P.bgr(d[2], d[3], d[4])

    def _move_object(self, t: float, d: bytes) -> None:
        obj = d[1]
        pos = struct.unpack_from("<3f", d, 3)
        if obj in (0, 1):
            self.intel_pos[obj] = pos
            self.intel_holder[obj] = -1
        elif obj in (2, 3):
            self.base_pos[obj - 2] = pos

    def _intel_pickup(self, t: float, d: bytes) -> None:
        p = self.players.get(d[1])
        if p and p.team in (0, 1):
            enemy = 1 - p.team
            self.intel_holder[enemy] = d[1]
            self.intel_pos[enemy] = None

    def _intel_drop(self, t: float, d: bytes) -> None:
        p = self.players.get(d[1])
        pos = struct.unpack_from("<3f", d, 2)
        team = None
        if p and p.team in (0, 1):
            team = 1 - p.team
        else:
            team = next((i for i in (0, 1) if self.intel_holder[i] == d[1]), None)
        if team is not None:
            self.intel_pos[team] = pos
            self.intel_holder[team] = -1

    def _weapon_input(self, t: float, d: bytes) -> None:
        p = self.players.get(d[1])
        if p:
            if (d[2] & 1) and not (p.wkeys & 1):
                p.fire_since = t
            p.wkeys = d[2]

    def _existing(self, t: float, d: bytes) -> None:
        e = P.parse_existing_player(d)
        if e is None:
            self.unknown += 1
            return
        p = self.players.get(e.pid)
        if p is None or p.name != e.name:
            p = Player(e.pid, e.name)
            self.players[e.pid] = p
        p.team, p.weapon, p.tool, p.kills, p.color = e.team, e.weapon, e.tool, e.kills, e.color
        p.alive = e.team != P.TEAM_SPECTATOR

    def _create(self, t: float, d: bytes) -> None:
        c = P.parse_create_player(d)
        if c is None:
            self.unknown += 1
            return
        p = self.players.get(c.pid)
        if p is None or (c.name and p.name != c.name):
            p = Player(c.pid, c.name, color=self.team_color(c.team))
            self.players[c.pid] = p
        p.team, p.weapon = c.team, c.weapon
        p.alive = True
        p.tool = 2

    def _left(self, t: float, d: bytes) -> None:
        self.players.pop(d[1], None)
        for team in (0, 1):
            if self.intel_holder[team] == d[1]:
                self.intel_holder[team] = -1

    def _set_color(self, t: float, d: bytes) -> None:
        p = self.players.get(d[1])
        if p:
            p.color = P.bgr(d[2], d[3], d[4])

    def _set_tool(self, t: float, d: bytes) -> None:
        p = self.players.get(d[1])
        if p:
            p.tool = d[2]

    def _input(self, t: float, d: bytes) -> None:
        p = self.players.get(d[1])
        if p:
            p.keys = d[2]

    def _kill(self, t: float, d: bytes) -> None:
        k = P.parse_kill(d)
        if k is None:
            return
        victim, killer, ktype, respawn = k
        v = self.players.get(victim)
        if v:
            v.alive = False
            v.respawn_at = t + respawn
        kp = self.players.get(killer)
        if kp and killer != victim and ktype not in (5, 6):
            kp.kills += 1
        how = P.KILL_TYPES.get(ktype, str(ktype))
        if ktype in (4, 5, 6) or killer == victim:
            text = f"{self.name_of(victim)} ({how})"
        else:
            text = f"{self.name_of(killer)} [{how}] {self.name_of(victim)}"
        self.feed.append(FeedItem(t, text, "kill"))

    def _chat(self, t: float, d: bytes) -> None:
        if len(d) < 3:
            return
        who, kind = d[1], d[2]
        msg = P.cstr(d[3:])
        if who in self.players and kind in (0, 1):
            msg = f"{self.players[who].name}: {msg}"
        self.feed.append(FeedItem(t, msg, "chat"))

    def _block_action(self, t: float, d: bytes) -> None:
        b = P.parse_block_action(d)
        m = self.map
        if b is None or m is None:
            return
        who, action, x, y, z = b
        if action == 0:
            p = self.players.get(who)
            m.set_block(x, y, z, p.color if p else DEFAULT_BUILD_COLOR)
            return
        if action == 1:
            cells = [(x, y, z)]
        elif action == 2:
            cells = [(x, y, z - 1), (x, y, z), (x, y, z + 1)]
        elif action == 3:
            cells = [(x + i, y + j, z + k) for i in (-1, 0, 1) for j in (-1, 0, 1) for k in (-1, 0, 1)]
        else:
            return
        removed = [c for c in cells if m.remove_block(*c)]
        if self.drop_floating:
            for c in removed:
                self.floating_removed += m.drop_floating(*c)

    def _block_line(self, t: float, d: bytes) -> None:
        b = P.parse_block_line(d)
        m = self.map
        if b is None or m is None:
            return
        who, x1, y1, z1, x2, y2, z2 = b
        p = self.players.get(who)
        col = p.color if p else DEFAULT_BUILD_COLOR
        from .vxl import cube_line
        for (x, y, z) in cube_line(x1, y1, z1, x2, y2, z2):
            m.set_block(x, y, z, col)


_HANDLERS = {
    P.MAP_START: WorldState._map_start,
    P.MAP_CHUNK: WorldState._map_chunk,
    P.STATE_DATA: WorldState._state_data,
    P.FOG_COLOR: WorldState._fog,
    P.EXISTING_PLAYER: WorldState._existing,
    P.CREATE_PLAYER: WorldState._create,
    P.PLAYER_LEFT: WorldState._left,
    P.SET_COLOR: WorldState._set_color,
    P.SET_TOOL: WorldState._set_tool,
    P.INPUT_DATA: WorldState._input,
    P.KILL_ACTION: WorldState._kill,
    P.CHAT_MESSAGE: WorldState._chat,
    P.BLOCK_ACTION: WorldState._block_action,
    P.BLOCK_LINE: WorldState._block_line,
    P.MOVE_OBJECT: WorldState._move_object,
    P.INTEL_PICKUP: WorldState._intel_pickup,
    P.INTEL_DROP: WorldState._intel_drop,
    P.WEAPON_INPUT: WorldState._weapon_input,
}


def new_state(demo: Demo) -> WorldState:
    return WorldState(aos_version=demo.aos_version)
