"""AoS string codec: the game's CP-437 variant, plus the ``\\xff``-prefixed UTF-8 variant.

Python's ``cp437`` codec is not the AoS character set: it maps 0x01-0x1F and
0x7F to ASCII control characters, while the game draws the CP-437 glyphs
(☺ ☻ ♥ … ▲ ▼). Rules, from the AoS 0.75.015 client doc ("Character sets"):

- NUL ends the string in both variants.
- A string that starts with ``\\xff`` and whose remainder is valid UTF-8 is
  UTF-8 (the ``\\xff`` is dropped). Anything else is CP-437.
- In the UTF-8 variant 0x01-0x08 are colour codes (kept as-is here) and
  0x09-0x1F other than ``\\n`` become U+FFFD.
- Writing: CP-437 if every character fits, else ``\\xff`` + UTF-8.

Decoding never fails: every byte has a CP-437 glyph. Only encoding can, and
the UTF-8 fallback covers that.
"""
from __future__ import annotations

# 0x00-0x1F as the game draws them; \n and \r stay line breaks.
_LOW = ("\x00☺☻♥♦♣♠•◘○\n♂♀\r♫☼"
        "►◄↕‼¶§▬↨↑↓→←∟↔▲▼")
_DECODE = "".join(
    _LOW[i] if i < 0x20 else "⌂" if i == 0x7F else bytes([i]).decode("cp437")
    for i in range(256)
)
_ENCODE = {ch: i for i, ch in enumerate(_DECODE)}
assert len(_DECODE) == 256 and len(_ENCODE) == 256

UTF8_PREFIX = 0xFF
UTF8_COLOR_CODES = range(0x01, 0x09)  # team 1, team 2, unspecified, red, green, normal, gray, yellow


def decode(b: bytes) -> str:
    """Decode an AoS string; stops at the first NUL."""
    b = b.split(b"\x00", 1)[0]
    if b[:1] == b"\xff":
        try:
            s = b[1:].decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            return "".join("�" if 0x09 <= ord(c) < 0x20 and c != "\n" else c for c in s)
    return "".join(_DECODE[i] for i in b)


def encode(s: str) -> bytes:
    """Encode for the wire (no NUL terminator): CP-437 when possible, else ``\\xff`` + UTF-8."""
    try:
        out = bytes(_ENCODE[c] for c in s)
    except KeyError:
        return b"\xff" + s.encode("utf-8")
    # CP-437 0xFF is NBSP: a leading one would be read back as the UTF-8 marker.
    return b"\xff" + s.encode("utf-8") if out[:1] == b"\xff" else out
