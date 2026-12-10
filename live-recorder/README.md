# aos_liverec: live spectator recorder

A headless Ace of Spades 0.75/0.76 client. It joins a live server, joins the
spectator team, and records everything the server sends as ordinary client
`.demo` files (the `aos_replay` v1 format that `record.py`, OpenSpades demo
players and this toolkit read). It runs unattended: it rejoins after
disconnects, follows map changes, and rotates files.

It uses only the standard library, including a pure-Python ENet client and
range coder, and runs on Python 3.11+. Nothing needs compiling, so it runs on
a plain Linux VM.

```
aos_liverec/
  enet.py        ENet 1.3 client peer (UDP): handshake, acks, ordering, fragments, pings
  rangecoder.py  ENet's range coder (byte-identical to C ENet 1.3.17 compress.c)
  identity.py    random player names, client profiles (what /client shows)
  sink.py        rotating .demo writer, keyframes, .meta.json sidecar, index.jsonl
  client.py      connection lifecycle: handshake replies, spectator join, reconnects
  __main__.py    CLI + TOML config
config.example.toml
deploy/aos-liverec@.service   systemd template unit
```

## Quick start

```powershell
cd live-recorder
python -m aos_liverec aos://16777343:32887 -o demos --label myserver
```

Or with a config file (see [config.example.toml](config.example.toml)):

```powershell
python -m aos_liverec --config myserver.toml
```

Stop it with Ctrl+C or SIGTERM. The open file is finished and the recorder
leaves the server cleanly.

## What it does on a server

1. It connects with a new random name. Names look like ones players pick
   (`SilentFox`, `tiger_92`, `Deuce47`, `Varnikz`, ...). A history file in the
   output folder stops any name from being used twice. You can also give it
   a list of names to use first (`names_file`).
2. It answers the extension handshake (HandShakeInit 31, VersionGet 33,
   ExtInfo 60) exactly as the client it claims to be, so Piqueserver's
   `/client` command shows an ordinary client. Any player can run that
   command. The default is `OpenSpades v0.1.5 on Windows 10`. `voxlap`
   doesn't answer, which shows as `Probably Voxlap v0.75 on Windows`, just
   like the vanilla client. With several profiles listed, one is picked for
   each connection. The ENet CONNECT parameters match that client too
   (OpenSpades: 100000 B/s bandwidth fields).
3. After every StateData (the first map and each map change) it waits a
   random 1.5–4 s, then joins team -1 (spectator). If the server puts it on a
   team, it asks for spectator again, up to 3 times. If that fails, it
   reconnects later.
4. It writes every packet it receives, in order, with its arrival time.
5. It reconnects after any disconnect, with a new name, a new UDP port and
   backoff: 5 s doubling to 120 s, with jitter. After "banned" it waits 30 min.
   After "server full" it waits at least 30 s.

It never moves, shoots or chats. Spectators send nothing after joining, so
the server only sees the handshake, the join and ENet pings.

## Output

```
<directory>/<label>/
  2026-12-10_20-33-27Z_myserver_map-2943c5ef.demo       client demo
  2026-12-10_20-33-27Z_myserver_map-2943c5ef.meta.json  sidecar
  index.jsonl                                           one summary line per file
  names_used.txt                                        names never to reuse
```

- **One file per map.** A MapStart closes the current file and starts a new
  one. The first file of a connection uses t = 0 at the ENet connect, like
  `record.py`. Later files use t = 0 at their MapStart.
- **Time splits** (`max_minutes`, default 30). A file that starts mid-map
  can't begin with the map download, so it begins with a **keyframe**,
  stamped t = 0: the map's original MapStart .. StateData segment as
  received, followed by every state-changing packet since then. That covers
  block edits, joins and leaves, spawns, kills of players still dead, intel,
  territory, fog, tools, colours and weapons. The keyframe is compacted:
  superseded per-player values, kills of players who have respawned, and
  records of players who have left are dropped. Chat and world updates are
  never included. Replaying the keyframe rebuilds the live map and roster
  exactly as a client that joined at map start saw them (tested
  voxel-for-voxel). The sidecar header gives `keyframe_records`. Tools that
  want only live data can skip records at t = 0.
- **Empty server** (`min_players`, default 1 other player). After
  `empty_grace` seconds below that count, writing pauses. When players
  return, a new file starts with a keyframe.
- Files are written as hidden `.….demo.part` and renamed when they close
  (optionally gzipped). A `.part` left behind by a crash is renamed to
  `…_recovered.demo` on the next start.
- **Sidecar** (`.meta.json`, `{"header", "events", "summary"}`, readable with
  `aos_demo.meta.load_meta`):
  - header: server, address, UTC start, recorder name, profile, the
    `/client` string, own player id, start reason, keyframe size.
  - events: `join`, `team`, `rtt` (ms, variance, player count every 10 s),
    `split`, `pause`, `disconnect`.
  - summary: records, duration, SHA-256, end reason.

A demo holds exactly what a spectating player receives: every player's
position and orientation (WorldUpdate), inputs, weapon/tool/colour changes,
block edits, kills, the chat the server sends to spectators, intel and
territory events. That is as much as any client gets.
Server-only data (hits, HP of other players, IPs) is not sent to clients.
For that, use the server-side recorder
([piqueserver_recorder](../piqueserver_recorder/README.md)).

## Linux VM deployment

On the VM (Debian 12 / Ubuntu 22.04+ ship Python ≥ 3.11):

```bash
sudo useradd --system --home /var/lib/aos-liverec --shell /usr/sbin/nologin aosrec
sudo mkdir -p /opt/aos-liverec /etc/aos-liverec /var/lib/aos-liverec/demos
sudo chown aosrec:aosrec /var/lib/aos-liverec /var/lib/aos-liverec/demos
# copy the package (stdlib only: nothing to pip install)
sudo cp -r aos_liverec /opt/aos-liverec/
sudo cp config.example.toml /etc/aos-liverec/myserver.toml   # edit address/label
sudo cp deploy/aos-liverec@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now aos-liverec@myserver
journalctl -u aos-liverec@myserver -f
```

For several servers, add one config each (`/etc/aos-liverec/<name>.toml`)
and enable `aos-liverec@<name>` for each.

CPU: decompressing ENet's range coder in pure Python costs about 7 µs per
byte here (Python 3.14, desktop CPU). A full 32-player 0.75 WorldUpdate is
769 bytes, so 30 updates/s is roughly 15–20 % of one core. The server only
compresses datagrams that shrink, so map chunks (already zlib) cost nothing.

## Detection: what players and admins can see

- Players see a spectator with a normal-looking name that never moves or
  chats. `/client` shows an ordinary client. Nothing in the protocol marks it
  as a recorder.
- Server admins can still see its IP (`/ip`, logs). Every reconnect comes
  from the same IP. Run it from an address that isn't tied to staff if that
  matters.
- On servers that kick idle spectators or forbid spectating, it reconnects
  with backoff. That shows up as a series of short visits.

## Tests

```powershell
python -m pytest -q tests/test_liverec.py
```

- The range coder is checked against a datagram compressed by C ENet
  1.3.17. Decompression matches, and compressing gives byte-identical
  output.
- ENet runs against a fake server on loopback: connect and verify,
  out-of-order reliable delivery, unreliable packets held behind their
  reliable, fragments, compressed datagrams, duplicates, acks, and
  disconnect data.
- The sink tests show that a keyframed split rebuilds the same live map and
  roster, and cover map change, time split, pause/resume and gzip.
- The client logic tests cover handshake replies, the delayed spectator
  join, moving back to spectator, the empty-server pause, rejoining after a
  map change, and the reconnect backoff.

Tested live (2026-12-10) against Piqueserver 1.4.2:
- `/client` shows the claimed client.
- `/advancemap` starts a new file and the recorder rejoins spectator.
- An admin `/kick` is followed by a reconnect under a new name.
- 30-second time splits produced keyframes whose map is voxel-identical to
  the live map.
- Every file parses with `aos_demo` and round-trips byte-for-byte.
