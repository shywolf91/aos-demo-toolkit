# demo_recorder.py vs demorec.py

`demorec.py` is a separate server-side demo recorder written for aloha.pk's
Piqueserver servers. This page compares it with our `demo_recorder.py`. It
lists what version 0.3.0 adopted from it and why, and what it left out and
why.

Facts about `demorec.py` here come from reading its source. Facts about
aloha's `customups` script come only from `demorec.py`'s own description,
because its source wasn't available. Facts about our recorder were checked
by tests and on a local Piqueserver 1.4.2.

## Summary

The two scripts work the same basic way. Both wrap `broadcast_contained`,
start each file the way a joining spectator starts (MapStart, the map
through `ProgressiveMapGenerator`, ExistingPlayer, StateData), and start a
new file on each map change.

`demorec.py` got one important thing right that ours missed: on aloha's
servers, player positions never pass through a broadcast. Ours had better
coverage (chat, hits, HP/ammo) and was safer for the game server, so 0.3.0
keeps that design and adds what `demorec.py` did better.

## Side by side

| | `demorec.py` | `demo_recorder.py` 0.3.0 |
|---|---|---|
| Positions and aim (WorldUpdate) | Always builds its own, 40/s | The server's broadcasts when there are any, otherwise its own (`world_updates`, `ups`) |
| Viewer id | Real id from the pool; the server holds 31 | 33 by default, no slot used; `"pool"` optional |
| Player chat, server messages | Not recorded | Recorded, both teams |
| `rule=` packets | Recorded | Skipped |
| Hits, HP, ammo, damage | None | Sidecar `.meta.json` |
| Disk writes | On the game thread, every 2 s | Writer thread |
| Compression | gzip level 3, on the game thread | Optional gzip level 6, on the writer thread |
| Timestamps | Can go backwards after a map transfer | Always in order |
| Crash or shutdown | Last ~2 s lost, unreadable gzip ending | `.part` files finished at shutdown and recovered after a crash |
| Integrity | None | `index.jsonl` with SHA-256 per file |
| When it records | Always, even with nobody on | From `min_players` up |
| File splitting | Per map | Per map, `max_length`, `/demo split` |
| Old files | `keep_days` (on the game thread) | `keep_days` (writer thread) |
| File name | `<date>_<time>_<ip_num>_<port>.demo.gz` | `file_name` template; the default adds server and map |
| Admin command | `/demo` (status) | `/demo status/on/off/split` |
| Errors | Printed at most once a minute | Logged; a recording closes after 50 |

## What 0.3.0 adopted, and why

### 1. Building our own position updates (`world_updates`, `ups`)

**Why:** vanilla Piqueserver broadcasts one WorldUpdate per network tick,
and our recorder took positions only from broadcasts. According to
`demorec.py`, aloha's `customups` sends WorldUpdates to each player
directly, at that player's own rate. On aloha, our demos would therefore
have recorded chat, kills and blocks, but **no movement at all**.

**How:** `"auto"` (the default) uses the server's broadcast WorldUpdates
while they arrive. When none has arrived for a second, it builds its own,
`ups` times a second, with the same items as pyspades' `update_network`:
zeroes for empty slots, spectators and hidden players.

- On vanilla, the server's updates are used unchanged, so the demo matches
  what clients got.
- On aloha, the recorder fills the gap.

`"own"` always builds its own (like `demorec.py`), and `"server"` never
does. The default `ups` is 30, not 40, because our client captures from
aloha show a median of about 30 updates per second.

**Related change:** the recorder now runs its own timer for map chunks,
position updates and player-state samples. Before, it ran from
`update_network`, which a script like `customups` may replace, and then the
recorder would never have run.

**Verified:** with a stand-in for `customups` (positions sent with
`send_contained`, none broadcast), every update in the demo came from the
recorder and the maps matched a bot's client demo. On vanilla, the recorder
built none and used the server's.

### 2. A real player id for the viewer (`viewer_id = "pool"`, optional)

**Why:** `demorec.py` reserves an id from the server's pool, so any client
that plays demos accepts the viewer. Our default id 33 is outside the 0–31
range. It works in OpenSpades, BetterSpades and `playback.py`, but nobody
has checked XRSpades or the Voxlap client.

**Why it isn't the default:** it costs a player slot. Our version also
lowers `max_players` to 31 automatically. Without that, the pool hands id
32 to the 32nd player, an id a 0.75 client can't use. `demorec.py` leaves
that to the operator.

### 3. gzip (`compress`)

**Why:** demos are large, and XRSpades' demo list and aloha's older demos
use `.demo.gz`. Measured with gzip level 6, the files were 2.5x smaller on
a 4.5-minute capture and 3.5x on a 2.75-hour one.

**How:** the file is written plain as `.part`, then compressed on the
writer thread when it finishes. `demorec.py` compresses on the game thread.
Writing plain first keeps crash recovery simple, and an interrupted file
can always be read. The index's SHA-256 is of the stored `.gz`. The
toolkit's reader handles `.demo.gz` itself.

### 4. Deleting old files (`keep_days`)

**Why:** without a cleanup job, operators fill the disk. `demorec.py`
deletes old files at every map start.

**How:** the same idea, run on the writer thread after each recording and
at startup. It never deletes `.part` files or `index.jsonl`. The default is
0 (off), so evidence isn't deleted unless the operator chooses a retention
period.

### 5. aloha's old file names (`file_name`)

**Why:** existing tools and habits on aloha expect
`<date>_<time>_<ip as number>_<port>`.

**How:** a template with `{date} {time} {server} {map} {port} {ip}
{ip_num}`; `"{date}_{time}_{ip_num}_{port}"` reproduces that name. The
default still includes the server and map names, which are more useful to
staff. As with `demorec.py`, the IP is 0 until the server knows it.

## What 0.3.0 left out, and why

| `demorec.py` behaviour | Why not |
|---|---|
| Recording `rule=` broadcasts ("admins should see everything") | Scripts use `rule=` for things only one player should see. `markers.py` sends fake blocks to one player that way. In a recording those would become real blocks in the map, so the map would no longer match the game. |
| Compressing and writing on the game thread | A slow or full disk, or gzip itself, would stall the game. Ours never touches the disk from the game loop. |
| Recording with nobody on | Each empty map rotation would cost a map compression and a file with no play in it. |
| Writing packets held during the map transfer after the map chunks, with their original time | That makes time go backwards in the file, and the joining-player snapshot lands after every chunk with time ≈ 0. Ours stamps packets when they are written. |
| Errors printed with `print` | Piqueserver's log is where operators look. Ours logs there and closes a recording that keeps failing. |
| No shutdown handling | A server stop would lose the last ~2 s and leave a gzip file with no ending. Ours finishes the file at shutdown and recovers `.part` files after a crash. |

## What `demorec.py` lacks that ours already had

- **Chat:** pyspades sends player chat and server messages to each player,
  not as broadcasts. A recorder that only wraps `broadcast_contained`, as
  `demorec.py` does, records no chat. Its description lists chat, but only
  chat that a script happens to broadcast would be included.
- **Hits:** hit packets go from the client to the server and are never
  broadcast. `demorec.py`'s description lists hits, but none can appear in
  its files. Ours writes every reported and accepted hit to the sidecar.
- **HP, ammo, damage, reloads:** the server sends these to one player only.
  Ours writes them to the sidecar, and `demo2mp4` draws them on the video.
- **Integrity and recovery:** `index.jsonl` with SHA-256, `.part` files,
  and crash recovery.
- **Admin control:** `/demo on`, `/demo off` and `/demo split`.

## Don't run both

Both scripts register `/demo`, and each would make its own copy of the same
match. Load one.
