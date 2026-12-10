"""What the server and other players see of the recorder: its name, and the
client it claims to be.

Names: each connection gets a fresh, plausible player name (AoS caps names at
15 characters). Names already used are remembered in a history file, so a
name never comes back, and names of players already on the server are
skipped.

Client profiles: the answers to the extension handshake (HandShakeInit 31,
VersionGet 33, ExtInfo 60), copied from the real clients' source, plus the
ENet connect parameters each client uses. Piqueserver's ``/client`` (open to
every player) prints what the VersionResponse says:

    openspades          "OpenSpades v0.1.5 on Windows 10"
    openspades-linux    "OpenSpades v0.1.5 on Linux"
    voxlap              "Probably Voxlap v0.75 on Windows"  (never answers)
    betterspades        "BetterSpades v0.1.5 on BetterSpades (Windows) <hash>"
                        (set ``os_info`` to a real build's string)
"""
from __future__ import annotations

import os
import random
import struct
from dataclasses import dataclass, field, replace
from pathlib import Path

from .enet import ConnectParams

MAX_NAME = 15


# --------------------------------------------------------------- profiles
@dataclass(frozen=True, slots=True)
class ClientProfile:
    key: str
    answers_handshake: bool          # replies to 31/33/60 at all (vanilla 0.75 doesn't)
    client: str = "o"                # VersionResponse magic byte
    version: tuple[int, int, int] = (0, 1, 5)
    os_info: str = "Windows 10"
    # Extensions we claim in reply to the server's ExtInfo.
    #   "intersect": reply with the server's list ∩ ``extensions`` (OpenSpades)
    #   "fixed":     always reply with ``extensions`` (BetterSpades)
    ext_mode: str = "intersect"
    extensions: tuple[tuple[int, int], ...] = ((192, 1),)
    join_player_id: str = "zero"     # ExistingPlayer id byte: "zero" (OpenSpades) or "own"
    name_field: int = 16             # OpenSpades writes the name padded to 16 bytes; 0 = NUL-terminated
    incoming_bandwidth: int = 0
    outgoing_bandwidth: int = 0

    def connect_params(self) -> ConnectParams:
        return ConnectParams(channels=1, incoming_bandwidth=self.incoming_bandwidth,
                             outgoing_bandwidth=self.outgoing_bandwidth)

    # -------- replies (each returns the AoS packet to send, or None)
    def handshake_reply(self, packet: bytes) -> bytes | None:
        if not self.answers_handshake:
            return None
        challenge = packet[1:5] if len(packet) >= 5 else b"\0\0\0\0"
        if self.client == "B":
            return bytes([32]) + packet[1:]          # BetterSpades echoes the whole payload
        return bytes([32]) + challenge

    def version_reply(self, packet: bytes) -> bytes | None:
        if not self.answers_handshake:
            return None
        if len(packet) > 1 and self.client == "o":
            return None      # "enhanced" VersionGet: handled by version_enhanced()
        return (bytes([34, ord(self.client)]) + bytes(self.version)
                + self.os_info.encode("utf-8", "replace") + b"\0")

    def version_enhanced(self, packet: bytes) -> list[bytes]:
        """OpenSpades' reply to a VersionGet that lists property ids: one
        packet (id 9, 'x') per requested property, as NetClient.cpp sends it."""
        if not self.answers_handshake or self.client != "o" or len(packet) <= 1:
            return []
        # NetClient::SendVersionEnhanced keeps one writer and sends it after
        # each property, so every packet repeats the earlier ones.
        out = []
        buf = bytearray([9]) + b"x"
        for prop in sorted(set(packet[1:])):
            if prop == 0:
                payload = bytes(self.version) + b"OpenSpades"
            elif prop == 1:
                payload = b"en_US"
            elif prop == 2:
                payload = struct.pack("<I", 1)            # SupportsUnicode
            else:
                payload = b""
            buf += bytes([prop, len(payload)]) + payload
            out.append(bytes(buf))
        return out

    def ext_reply(self, packet: bytes) -> bytes | None:
        if not self.answers_handshake:
            return None
        if self.ext_mode == "fixed":
            exts = list(self.extensions)
        else:
            offered = set()
            if len(packet) >= 2:
                n = packet[1]
                for i in range(n):
                    j = 2 + 2 * i
                    if j < len(packet):
                        offered.add(packet[j])
            exts = [(e, v) for e, v in self.extensions if e in offered]
        return bytes([60, len(exts)]) + b"".join(bytes(x) for x in exts)

    def join_packet(self, own_id: int, name: str, team: int = -1) -> bytes:
        """ExistingPlayer (9): what a client sends to join a team."""
        pid = own_id if self.join_player_id == "own" else 0
        raw = name.encode("ascii", "replace")[:MAX_NAME]
        if self.name_field:
            raw = raw.ljust(self.name_field, b"\0")
        else:
            raw += b"\0"
        return (struct.pack("<BBbBBI", 9, pid & 0xFF, team, 0, 2, 0) + bytes((0, 0, 0)) + raw)


PROFILES: dict[str, ClientProfile] = {
    "openspades": ClientProfile("openspades", True, "o", (0, 1, 5), "Windows 10",
                                incoming_bandwidth=100000, outgoing_bandwidth=100000),
    "openspades-linux": ClientProfile("openspades-linux", True, "o", (0, 1, 5), "Linux",
                                      incoming_bandwidth=100000, outgoing_bandwidth=100000),
    "voxlap": ClientProfile("voxlap", False, join_player_id="own", name_field=0),
    "betterspades": ClientProfile("betterspades", True, "B", (0, 1, 5),
                                  "BetterSpades (Windows)", ext_mode="fixed",
                                  extensions=((0x00, 1), (0xC0, 1), (0xC1, 1), (0xC2, 1)),
                                  join_player_id="own", name_field=0),
}


def make_profile(key: str, os_info: str | None = None,
                 version: tuple[int, int, int] | None = None) -> ClientProfile:
    try:
        p = PROFILES[key]
    except KeyError:
        raise ValueError(f"unknown client profile {key!r}; use one of {sorted(PROFILES)}") from None
    if os_info is not None:
        p = replace(p, os_info=os_info)
    if version is not None:
        p = replace(p, version=tuple(version))
    return p


# ------------------------------------------------------------------ names
_ADJ = """swift silent iron dark lucky crazy frosty rusty shadow red blue green
golden lazy wild sneaky angry happy salty toxic mad cold hot quiet loud tiny
big old young fast slow brave cool hyper ultra mega neon atomic cosmic lone
grim sly bold sour sweet chill feral rogue savage stoic misty stormy""".split()
_NOUN = """fox wolf hawk tiger panda bear viper cobra raven falcon shark otter
ghost ninja pirate sniper gunner digger miner builder soldier ranger knight
pilot baron duke king bandit outlaw cowboy noodle potato taco cookie pickle
waffle brick block shovel rifle bullet rocket comet storm blade spade deuce
moose badger lynx yeti golem goblin titan""".split()
_SYL_A = "ka ke ko ra re ro ta to va ve zo za mi ma lu le no ne da di be bo".split()
_SYL_B = "rn rk x z lt nd sh th v n r s k m".split()
_HANDLES = """xd ok yo gg ez pro noob lol kek wtf""".split()


def _cap(w: str) -> str:
    return w[:1].upper() + w[1:]


def _digits(rng: random.Random, lo: int = 1, hi: int = 3) -> str:
    n = rng.randint(lo, hi)
    if n == 2 and rng.random() < 0.4:
        return str(rng.choice(range(80, 100)))           # birth-year style
    if n == 4:
        return str(rng.randint(1990, 2012))
    return "".join(rng.choice("0123456789") for _ in range(n))


def _style_deuce(rng: random.Random) -> str:
    return "Deuce" + _digits(rng, 1, 3)


def _style_camel(rng: random.Random) -> str:
    return _cap(rng.choice(_ADJ)) + _cap(rng.choice(_NOUN))


def _style_word_digits(rng: random.Random) -> str:
    sep = rng.choice(["", "", "_", ""])
    w = rng.choice(_NOUN + _ADJ)
    w = w if rng.random() < 0.5 else _cap(w)
    return w + sep + _digits(rng, 1, 4)


def _style_syllables(rng: random.Random) -> str:
    s = "".join(rng.choice(_SYL_A) for _ in range(rng.randint(2, 3))) + rng.choice(_SYL_B)
    return _cap(s) if rng.random() < 0.6 else s


def _style_lower(rng: random.Random) -> str:
    a, b = rng.choice(_ADJ), rng.choice(_NOUN)
    return (a + b) if rng.random() < 0.5 else (a + "_" + b)


def _style_tagged(rng: random.Random) -> str:
    base = rng.choice([_style_camel, _style_syllables])(rng)
    r = rng.random()
    if r < 0.4:
        return "xX" + base[:9] + "Xx"
    if r < 0.7:
        return base + rng.choice(_HANDLES)
    return "[" + "".join(rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for _ in range(rng.randint(2, 3))) + "]" + base


_STYLES = ((_style_deuce, 18), (_style_camel, 22), (_style_word_digits, 24),
           (_style_syllables, 14), (_style_lower, 12), (_style_tagged, 10))


@dataclass(slots=True)
class NameGenerator:
    """Random plausible names, never repeating one from ``history_path``.

    ``names_file``: optional list of names (one per line) to draw from first;
    a listed name is used at most once, then generated names take over."""
    history_path: Path | None = None
    names_file: Path | None = None
    rng: random.Random = field(default_factory=lambda: random.Random(os.urandom(16)))
    _used: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if self.history_path and self.history_path.exists():
            self._used = {ln.strip().lower() for ln in
                          self.history_path.read_text(encoding="utf-8").splitlines() if ln.strip()}

    def _candidates_from_file(self) -> list[str]:
        if not self.names_file or not self.names_file.exists():
            return []
        names = [ln.strip() for ln in self.names_file.read_text(encoding="utf-8").splitlines()]
        return [n[:MAX_NAME] for n in names if n and not n.startswith("#")]

    def generate(self, avoid: set[str] | None = None) -> str:
        avoid_l = {a.lower() for a in (avoid or ())}
        fresh = [n for n in self._candidates_from_file()
                 if n.lower() not in self._used and n.lower() not in avoid_l]
        if fresh:
            name = self.rng.choice(fresh)
        else:
            styles, weights = zip(*_STYLES)
            for _ in range(1000):
                name = self.rng.choices(styles, weights)[0](self.rng)[:MAX_NAME]
                if (len(name) >= 3 and name.isascii() and name.lower() not in self._used
                        and name.lower() not in avoid_l):
                    break
        self.remember(name)
        return name

    def remember(self, name: str) -> None:
        key = name.lower()
        if key in self._used:
            return
        self._used.add(key)
        if self.history_path:
            self.history_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.history_path, "a", encoding="utf-8") as fh:
                fh.write(name + "\n")
