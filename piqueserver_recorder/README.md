# Server-side `.demo` recorder for Piqueserver

`scripts/demo_recorder.py` is a Piqueserver script that records every map
on the server to an aos_replay v1 `.demo` file. It records what a spectator
sees, plus a `.meta.json` sidecar with every hit packet the server received.
It runs inside the server process. It is not a connection, so it takes no
player slot and sends nothing to players.

Operators and staff: start with **[GUIDE.md](GUIDE.md)** (install, admin
commands, day-to-day running, watching demos, using the sidecar for reports).

```
piqueserver_recorder/
  GUIDE.md                   operator and staff guide
  COMPARISON.md              vs aloha's demorec.py: what 0.3.0 adopted and why
  scripts/demo_recorder.py   the script (copy this onto the server)
  config.example.toml        every option, with defaults
  live_test/bots.py          two test bots for a local server
  live_test/compare.py       checks server demos against a bot's client demo
```

Unit tests: [`tests/test_recorder.py`](../tests/test_recorder.py) (a fake
server, output checked with `aos_demo`).

**Status:** tested against Piqueserver 1.4.2 on Python 3.12, with two bots,
team chat, an admin split and a map change. The script uses only the
standard library, pyspades, piqueserver and twisted, and no syntax newer than
Python 3.7. Piqueserver 1.4.x itself needs Python 3.10–3.12.

## Install

1. Copy `scripts/demo_recorder.py` to `<config_dir>/scripts/` on the server.
2. Add `"demo_recorder"` to `scripts` in `config.toml`.
3. Optionally add a `[demo_recorder]` section. See `config.example.toml`.
   Every option has a default.
4. Restart the server. The log shows
   `demo_recorder: recording <file>.demo (players)` once `min_players`
   connections are present.

Admin command: `/demo status`, `/demo on`, `/demo off`, `/demo split`
(starts a new file now).

## What gets written

In `directory` (default `<config_dir>/demos/`):

| File | Contents |
|---|---|
| `2026-12-10_14-03-22Z_<server>_<map>.demo` | aos_replay v1: header `<BB` (1, 3), then `<fH` time + size + raw server→client packet. Time is seconds since the recording started (server clock). `.demo.gz` with `compress = true`; the name follows `file_name`. |
| `…_<map>.meta.json` | `{"header": {...}, "events": [...], "summary": {...}}` |
| `index.jsonl` | One line per finished demo: the summary plus `file`, `bytes`, `sha256` (of the stored file; `raw_bytes` too when compressed) |

A new file starts on every map change, every `max_length` minutes (default
60), on `/demo split`, and when the server fills again after being empty.
File names use UTC. Files are written as `*.part` and renamed when finished.
On startup, a `.part` left by a crash is renamed, summarised with
`"end_reason": "recovered"` and indexed.

Sidecar events (each has `t`, demo-relative seconds, and `ev`):

| `ev` | Fields |
|---|---|
| `header` | `server`, `map`, `started_utc`, `start_reason`, `viewer_id`, `aos_version`, `network_fps`, `world_updates`, `ups`, `tick` |
| `hit_raw` | Every hit packet whose target exists, **before** server validation: `tick`, `shooter`, `victim`, `kill_type`, `damage`, `weapon`, `grenade`, `shooter_hp`, `victim_hp`, `shooter_pos`, `shooter_ori`, `victim_pos`, `dist` |
| `hit` | Hits that passed validation, same fields plus `accepted` (false when a script cancelled it; `damage` is the final value) |
| `state` | `tick`, `p`: rows `[player, hp, clip, reserve, blocks, grenades]`, written every `state_interval` s for players whose values changed (the first sample has everyone) |
| `hp` | Exact SetHP the server sent: `player`, `hp`, `fall`, `src` (attacker or grenade position; null for no direction) |
| `reload` / `restock` | `player`, plus `clip` and `reserve` for reloads |
| `login` / `leave` | `tick`, `player`, `name` (`ip` only with `sidecar_ips = true`) |
| `end` | `reason`: `map_change`, `max_length`, `empty`, `admin`, `shutdown`, `disk_backlog`, `too_many_errors` |

`tick` counts beats of the recorder's own loop (`ups` per second) since the
server started. A gap in `tick` against `t` means the server itself stalled,
not a player's connection. The summary also counts `server_world_updates`
and `own_world_updates` (see below).

HP, ammo and damage are sent to one player only, so they can't go into the
`.demo`: a viewer would apply every player's HP to its own HUD. They go in
the sidecar instead. `demo2mp4` picks up `<demo>.meta.json` automatically
(or `--meta PATH`; `--no-meta` to skip it) and draws the rendered player's
HP, ammo, blocks, grenades and damage markers. `aos_demo.meta` reads the
sidecar for other tools.

## How it records

- **Broadcasts:** `broadcast_contained` is wrapped. Each packet the server
  broadcasts is serialised once more and appended to a memory buffer.
  Packets sent with a per-player `rule` (markers, per-player fog) are
  skipped and counted in `skipped_rule`: markers.py sends fake blocks to one
  player that way, which would corrupt the recording's map.
- **Positions and aim (WorldUpdate):** vanilla `update_network` broadcasts
  them, but some servers send them to each player directly (aloha.pk's
  customups), so they never pass through a broadcast. With
  `world_updates = "auto"` the recorder uses broadcast WorldUpdates while
  they arrive, and builds its own (the same items `update_network` builds)
  `ups` times a second once none has arrived for a second.
- **Chat:** pyspades sends player chat and server messages to each player
  separately, not as broadcasts, so `on_chat_sent` and `broadcast_chat` are
  wrapped too. A recorder that only wraps `broadcast_contained` records no
  chat. Messages sent to a single player (welcome text, command replies) are
  not recorded.
- **Start of each file:** a new file starts the way a joining client does.
  MapStart comes first. The **live** map follows, through pyspades' own
  `ProgressiveMapGenerator` at `map_chunks_per_second` (the same work as one
  joining player). Then ExistingPlayer for each player and StateData with
  `viewer_id`. State changes broadcast during the transfer (`save=True`)
  are written after it, as the server does for real clients. Positions are
  dropped until then.
- **Own loop:** a `LoopingCall` at `ups` sends map chunks, builds
  WorldUpdates when needed and samples player state. It doesn't hook
  `update_network`, which servers such as aloha replace.
- **Disk writes:** the game thread never touches the disk. Every
  `flush_interval` seconds the buffer goes to one writer thread, so writes
  stay in order. Compression (`compress`) and old-file cleanup
  (`keep_days`) run on that thread too.
- **Safety:** every hook is wrapped, so a recorder error is logged and never
  reaches the game. After 50 errors in one recording, that recording is
  closed.

**Cost:** one extra serialisation per broadcast, which is microseconds. A
few MB of RAM. One map compression per new file, spread over a few
seconds. Own WorldUpdates cost one small packet per beat (32 players: 769
bytes). Disk use is roughly 15–35 MB per hour at 10 updates a second, about
3x that at `ups = 30`, depending on player count. gzip (`compress`) runs on
the writer thread once per finished file.

## The viewer id

Players on vanilla Piqueserver get ids 0–31. The demo's viewer uses an id
outside that range (default 33), so it never collides with a player.

| Client | Max player id | Source |
|---|---|---|
| OpenSpades (and forks such as ZeroSpades) | 127 (128 slots, bounds-checked) | `Sources/Client/World.h`, since at least v0.1.3 |
| BetterSpades | 255 | `src/player.h` `PLAYERS_MAX 256` |
| aos_replay `playback.py` | 127 | packs the id as a signed byte |
| 0.75 Voxlap client | **not verified** | closed source |

`viewer_id` accepts 32–127, except 34 and 35. pyspades sends server chat as
player 35. Before relying on the original 0.75 client or XRSpades, play one
demo back in it.

`viewer_id = "pool"` reserves a real id from the server's pool at startup
instead (the first free id, usually 0), so every client accepts the demo.
It costs one player slot: if `max_players` is above 31, the recorder lowers
it to 31, because the pool would otherwise give the 32nd player id 32.

## Live test

This needs a separate Python 3.10–3.12 environment with Piqueserver. Paths
below are examples; keep everything outside the repository.

```powershell
uv venv -p 3.12 $env:TEMP\pq
uv pip install --python $env:TEMP\pq\Scripts\python.exe piqueserver
& $env:TEMP\pq\Scripts\piqueserver.exe --copy-config -d $env:TEMP\pqcfg
```

In `$env:TEMP\pqcfg\config.toml`:
- Set a free `port`.
- Set `ip_getter = ""`, so the server doesn't look up its public IP.
- Add `"demo_recorder"` to `scripts`.
- Set a local admin password under `[passwords]`.
- Add `[demo_recorder]` with `min_players = 1`.

Then copy `scripts/demo_recorder.py` into `$env:TEMP\pqcfg\scripts\`.

Start the server:

```powershell
& $env:TEMP\pq\Scripts\piqueserver.exe -d $env:TEMP\pqcfg
```

In a second terminal, run the bots. Use the test password you set:

```powershell
& $env:TEMP\pq\Scripts\python.exe -I live_test\bots.py <port> $env:TEMP\pqrun <admin-password>
```

Then compare, using the toolkit's own Python:

```powershell
python live_test\compare.py $env:TEMP\pqcfg\demos $env:TEMP\pqrun\client_BotB.demo
```

`compare.py` checks that each server demo:
- parses with no unknown records and no truncated tail,
- has the viewer id in StateData,
- has a map voxel-identical to one the bot downloaded.

It then prints packet counts and chat side by side. It exits with code 1 if
a check fails.

## Limits

- Messages the server sends to one player only are not recorded.
- `rule=` broadcasts are skipped (see "How it records").
- Own WorldUpdates are the server's view of positions, sampled at `ups`.
  On Windows the timer ticks every ~15.6 ms, so `ups` above ~30 runs
  slower than set (40 gave ~32 in the live test).
- The sidecar has no ping, client version or server cheat flags yet.
- Ammo between samples comes from the server's own estimate
  (`weapon_object.get_ammo()`), sampled every `state_interval` seconds.
- The output holds player names, and IPs if enabled. Keep it on the server.
  `*.demo` and `*.meta.json` are gitignored here; don't commit captures.
