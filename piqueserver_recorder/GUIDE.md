# Server demo recorder: operator and staff guide

This guide covers installing, running and using `demo_recorder.py` on a
Piqueserver server. For file formats and internals, see
[README.md](README.md).

## 1. What it does

The recorder is a Piqueserver script. While people are playing, it records
the match to a `.demo` file, the same replay format a client recording
(aos_replay) uses.

- **What's in the replay:** everything a spectator would see: every player's
  movement and aim, shooting, building and digging, kills, intel, global
  chat, and **both teams'** team chat.
- **Files:** a new file starts on every map change, and every 60 minutes on
  long maps.
- **The `.meta.json` file next to each demo** holds what the server knows and
  no client sees:
  - every hit a player's client reported, including the ones the server
    rejected;
  - every player's HP, ammo, blocks and grenades over time;
  - each time someone took damage, and where it came from;
  - joins and leaves.
- **Cost:** it takes **no player slot** (unless you choose `viewer_id =
  "pool"`, section 6), sends nothing to players, and never writes to disk
  from the game loop. The load is about the same as one extra player
  joining once per map.
- **Servers with custom update scripts:** on vanilla Piqueserver the server
  broadcasts everyone's position. aloha.pk's servers send positions to each
  player separately instead. The recorder notices when no broadcast
  positions arrive and builds them itself, 30 times a second by default
  (`ups`), so movement is recorded either way.

What you can do with a recording:

| Goal | Tool |
|---|---|
| Watch the match in the game client, flying freely or following any player | aos_replay `playback.py` + OpenSpades (section 6) |
| A video from one player's eyes, with their real HP and ammo | `demo2mp4.py` (section 6) |
| Aim analysis, minimap replay, heatmaps | `aos_forensics`, `aos_viz` in this toolkit |
| Check a report of a hit through a wall or from too far away | the hit list in `.meta.json` (section 7) |

## 2. Requirements

- **Server:** Piqueserver 1.x (tested on 1.4.2). Piqueserver 1.4 needs
  Python 3.10–3.12.
- **The script itself:** uses only the standard library and Piqueserver's
  own packages, so there is nothing to `pip install`.
- **Disk:** roughly 15–35 MB per hour of play, more with more players.
  Plan a cleanup (section 5).

## 3. Install

1. **Find the server's config directory.** It's the folder that holds
   `config.toml`, `maps/` and `scripts/`. Piqueserver uses `-d <dir>` when
   started with it, otherwise `~/.config/piqueserver`
   (`C:\Users\<you>\.config\piqueserver` on Windows).
2. **Copy the script** into its `scripts/` folder:

   ```bash
   cp piqueserver_recorder/scripts/demo_recorder.py <config_dir>/scripts/
   ```

3. **Load it.** In `<config_dir>/config.toml`, add `"demo_recorder"` to the
   `scripts` list:

   ```toml
   scripts = [
     "piqueserver.scripts.afk",
     # ... the other scripts ...
     "demo_recorder",
   ]
   ```

4. **Optional: settings.** Add a `[demo_recorder]` section. The defaults are
   sensible, so start with nothing or just this:

   ```toml
   [demo_recorder]
   directory = "demos"   # <config_dir>/demos
   min_players = 2       # don't record an empty or one-player server
   max_length = 60       # minutes per file
   ```

   Every option is listed in [config.example.toml](config.example.toml).
   Useful ones beyond the defaults:

   | Option | Use |
   |---|---|
   | `keep_days = 30` | Delete demos older than 30 days automatically |
   | `compress = true` | Store `.demo.gz`: 2.5x smaller on a 4.5-minute sample, 3.5x on a 2.75-hour one |
   | `file_name = "{date}_{time}_{ip_num}_{port}"` | aloha's old demo naming, for tools that expect it |
   | `viewer_id = "pool"` | Only if a client refuses to play the demos (section 6) |
   | `ups = 40` | More position updates per second, if no server broadcasts them |

   **Don't load another demo recorder** (for example `demorec.py`) at the
   same time: both register `/demo`.

5. **Restart the server.** Piqueserver loads scripts only at startup.

### Check that it's running

The server log shows a line like this as soon as enough players connect:

```
[demo_recorder#info] demo_recorder: recording 2026-12-10_19-04-43Z_MyServer_hallway.demo (players)
```

In game, as an admin, type `/demo status`:

```
Recording 2026-12-10_19-04-43Z_MyServer_hallway.demo: 3.2 min, 5120 packets, 14 hits.
```

If there's no such line and `/demo status` says "Not recording", see
section 8.

## 4. Admin commands

Admin login is required.

| Command | What it does |
|---|---|
| `/demo` or `/demo status` | Shows whether it's recording, the file name, length, packet and hit counts |
| `/demo split` | Closes the current file and starts a new one now. Use it to mark "the incident starts here" |
| `/demo off` | Stops recording until `/demo on` or a server restart |
| `/demo on` | Starts recording again; if a map is loaded, it starts right away |

## 5. Running it day to day

**When files are made:**
- A recording starts when at least `min_players` people are connected.
- It stops when the server is empty.
- A new file starts on every map change, after `max_length` minutes, and on
  `/demo split`.

**File names** use UTC time: `2026-12-10_19-04-43Z_<server>_<map>.demo`
by default (`file_name` changes it; `.demo.gz` with `compress = true`).
Each has a matching `.meta.json`. Every finished file adds a line to
`index.jsonl` with its duration, size, SHA-256 hash, map, hit count and why
it ended. Use the hash to show a file hasn't been changed since it was
recorded.

**Files that are still being written** end in `.part`. Don't move or delete
those. If the server crashes, the next start finishes the `.part` file and
indexes it with `"end_reason": "recovered"`.

**Cleanup:** set `keep_days` and the recorder deletes finished demos and
sidecars older than that (never `.part` files or `index.jsonl`). Or leave it
at 0 and run your own job. On Linux, with cron:

```bash
# delete demos and sidecars older than 14 days (adjust to your evidence policy)
find /path/to/config/demos -name '*.demo' -mtime +14 -delete
find /path/to/config/demos -name '*.meta.json' -mtime +14 -delete
```

Set `compress = true` to store `.demo.gz`: the toolkit (`demo2mp4`,
`aos_viz`, `aos_forensics`) reads those directly; decompress with
`gzip -dk file.demo.gz` before using `playback.py`. Delete finished files only, never the
current `.part` file or the whole folder during a recording; on Linux that
silently loses the file being written. If the folder goes missing, the
recorder recreates it for the next file.

**If the disk is too slow or full:** when unwritten data passes
`max_buffer_mb` (64 MB), the recorder closes the file (`disk_backlog` in
the index) rather than using more memory. It starts a new file once the
disk catches up. The game is never slowed down.

## 6. Watching a recording

Copy the `.demo` and `.meta.json` off the server first. Don't run playback
or rendering on the game server.

### In the game client (OpenSpades)

This uses the playback server from
[piqueserver-extras](https://github.com/piqueserver/piqueserver-extras)
(`scripts/playback.py`, the Python 3 version of aos_replay). It needs
`pip install pyenet`.

```bash
python playback.py 2026-12-10_19-04-43Z_MyServer_hallway.demo 32887
```

(Decompress a `.demo.gz` first: `gzip -dk file.demo.gz`.) Then connect
OpenSpades to `aos://16777343:32887` (that's 127.0.0.1). You
join as a spectator and can fly freely or follow any player in first or
third person. Type these in chat:

| Chat | Effect |
|---|---|
| `pause` / `unpause` | Pause and resume |
| `ff 60` | Skip ahead 60 seconds |
| `time` | Show the current demo time |
| `spawn` | Spawn the viewer if it didn't spawn automatically |

The viewer uses player id 33, which OpenSpades (128 slots) and BetterSpades
(256) accept. Playback of server demos hasn't been tried in OpenSpades yet,
so treat the first one as a test. The original 0.75 Voxlap client and
XRSpades are unverified. If a client crashes on load or shows no viewer,
set `viewer_id = "pool"`: the recorder then reserves a normal player id
(0–31) that every client accepts, and the server holds one player fewer
(`max_players` drops to 31).

### As a video from one player's eyes

With this toolkit:

```bash
python demo-to-mp4/demo2mp4.py match.demo --list           # who is in it
python demo-to-mp4/demo2mp4.py match.demo "PlayerName" -o player.mp4
python demo-to-mp4/demo2mp4.py match.demo "PlayerName" --start 300 --duration 60 --esp
```

When `match.meta.json` sits next to the demo, the video shows that player's
real HP, ammo, blocks and grenades. It also shows a red edge and a direction
marker when they take damage. Useful review options:
- `--esp`: a box and name on every player; a dashed box means hidden behind
  something.
- `--reveal`: shows players through walls.

The renderer uses the game's `.kv6` models. If it can't find an Ace of
Spades install, it says so and draws boxes; pass `--models <AoS install>/kv6`.

## 7. Using the sidecar for reports

Each `.meta.json` has `header`, `events` and `summary`. The event types
staff use most:

| Event | Meaning | What to look for |
|---|---|---|
| `hit_raw` | A hit the player's client reported, **before** the server checked it | Many `hit_raw` without a matching `hit`: hits the server refused. Large `dist`: hits from very far away |
| `hit` | A hit that passed the server's checks (`accepted: false` = a script cancelled it) | Headshot rate (`kill_type` 1), distances, how fast hits come |
| `hp` | Damage a player took, with `src` = where it came from | Whether damage came from a position the attacker couldn't see from |
| `state` | HP, clip, reserve, blocks, grenades over time | Ammo that never drops while firing; blocks that never run out |
| `login` / `leave` | Who joined and left, and when (IP only if `sidecar_ips = true`) | Matching a name to a time window |

Times (`t`) are seconds from the start of the demo, so `t` in the sidecar
and the demo time in the renderer or playback line up. `tick` counts server
updates. If `t` jumps while `tick` doesn't, the server itself stalled, not
the player's connection.

To count one player's reported and accepted hits in Python:

```python
import json
m = json.load(open("match.meta.json"))
mine = [e for e in m["events"] if e.get("shooter") == 7]
raw = [e for e in mine if e["ev"] == "hit_raw"]
ok = [e for e in mine if e["ev"] == "hit" and e["accepted"]]
print(len(raw), "reported,", len(ok), "accepted,",
      "longest reported", max((e.get("dist") or 0 for e in raw), default=0), "blocks")
```

## 8. Troubleshooting

| Symptom | Check |
|---|---|
| No `demo_recorder` lines in the log at all | Is `"demo_recorder"` in `scripts`, with the file in `<config_dir>/scripts/`? Did the server restart? |
| Log shows the script loaded, but "Not recording" | Fewer than `min_players` connected, or someone ran `/demo off`. `/demo on` starts it |
| `demo_recorder viewer_id must be 32-127 ...` at startup | Fix `viewer_id` in `[demo_recorder]` |
| `writer job ... failed` warnings | Disk full, or no write permission on `directory`. The game keeps running; only that recording is affected |
| `closed ... (disk_backlog ...)` | The disk couldn't keep up (full, failing, or busy with other jobs). Use a faster or less busy disk |
| Players don't move in the demo | Check `world_updates` is `"auto"` (the default). `"server"` records only broadcast positions, which some servers never send |
| `{ip_num}` is 0 in file names | The server doesn't know its public IP yet (`ip_getter`). Put the IP or a server tag in `file_name` as literal text |
| `closed ... (too_many_errors ...)` | A script conflict in some hook. Send the log lines to a developer |
| A `.part` file that never finishes | The server is still recording, or it crashed and hasn't been restarted yet |
| The video has no HP or ammo | The `.meta.json` must sit next to the demo with the same name, or pass `--meta FILE` |

## 9. Privacy

Demos and sidecars contain player names. Sidecars also contain IPs if you
turn `sidecar_ips` on. Keep them on the server or in staff storage. Don't
post raw files publicly or commit them to a repository. To share a clip,
render it to video. Trimming and anonymizing tools for demos are planned in
this toolkit (`aos_trim`) but don't exist yet.
