"""Reader/writer for aos_replay v1 ``.demo`` files.

Format::

    header : <BB   file_version (1), aos_version (3 = 0.75, 4 = 0.76)
    record*: <f    t (float32 seconds since connect)
             <H    size
             size bytes of one raw S->C packet (byte 0 = packet id)

A truncated final record (recorder killed mid-write) is tolerated and kept in
``Demo.trailing`` so that read -> write round-trips byte-for-byte.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

HEADER = struct.Struct("<BB")
REC_HEAD = struct.Struct("<fH")

AOS_075 = 3
AOS_076 = 4


@dataclass(slots=True)
class Record:
    t: float          # float64 copy of the float32 timestamp
    data: bytes       # raw packet, data[0] = packet id
    t_raw: bytes = b""  # original 4 timestamp bytes (exact round-trip)

    @property
    def pid(self) -> int:
        return self.data[0] if self.data else -1


@dataclass(slots=True)
class Demo:
    file_version: int
    aos_version: int
    records: list[Record] = field(default_factory=list)
    trailing: bytes = b""

    @property
    def duration(self) -> float:
        return self.records[-1].t if self.records else 0.0


def read_demo(path: str | Path) -> Demo:
    """Read a .demo, or a gzip-compressed one (.demo.gz, detected by content)."""
    raw = Path(path).read_bytes()
    if raw[:2] == b"\x1f\x8b":
        import gzip
        raw = gzip.decompress(raw)
    return parse_demo(raw)


def parse_demo(raw: bytes) -> Demo:
    if len(raw) < 2:
        raise ValueError("file too short to be a .demo")
    fv, av = HEADER.unpack_from(raw, 0)
    demo = Demo(fv, av)
    recs = demo.records
    i, n = 2, len(raw)
    unpack = REC_HEAD.unpack_from
    while i + 6 <= n:
        t, size = unpack(raw, i)
        end = i + 6 + size
        if end > n:
            break
        recs.append(Record(float(t), raw[i + 6:end], raw[i:i + 4]))
        i = end
    demo.trailing = raw[i:]
    return demo


def write_demo(demo: Demo, path: str | Path) -> None:
    Path(path).write_bytes(serialize_demo(demo))


def serialize_demo(demo: Demo) -> bytes:
    out = bytearray(HEADER.pack(demo.file_version, demo.aos_version))
    for r in demo.records:
        out += r.t_raw if len(r.t_raw) == 4 else struct.pack("<f", r.t)
        out += struct.pack("<H", len(r.data))
        out += r.data
    out += demo.trailing
    return bytes(out)
