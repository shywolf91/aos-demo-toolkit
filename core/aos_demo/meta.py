"""Reader for the ``.meta.json`` sidecar written by the server recorder
(``piqueserver_recorder/scripts/demo_recorder.py``).

Event times (``t``) use the same clock as the demo's record times, so a
sidecar value applies at the same ``t`` as the demo.

``PlayerState`` merges the per-player events into one time-indexed track:
``state`` samples (HP, clip, reserve, blocks, grenades), exact ``hp`` events
(SetHP, with the damage source), ``reload`` and ``restock``.
"""
from __future__ import annotations

import bisect
import json
from dataclasses import dataclass, field
from pathlib import Path

FIELDS = ("hp", "clip", "reserve", "blocks", "grenades")


@dataclass(slots=True)
class Snapshot:
    hp: int | None = None
    clip: int | None = None
    reserve: int | None = None
    blocks: int | None = None
    grenades: int | None = None


@dataclass(slots=True)
class Damage:
    t: float
    hp: int
    lost: int                 # HP lost (0 if unknown)
    src: tuple[float, float, float] | None   # attacker position, None = no direction (fall)
    fall: bool


@dataclass(slots=True)
class PlayerState:
    pid: int
    # one entry per change: (t, field index, value); sorted by t
    _t: list[float] = field(default_factory=list)
    _changes: list[tuple[int, int | None]] = field(default_factory=list)
    damage: list[Damage] = field(default_factory=list)

    def _set(self, t: float, name: str, value) -> None:
        self._t.append(t)
        self._changes.append((FIELDS.index(name), value))

    def at(self, t: float, not_before: float = float("-inf")) -> Snapshot:
        """Latest known values at time ``t``, ignoring anything before
        ``not_before`` (e.g. a previous player who had the same id)."""
        lo = bisect.bisect_left(self._t, not_before)
        hi = bisect.bisect_right(self._t, t)
        out = Snapshot()
        for i in range(lo, hi):
            idx, value = self._changes[i]
            setattr(out, FIELDS[idx], value)
        return out

    def damage_between(self, t0: float, t1: float) -> list[Damage]:
        return [d for d in self.damage if t0 < d.t <= t1]


@dataclass(slots=True)
class Meta:
    header: dict
    events: list[dict]
    summary: dict
    path: Path | None = None

    @property
    def demo_file(self) -> str | None:
        return self.summary.get("file")

    def events_of(self, *kinds: str) -> list[dict]:
        return [e for e in self.events if e.get("ev") in kinds]

    def player_state(self, pid: int) -> PlayerState | None:
        """Merged HP/ammo track for one player id, or None if the sidecar has none."""
        ps = PlayerState(pid)
        last_hp: int | None = None
        for e in sorted(self.events, key=lambda e: e.get("t", 0.0)):
            ev, t = e.get("ev"), float(e.get("t", 0.0))
            if ev == "state":
                for row in e.get("p", ()):
                    if row and row[0] == pid:
                        for name, value in zip(FIELDS, row[1:]):
                            ps._set(t, name, value)
                        if row[1] is not None:
                            last_hp = row[1]
            elif e.get("player") != pid:
                continue
            elif ev == "hp":
                hp = e.get("hp")
                lost = (last_hp - hp) if (last_hp is not None and hp is not None) else 0
                ps._set(t, "hp", hp)
                src = e.get("src")
                if lost > 0 or e.get("fall"):
                    ps.damage.append(Damage(t, hp, max(0, lost),
                                            tuple(src) if src else None, bool(e.get("fall"))))
                last_hp = hp
            elif ev == "reload":
                ps._set(t, "clip", e.get("clip"))
                ps._set(t, "reserve", e.get("reserve"))
            elif ev == "restock":
                ps._set(t, "hp", 100)
                ps._set(t, "blocks", 50)
                ps._set(t, "grenades", 3)
                last_hp = 100
        return ps if ps._t or ps.damage else None


def load_meta(path: str | Path) -> Meta:
    path = Path(path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    return Meta(raw.get("header", {}), raw.get("events", []), raw.get("summary", {}), path)


def find_meta(demo_path: str | Path) -> Path | None:
    """The sidecar next to a demo (``x.demo`` or ``x.demo.gz`` -> ``x.meta.json``)."""
    demo_path = Path(demo_path)
    stem = demo_path.name.removesuffix(".gz").removesuffix(".demo")
    cand = demo_path.with_name(stem + ".meta.json")
    return cand if cand.exists() else None
