# core: `aos_demo`

The shared library every other folder builds on. Pure Python + numpy.

| Module | What it does |
|---|---|
| `reader.py` | `read_demo` / `parse_demo` / `write_demo`: the `aos_replay` v1 container. Byte-identical round trip, tolerates a truncated last record. |
| `packets.py` | Packet IDs, kill types, weapons, and struct layouts for 0.75/0.76 server→client packets. |
| `vxl.py` | VXL span decoder, `VXLMap` (`solid` bool + `color` uint32, `[x, y, z]`, 512×512×64), streamed map inflate, block edits, floating-debris removal, `cube_line`, `line_of_sight`. |
| `text.py` | AoS string codec: the game's CP-437 glyph variant (not Python's `cp437`) and the `\xff`-prefixed UTF-8 variant. |
| `state.py` | `WorldState`: applies records in order (map, roster, teams, HP, tools, colours, block edits, kills, chat). |
| `timeline.py` | Player sessions (join → leave) and interpolated pose tracks. |

```python
from aos_demo.reader import read_demo
from aos_demo.timeline import list_sessions

demo = read_demo("match.demo")
print(demo.aos_version, demo.duration, len(demo.records))
for s in list_sessions(demo):
    print(s.describe())
```

## `.demo` format cheat sheet

```
header  : <BB  file_version = 1, aos_version (3 = 0.75, 4 = 0.76)
record* : <f   t    seconds since ENet connect (float32, client ARRIVAL time)
          <H   size
          size bytes: one raw server->client packet, byte 0 = packet ID
EOF     : no footer; a cut-off final record means the client crashed or was killed mid-write
```

Gotchas found in real captures (details in [`../docs/sample-captures.md`](../docs/sample-captures.md)):

1. **The MapStart size field is unreliable.** One sample declares 1,572,864 bytes, but the stream is 534,783 compressed and 2,499,316 inflated. Inflate until the zlib stream ends.
2. **0.75 WorldUpdate size varies.** It's `1 + 24·N`, trimmed to the highest active slot. Parsers that expect exactly 32 slots silently drop every pose.
3. **One file can hold several maps.** MapStart/MapChunk repeat on map rotation.
4. **The update rate varies by server.** We've measured 10, ~16, 30 and 34 Hz. Always measure it.
5. **Arrival time ≠ send time.** ENet batching produces sub-millisecond bursts. Do Δt math in float64.
6. **Packet ID 5** is SetHP server→client (15 B) but HitPacket client→server (3 B). A client demo only contains the recorder's own SetHP.
7. Extension packets (31, 33, 60) show up in real demos. Pass them through untouched.
