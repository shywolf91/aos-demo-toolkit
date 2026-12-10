# Ace of Spades Demo Toolkit — Claude Code guide

Toolkit for **Ace of Spades Classic 0.75 / 0.76** `.demo` files (the `aos_replay` v1 format). It covers parsing, player-POV video rendering, tactical visualization, trimming and evidence archiving, anti-cheat and lag forensics, and server-side recording on Piqueserver.

> Status (2026-12-08): `aos_demo` (reader/writer, packets, VXL, WorldState, sessions/pose tracks) and `aos_render/headless` (ModernGL POV renderer, `demo2mp4.py` CLI) exist and are tested, as does `aos_forensics/aim.py` (XGuardian-style kill-window aim features + occlusion flags, `python -m aos_forensics aim <demo>`), and `aos_viz` (top-down minimap replay, heatmaps, isometric voxel time-lapse; `python -m aos_viz --help`, needs Pillow, ffmpeg for video). `piqueserver_recorder/scripts/demo_recorder.py` (server-side recorder, viewer id 33 or a pool id, own WorldUpdates when the server sends none, optional `.demo.gz`, `.meta.json` hit/HP sidecar) exists and is tested against a fake server (`tests/test_recorder.py`) and a live Piqueserver 1.4.2. `live-recorder/aos_liverec` (headless spectator client for live servers: stdlib-only ENet + range coder, random names, spoofable `/client` profile, per-map files, keyframed `max_minutes` splits, reconnects, systemd unit; `python -m aos_liverec --help`) exists and is tested against a fake ENet server, C ENet (pyenet) and a live Piqueserver 1.4.2. The rest of `aos_forensics` and the other packages below are still **planned**.

## Architecture map (planned)

Public repo: https://github.com/shywolf91/aos-demo-toolkit. Packages live in topic folders; `pyproject.toml` maps them (`pip install -e .[render,dev]`), and the root `conftest.py` puts the folders on `sys.path` for pytest.

```
core/aos_demo/               Core: .demo reader/writer, packet structs, VXLMap codec, world/player state tracker
aos_trim/                    Keyframe trimming, VXL re-baking, anonymization, .demoz/.zst, evidence repo
demo-to-mp4/aos_render/      .demo -> .mp4 (CLI: demo-to-mp4/demo2mp4.py)
  client/                    Pipeline A: Xvfb + py3 playback server + ZeroSpades/OpenSpades + ffmpeg x11grab
  headless/                  Pipeline B (preferred): ModernGL DDA raymarcher / Numba CPU raycaster -> ffmpeg pipe
tactical-viz/aos_viz/        events.py (one-pass extraction), minimap, heatmap (movement/kills/nests/digging/building/grief), timelapse (iso voxel), CLI `aos-viz`
zhang-research/aos_forensics/  XGuardian (Zhang et al.) aim study; later lag/flood/ESP/noclip/grief signals, ML export
piqueserver_recorder/       Server-side recorder: scripts/demo_recorder.py (+ .meta.json hit sidecar), README, config.example.toml, live_test/
live-recorder/aos_liverec/   Client-side live recorder: joins a server as a spectator and writes client .demo files (stdlib only)
tests/             pytest; fixtures/ holds small synthetic demos; real captures via $AOS_SAMPLES_DIR
docs/              sources.md, sample-captures.md (empirical findings)
```

Dependency direction: everything depends on `aos_demo`; nothing depends on `aos_render`, `aos_viz`, or `aos_forensics`. `piqueserver_recorder` must import **only** stdlib and pyspades/piqueserver, because it runs inside the game server. `aos_liverec` imports **only** stdlib (it deploys to a bare Linux VM); its tests may use `aos_demo`.

## Skills and agents

| Skill (`.claude/skills/`) | Covers |
|---|---|
| `aos-protocol` | Packet layouts 0.75/0.76/EP, CP437, VXL span codec, BlockAction/BlockLine rules |
| `aos-demo-tooling` | `.demo` framing, keyframe trimming, VXL re-bake, anonymization, compression, evidence repo schema |
| `aos-forensics-ml` | Δt lag/stall/jitter, packet floods, aimbot/ESP/noclip/grief features, raycasts, ML datasets |
| `aos-rendering-viz` | Both `.demo -> .mp4` pipelines, minimaps, heatmaps, 3D time-lapses |

| Agent (`.claude/agents/`) | Owns |
|---|---|
| `protocol-engineer` | `aos_demo`, `aos_trim`, binary tests |
| `voxel-viz-engineer` | `aos_render`, `aos_viz` |
| `forensics-ml-analyst` | `aos_forensics`, datasets, audit reports |
| `protocol-reviewer` | Read-only check of any binary/byte-level change against the spec and real captures |
| `aos-researcher` | Web/source research; updates `docs/sources.md` |

## Coding standards

- Python **3.11+**, full type hints, `from __future__ import annotations`, dataclasses (`slots=True`) for packet records.
- Binary I/O: always give an explicit `<` endianness in `struct` formats (`'<fH'`, never `'fH'`). Precompile `struct.Struct` objects for hot loops.
- Bulk data: numpy. The VXL map is `solid: np.ndarray[bool] (512,512,64)` + `color: np.ndarray[uint32] (512,512,64)` indexed `[x, y, z]`. Vectorize per-tick math over players.
- Strings: decode with `aos_demo.text.decode` (NUL-terminated; the game's CP-437 glyph variant, or UTF-8 after a `\xff` prefix), encode with `aos_demo.text.encode`. Never use Python's `cp437` codec directly: it turns 0x01–0x1F/0x7F into control characters instead of ☺☻♥…⌂. Decoding can't fail (every byte has a glyph); only encoding can, and it falls back to `\xff` + UTF-8.
- Parsers must be **total**: unknown packet IDs and short payloads are kept as raw records and counted, never raised. A demo must round-trip byte-for-byte through read → write.
- Piqueserver code: never block the reactor. Use no sync disk I/O in packet hooks: buffer in memory, then flush from a thread (`reactor.callInThread` / `deferToThread`) or `LoopingCall`.
- Heavy optional deps (`moderngl`, `numba`, `pyarrow`, `zstandard`, `matplotlib`) are imported lazily inside the module that needs them.
- Never commit `.demo` captures containing real player names/IPs or any bot data (tokens, staff lists).

## Testing

```powershell
python -m pytest -q
```
- Unit tests use small synthetic demos built in `tests/fixtures/` (generate them with the writer; don't hand-edit bytes).
- Integration tests read real captures from `$env:AOS_SAMPLES_DIR` and skip when it's unset. Current local samples are in `C:\Users\shywolf91\Downloads\`:
  - `observer-44b554fe7201e540408ba49ce6d4fd0e.demo`: 3.1 MB, 0.75, 272 s, 1 map, 13-slot WorldUpdates.
  - `long-session.demo` (local filename in `CLAUDE.local.md`): 41 MB, 0.75, 9,916 s (2.75 h), **3 MapStarts**, variable WorldUpdate sizes.
- Required invariants: (1) the map inflates to exactly 262,144 columns with every byte consumed, (2) WorldUpdate orientation vectors have norm ≈ 1 for occupied slots, (3) read→write round-trips byte-identically, (4) a trimmed demo re-parses and its first map equals the live map at `t_start`.

## `.demo` cheat sheet

```
header  : <BB  file_version=1, aos_version (3 = 0.75, 4 = 0.76)
record* : <f   t  (seconds since ENet connect, float32)
          <H   size
          size bytes raw S->C packet; byte 0 = packet ID
EOF     : no footer; a truncated final record = crash/kill mid-write, tolerate it
```

| ID | Name | Notes |
|---|---|---|
| 2 | WorldUpdate | 0.75: `1+24*N`, slot index = player ID, all-zero = empty, **N varies** (trimmed to highest active slot); 0.76: `1+25*N` indexed |
| 5 | SetHP (S→C) / HitPacket (C→S) | Only SetHP for the **recorder** appears in a client demo |
| 15 | StateData | byte 1 = **recorder's own player ID**; 32 B + 52 B CTF block (84 B total in samples) |
| 18/19 | MapStart / MapChunk | chunks are 8192 B of one zlib stream; **may repeat** per map rotation |

## Critical gotchas

1. **Inverted Z:** `z=0` is the sky, `z=63` is water/bottom. "Up" means `z` decreasing. Falling increases `z`.
2. **Packet ID 5 is overloaded.** S→C SetHP (15 B) ≠ C→S HitPacket (3 B). Client demos never show other players' hits. Hit-level forensics need the server-side sidecar.
3. **The MapStart size field is unreliable.** The sample declares 1,572,864, but the stream is 534,783 compressed and 2,499,316 inflated. Inflate until the zlib stream ends.
4. **WorldUpdate size varies** in 0.75. The existing `Downloads\demo.py` only accepts `1+32*24` and silently skips every WorldUpdate in both sample files. Don't copy that assumption.
5. **Update rate varies by server.** Piqueserver defaults to 10 Hz. The PDF capture ran at ~16 Hz, and both local samples show a **~30 Hz** median (29–33 ms). Always measure; never hardcode.
6. **Arrival time ≠ send time.** Demos timestamp client receipt. ENet batching produces sub-millisecond Δt bursts (observer p1 ≈ 0.1 ms). Use paired early+late Δt as jitter, not stalls.
7. **OpenSpades crashes on chat floods** during fast-forward. Pipeline A must drop ID 17 while seeking.
8. **Trimming requires re-baking a keyframe.** Simulate `0 → t_start`, emit fresh MapStart+MapChunk of the *live* map, StateData, ExistingPlayer roster, then rebased records. Never just cut bytes.
9. **float32 timestamps lose precision:** about 1 ms ULP after ~2.3 h (long-session sample). Do Δt math in float64 after reading, and don't accumulate float32.
10. **`aos_replay/playback.py` is Python 2** (`ord(data[0])`, str packing). Port it before reusing it.
11. **The recorder targets Piqueserver (Python 3)**, as decided 2026-12-08. Ask for the real Piqueserver install path. `piqueserver_recorder` runs on the server's interpreter, which may predate 3.11. It is the only code exempt from the 3.11+ rule: it avoids 3.10+ syntax and uses only stdlib + pyspades/piqueserver.
12. Extension packets appear in real demos: 31 (EP handshake init, 5 B), 33 (version get), 60 (ExtInfo, e.g. ext 192 + undocumented 0xE8). Pass them through untouched. Piqueserver sends 31 **between MapChunks** (right after the first batch), so a map download ends only at a packet outside `MAP_TRANSFER_PASSTHROUGH` (use `WorldState.map_ends_at`).

## Reference material

- Primary analysis PDF: `C:\Users\shywolf91\Downloads\Ace of Spades Demo Analysis.pdf`
- Reference implementation: `C:\Users\shywolf91\Downloads\aos_replay-master\aos_replay-master\` (`record.py`, `playback.py`)
- External sources: `docs/sources.md`. Empirical sample stats: `docs/sample-captures.md`.
