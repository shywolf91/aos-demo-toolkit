---
name: piqueserver-checkbot
description: Server-side Ace of Spades recording and Discord Checkbot integration. Use when writing the Piqueserver demo_recorder script (apply_script, on_map_change, broadcast_contained, update_network, on_hit, map-transfer capture), non-blocking buffered disk I/O on the game server, the .meta.json HitPacket sidecar, or adding !demos / !audit / !clip commands to Checkbot (cb3) via its script/command system, IRC bridge, webhooks or shared directories.
---

# Server recorder and Checkbot (`piqueserver_recorder`, `checkbot_integration`)

Checkbot internals (verified from `cb3.7z`) are in [reference/checkbot.md](reference/checkbot.md). The recorder hook details are in [reference/recorder.md](reference/recorder.md).

## Target server: Piqueserver (decided 2026-12-08)

The user chose **Piqueserver** (Python 3; 1.x runs Twisted on the asyncio reactor). Don't write PySnip / Python 2 compatibility code.
- Checkbot's `sh/aos_management.sh` still points at `/home/aloha/PySnip/base/<server>/`. Treat that path as legacy: the install docs must say where the Piqueserver config and `scripts/` folder actually live, and ask the user for the real path rather than guessing.
- The script must run on the **server's** Python 3 interpreter, which may be older than 3.11. Avoid 3.10+/3.11+ syntax (`match`, `X | Y` annotations at runtime, `except*`) unless the user confirms the version. Stdlib + `pyspades`/`piqueserver` imports only.
- Thread work: `reactor.callInThread` / `twisted.internet.threads.deferToThread`, or `asyncio.get_event_loop().run_in_executor`. Periodic flushes: `twisted.internet.task.LoopingCall`.

## Prior art (read before writing)

- **VierEck/aos-stuff `pique/StaffTools/replay.py`** (based on BR's aos_replay): overrides `broadcast_contained`, `update_network`, `on_map_leave` on the protocol, and `on_disconnect` and `_connection_ack` on the connection. It captures the initial map transfer with a temporary ack catcher, and moves the recorder to pid 33 when > 31 players. Config `[replay]`: `directory`, `parallel_ups`, `min_players` (2), `max_length` (60 min). Files are named `{time}_{server}_{map}.demo`. It stops on `/replay off`, below `min_players`, on map leave, or at the max-length timer.
- **piqueserver-extras `scripts/record.py` / `scripts/playback.py`** exist and are unread. Review them before choosing a base.
- **Loopback recorder:** run `aos_replay/record.py 127.0.0.1 <port>` on the same host. It touches nothing in the server, but it takes a player slot and still can't see HitPackets.

## Recorder design (target)

1. **Lifecycle:** `apply_script(protocol, connection, config)` returns subclassed `(Protocol, Connection)`.
   - `on_map_change(map)`: close the previous file (async), open a new buffer, and write the header `pack('<BB', 1, version)`. Then write a **synthetic keyframe**: MapStart + MapChunks from the server's own map generator (the same bytes a joining client receives), StateData for a virtual spectator pid, and ExistingPlayer for each connected player.
   - `on_map_leave()`: finalize the file and the sidecar, then enqueue a "demo ready" notification.
2. **Capture outbound:** override `broadcast_contained(contained, unsequenced=False, sender=None, team=None, save=False, rule=None)`. Serialize the packet once (pyspades `ByteWriter`, `contained.write(writer)`), and record it **if a spectator would receive it**: drop team-only packets for one team, since the spectator view is the goal. Call `super()` unchanged.
   - WorldUpdate is built in `update_network()`. Override it (as VierEck does) so the recorder logs exactly one WorldUpdate per tick, built from the same data.
   - Per-connection sends that never go through broadcast (map transfer, StateData to the joiner, SetHP to the victim) aren't spectator traffic. Skip them, except the keyframe you synthesize yourself.
3. **Capture inbound hits (sidecar):** override `on_hit(self, hit_amount, hit_player, kill_type, grenade)` (the user-level hook). Also wrap the raw handler (`on_hit_recieved`, *sic*, in pyspades) to log **every** HitPacket, including ones the server rejects. Each event is written as a JSONL row into the sidecar buffer: server monotonic time, demo-relative `t`, shooter pid, victim pid, hit type, server-side distance, weapon, shooter/victim positions, `accepted` bool, and HP before/after.
4. **Non-blocking I/O:** the packet hooks only append `bytes` to an in-memory `bytearray` (a `pack('<fH')` header plus the payload). A periodic task (every 1–2 s, or at 1 MiB) swaps the buffer and writes it **in a worker thread**. Never call `open()`, `write()`, `flush()` or `fsync()` on the reactor/event-loop thread. Finalization (gzip/zstd, sha256, index append, webhook POST) also runs off-loop. Cap the buffer (for example 64 MiB): if the disk stalls, drop the recording and log it, rather than letting the game lag.
5. **Timing:** use `time.monotonic()` minus the recording start for `t`. Record a server tick counter in the sidecar so lag forensics can separate a server stall from a client link problem.
6. **Outputs** (shared directory, which suits Checkbot on the same host):
   ```
   <demo_root>/<server>/<YYYY-mm-dd_HH-MM-SS>_<server>_<map>.demo[.zst]
   <demo_root>/<server>/<same>.meta.json      # header + JSONL hits, or JSON with "hits": [...]
   <demo_root>/index.jsonl                     # one line per finished demo (append-only)
   ```

## Checkbot wiring (summary: see reference)

- Commands are **sync functions** in a Checkbot `scripts/*.py` module with signature `(nick, chan, message, is_query, is_master, to_discord)`, configured by docstring tags (`:discord: True`, `:access:`, `:usage:`, `:alias:`, `:channels:`). They're registered in `on_import()` with `CheckBot.commands.add(fn)`.
- Prefix `!`. Discord commands are accepted only in `#warnings`, `#bot-testing` and `#mw` (hard-coded in `scripts/discord_interface.py`).
- Commands run on **one shared command-queue thread**. `!audit` and `!clip` must start a subprocess or a background thread and return immediately, then reply later via `CheckBot.msg(chan, text, discord=True)` or `CheckBot.discord_embed(chan, embed)`.
- Checkbot has **no file-upload helper**. `!clip` needs one: `asyncio.run_coroutine_threadsafe(channel.send(file=discord.File(path)), DiscordInterface.discord_client.loop)`. Respect Discord's upload size limit: transcode to a lower CRF or link to the file instead.
- The command set to add (names verified free in cb3): `!demos [server] [n]`, `!audit <demo_id> [pid|name]`, `!clip <demo_id> <player> <start> <end>`.

## Safety

- Never read, copy or print values from Checkbot `data/*.json`, `*.dat`, `*.db` or the token/channel config. They hold live tokens, ban DBs and staff data.
- Webhook URLs and tokens come from environment variables only.
- Demos and sidecars contain player names and (in server logs) IPs. Keep them in the server's demo root. Only anonymized clips leave it (see `aos-demo-tooling`).
