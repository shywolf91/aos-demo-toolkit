---
name: aos-demo-tooling
description: Reading, writing, trimming and archiving Ace of Spades .demo files (aos_replay v1). Use when implementing the .demo reader/writer, keyframe trimming with VXL re-baking, timestamp rebasing, name anonymization or chat stripping, .demoz/.zst compression, map-rotation splitting, or the hacker-evidence clip repository (manifest.json / labels.json).
---

# `.demo` tooling (`aos_demo`, `aos_trim`)

## Binary format (aos_replay v1)

```
offset 0 : <BB   FILE_VERSION=1, aos_version (3 = 0.75, 4 = 0.76)
then     : repeat until EOF
           <f  t      seconds since ENet CONNECT (time() - start_time), float32
           <H  size   payload length
           size bytes unmodified S->C packet payload (byte 0 = packet ID)
```
- Reference writer: `aos_replay/record.py` uses native `'BB'`/`'fH'` (identical to `<` on x86, 6-byte record header). **Always write `'<fH'`.**
- There is no footer, index or checksum. A short last record means the recorder died: keep the valid prefix and report `truncated=True`.
- Timestamps are monotonic non-decreasing in practice. Clamp, and warn on regressions.
- The playback server (`playback.py`) reads StateData byte 1 as the spectator's ID and replays packets against wall-clock time. That is why every demo **must** start with MapStart/MapChunk and StateData. Recording mid-match is useless without them.
- One file can hold **several maps** (`long-session.demo` has 3 MapStarts). Each MapStart begins a new map epoch.
- Compatible readers: aos_replay, IV of Spades, ZeroSpades, OpenSpades Staff Tools, VierEck's `replay.py` (same `BB` + `fH` framing). `.demoz` (IV of Spades) is a compressed variant that legacy aos_replay can't read. Confirm the exact container from IV of Spades source before writing it (see the `aos-researcher` agent).

## Reader API shape (target)

```python
@dataclass(slots=True, frozen=True)
class Record:  t: float; data: bytes            # t widened to float64 on read
    @property
    def pid(self) -> int: return self.data[0]

class Demo:
    file_version: int; aos_version: int; records: list[Record]; truncated: bool
    @classmethod
    def read(cls, path) -> "Demo"              # mmap + struct.Struct('<fH').unpack_from
    def write(self, path) -> None              # byte-identical when unmodified
    def iter_typed(self) -> Iterator[Packet]   # decoded dataclasses, Unknown(raw) fallback

class WorldState:                              # driven by Demo records
    map: VXLMap; players: dict[int, PlayerState]; recorder_id: int | None
    gamemode: CTFState | TCState; t: float
    def apply(self, rec: Record) -> None
```
Large files (40 MB, 400k records) should parse in < 2 s. Use `mmap` and a single precompiled `Struct`, and decode lazily.

## Keyframe trimming (`aos_trim.trim(demo, t_start, t_end)`)

You can't cut bytes, because the client would have no map and no roster. Re-bake a keyframe:

1. **Simulate** `WorldState` over every record with `t < t_start`. This includes block edits, colours, roster joins/leaves, team/weapon changes, intel state and scores.
2. **Emit the keyframe at `t = 0.0`**, in this order:
   1. MapStart (`<I` len of raw VXL; 0.76 adds crc + name), then MapChunks: `zlib.compress(encode_vxl(live_map), 9)` split at 8192 B.
   2. Pass-through EP packets seen before the cut (31/33/60) if present. They are harmless.
   3. StateData with the **live** fog/team colours, scores, intel holder/positions, and the original recorder ID in byte 1.
   4. ExistingPlayer (9) for every connected non-recorder player: current team, weapon, held tool, kills, colour, name.
   5. CreatePlayer (12) for players who are alive at `t_start`, at their last WorldUpdate position. A fresh client otherwise shows them as dead until their next respawn.
   6. The last SetTool/SetColour per player if they differ from the defaults implied above.
   7. Optionally one synthetic WorldUpdate built from the last known poses, so the first frame isn't empty.
3. **Rebase**: for each record with `t_start ≤ t ≤ t_end`, write `t - t_start` (clamp ≥ 0, and add a small epsilon after the keyframe records so ordering is stable).
4. If `[t_start, t_end]` crosses a MapStart, split it into per-map outputs or stop at the boundary. Never splice maps.
5. **Validate**: re-read the output, simulate to its end, and assert that the map at rebased `0` equals the original live map at `t_start`. Also check the roster.

## Anonymization and stripping

- Names appear in ExistingPlayer (9), CreatePlayer (12), **and chat text** (kill feeds, `/pm`, system messages like "X joined"). Map each real name to `Player{pid:02d}` (stable per file). Replace names inside chat by matching the known-name set, longest first.
- Chat strip: drop ID 17 entirely, or keep only `type == 2` system lines after redaction.
- Server identity: the welcome/MOTD chat and the StateData team names may identify the server. Offer `--redact-server`.
- Keep the anonymization mapping in a **separate** `private/mapping.json`. It never goes into the evidence repo.

## Compression

- `.demo.zst` (`zstandard`, level 19, long mode) is the default archive format and typically gives about 5–10× (WorldUpdate floats compress well).
- `.demo.gz` matches VierEck's optional `USE_GZIP`.
- `.demoz`: write it only once the IV of Spades container is confirmed. Reading it is a nice-to-have.

## Evidence repository layout

See [reference/evidence-repo.md](reference/evidence-repo.md) for the full `manifest.json` / `labels.json` schema.

```
evidence/
  manifest.json            # one entry per clip; content-addressed
  labels.json              # human/model labels, many per clip
  clips/<hash[:2]>/<hash>.demo.zst      # hash = BLAKE2b-256 hex
  sidecars/<hash>.meta.json       # server HitPacket sidecar when available
```

## Tests to keep green

- Round-trip: `Demo.read(p).write(q)` gives byte-identical files for both samples.
- Trim `[60, 90]` on the observer demo, re-read it, then check that the WorldState map hash at 0 equals the original map hash at 60.
- Anonymize, then grep the output bytes for every original name (CP437-encoded). There must be zero hits.
