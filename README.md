# Ace of Spades Demo Toolkit

Open tools and research for **Ace of Spades Classic 0.75 / 0.76** `.demo` recordings (the `aos_replay` v1 format,
written by OpenSpades, ZeroSpades, IV of Spades and `aos_replay/record.py`).

It's built for server staff and the community, especially **aloha.pk**. The goal is to turn a demo into evidence
people can actually look at:

- **Watch** any player's first-person view as an `.mp4`, even when the demo was recorded by someone else or a spectator.
- **Measure** aim behaviour around every kill, using research-grade features adapted from the XGuardian paper (Zhang et al.).
- **Understand** the format: documented, tested parsing that holds up on real multi-hour, multi-map captures.

> ⚖️ **Nothing here is an automatic cheat detector.** Flags only rank kills for a human to review.
> Always watch the footage, and never ban on a number alone.

---

## Repository layout

| Folder | What's inside | Status |
|---|---|---|
| [`core/`](core/) | `aos_demo`: `.demo` reader/writer, packet structs, VXL map codec, world-state simulation, player sessions and pose tracks | ✅ working, tested |
| [`demo-to-mp4/`](demo-to-mp4/) | `aos_render` + `demo2mp4.py`: headless ModernGL renderer for player POV videos, with HUD, kill feed, KV6 models, ESP/reveal review overlays | ✅ working, tested |
| [`zhang-research/`](zhang-research/) | `aos_forensics`: XGuardian-style kill-window aim analysis with live-map line-of-sight, CSV feature export | ✅ working, research stage |
| [`docs/`](docs/) | Measurements from real captures and a source list | 📚 |
| [`tests/`](tests/) | pytest suite built on synthetic demos; integration tests run on real captures if you have them | ✅ |
| [`.claude/`](.claude/) | Our [Claude Code](https://claude.com/claude-code) agents and skills (protocol, rendering, forensics, server/bot) | 🤖 optional |

Planned folders (not built yet): demo **trimming and anonymization** with keyframe re-baking, **2D minimap and heatmap** visualizations,
a non-blocking **Piqueserver recorder script** with a hit sidecar, and **Checkbot** (`!demos`, `!audit`, `!clip`) integration.

---

## Quick start

Requires **Python 3.11+**. Rendering also needs **ffmpeg** on `PATH` and an OpenGL 3.3 GPU.

```powershell
git clone https://github.com/shywolf91/aos-demo-toolkit
cd aos-demo-toolkit
python -m pip install -e ".[render,dev]"
python -m pytest -q
```

### Render a player's POV

```powershell
demo2mp4 match.demo --list                                   # who's in it
demo2mp4 match.demo "PlayerName" -o player.mp4               # whole session
demo2mp4 match.demo "PlayerName" --start 1234 --duration 10  # a clip
demo2mp4 match.demo "PlayerName" --start 1234 --duration 10 --esp   # staff review overlay
```

Player and weapon models are read from **your own** Ace of Spades install (`C:\Ace of Spades\kv6`, or `--models DIR`).
No game assets are included. Without them, players are drawn as boxes. More in [`demo-to-mp4/README.md`](demo-to-mp4/README.md).

### Run the aim analysis

```powershell
aos-forensics aim match.demo --out results/
```

This prints a per-player table and a list of flagged kills, and writes `aim_ticks.csv`, `aim_windows.csv` and `aim_players.csv`.
The method and its limits are in [`zhang-research/README.md`](zhang-research/README.md).

---

## Research summary

### 1. The `.demo` format in practice

The format is simple: a `<BB` header, then `<f time><H size><packet>` records. Real files break the assumptions of older tools, though.
We checked two real 0.75 captures end to end (272 s and 2.75 h; [`docs/sample-captures.md`](docs/sample-captures.md)):

- **WorldUpdate is variable length** in 0.75 (`1 + 24·N`, trimmed to the highest active slot). A popular older script accepted only the
  32-slot size and silently decoded **zero** player positions from both files.
- **The MapStart size field lies.** It declared 1.57 MB, but the real stream was 0.53 MB compressed and 2.50 MB inflated. You have to inflate until the zlib stream ends.
- **Several maps fit in one file.** The 2.75 h capture holds 3 map rotations.
- **The update rate depends on the server**: piqueserver defaults to 10 Hz, and we've measured ~16, 30 and 34 Hz. Hardcoding a rate breaks timing.
- **Timestamps are client arrival times.** ENet batching produces sub-millisecond bursts, so raw Δt can't be used as server time.
  float32 timestamps also drop to ~1 ms resolution after ~2.3 h.
- Every byte is accounted for: both files parse to EOF with zero trailing bytes, the map decodes to exactly 262,144 columns, and
  read → write round-trips byte for byte.

### 2. Rendering anyone's view from any demo

A demo records what the server sent to one client, which includes every nearby player's position and view direction.
`demo2mp4` replays that into a voxel world (block edits and falling debris included), interpolates poses to the video
frame rate, and raymarches each frame on the GPU. A spectator's demo can therefore produce a POV video for every player in the match.
The `--esp` and `--reveal` overlays show staff what a wallhack *would* see, so it's easy to check whether someone's aim follows hidden players.

### 3. Aim forensics (the Zhang research)

We adapted **XGuardian** (Zhang, Sun & Qian, USENIX Security '26) to AoS. It takes a 1.0 s + 0.5 s window of pitch/yaw
around every kill and describes the trajectory with angular velocity, acceleration and direction change. On top of that, AoS demos carry
the **live voxel map**, so we raycast line of sight and add wallhack and pre-aim signals:

| Flag | Signature |
|---|---|
| `snap_lock` | ≥ 30° in one tick, then locked within 3° of the head until the kill |
| `occluded_track` | Aim follows a fully hidden target that is *moving* (≥ 5° of bearing over ≥ 0.2 s) |
| `preaim` | Aim was already on a moving hidden target at the moment they came into view |

Results on the two local captures (407 aim kills): **0 flags** in the 272 s match, and **8 flags out of 362 clean kills** in the 2.75 h session.
Those 8 are review leads, not verdicts. False positives we found and fixed along the way:

- **A single line-of-sight ray** made peeking over cover look like aiming through walls. Now *all* of head centre, top, sides and chest must be blocked.
- **Holding an angle** on a still, hidden enemy is normal play. Only tracking a *moving* hidden target counts.
- **Arrival bursts** (sub-ms ENet batching) would turn into huge fake angular speeds. Derivatives now use a reconstructed server tick clock.
- **Default names** (`Deuce`, `Deuce1`…) merge many people, so analyse per session instead.

**What we need next: labelled data.** If you're staff and have demos of confirmed cheaters (or confirmed clean
players), the thresholds can be tuned and a classifier trained on the tick sequences, as in the paper. Please share them privately, not in public issues.

---

## Privacy and ethics

- **Never commit real demos, renders or CSV outputs** to this repo. They contain player names, and client auto-record filenames
  encode the server IP. `.gitignore` blocks `*.demo`, `*.mp4`, `out/` and similar files.
- Use the tools to **review**, not to accuse. Post findings to staff channels, not public threads.
- Don't commit bot tokens, webhook URLs, ban databases or staff lists (for example Checkbot `data/`). Use environment variables.

## Contributing

- Code style: Python 3.11+, type hints, `from __future__ import annotations`, explicit `<` endianness in every `struct` format, numpy for bulk data.
- Parsers must be **total**: keep unknown packets as raw records, never raise on them.
- Add a test using the synthetic demo builder in `tests/fixtures/synth.py` (don't hand-edit bytes).
- Integration tests run on real captures when `AOS_SAMPLES_DIR` points to a folder with them, and skip otherwise.
- Open questions (IV of Spades `.demoz` container, extension `0xE8`, TC state layout, 0.76 map CRC, exact movement constants) are listed in [`docs/sources.md`](docs/sources.md). Answers with sources are very welcome.

## Credits and references

- [BR-/aos_replay](https://github.com/BR-/aos_replay): the `.demo` format, plus the siecvi fork used by ZeroSpades
- [piqueserver protocol docs](https://www.piqueserver.org/aosprotocol/) and [piqueserver](https://github.com/piqueserver/piqueserver)
- [VierEck/aos-stuff](https://github.com/VierEck/aos-stuff) (in-server recorder) and IV of Spades
- Zhang, Sun & Qian, *XGuardian*, USENIX Security 2026
- The aloha.pk community

Full list: [`docs/sources.md`](docs/sources.md). Ace of Spades is a trademark of its respective owners; this project is unaffiliated and ships no game assets.

## License

[MIT](LICENSE)
