# Packet layouts — Protocol 0.75 / 0.76 (+ EP extensions)

Sizes include the 1-byte ID. Direction: S→C = server to client (what a `.demo` holds), C→S = client to server.
"Seen" = observed in the local sample demos (see `docs/sample-captures.md`).

| ID | Name | Dir | Size | Layout after ID (`struct` fmt) | Seen sizes |
|---|---|---|---|---|---|
| 0 | PositionData | ↔ | 13 | `<3f` x,y,z | — (C→S only in practice) |
| 1 | OrientationData | ↔ | 13 | `<3f` ox,oy,oz | — |
| 2 | WorldUpdate 0.75 | S→C | 1+24N | N × `<6f` (x,y,z,ox,oy,oz); slot i = player i; zero slot = empty | 313 (N=13), 25–241 |
| 2 | WorldUpdate 0.76 | S→C | 1+25N | N × `<B6f` (pid + 6 floats) | |
| 3 | InputData | ↔ | 3 | `<BB` pid, keys: bit0 up, 1 down, 2 left, 3 right, 4 jump, 5 crouch, 6 sneak, 7 sprint | 3 |
| 4 | WeaponInput | ↔ | 3 | `<BB` pid, bit0 primary, bit1 secondary | 3 |
| 5 | SetHP | S→C | 15 | `<BB3f` hp, type (0 fall, 1 weapon), source xyz | |
| 5 | HitPacket | C→S | 3 | `<BB` victim, hit type (0 torso, 1 head, 2 arms, 3 legs, 4 melee) | **never in client demos** |
| 6 | GrenadePacket | ↔ | 30 | `<Bf3f3f` pid, fuse, pos xyz, vel xyz | 30 |
| 7 | SetTool | ↔ | 3 | `<BB` pid, tool (0 spade, 1 block, 2 gun, 3 grenade) | 3 |
| 8 | SetColour | ↔ | 5 | `<BBBB` pid, B, G, R | 5 |
| 9 | ExistingPlayer | ↔ | 12+name | `<BbBBI3B` pid, team, weapon, held item, kills, B,G,R + CP437 name | 18–28 |
| 10 | ShortPlayerData | ↔ | 4 | `<BbB` pid, team, weapon | |
| 11 | MoveObject | S→C | 15 | `<BB3f` object id, team (2 neutral), xyz (intel/base/territory) | 15 |
| 12 | CreatePlayer | S→C | 16+name | `<BBb3f` pid, weapon, team, xyz + CP437 name | 20–32 |
| 13 | BlockAction | ↔ | 15 | `<BB3i` pid, action (0 build, 1 destroy, 2 spade-3, 3 grenade), x,y,z | 15 |
| 14 | BlockLine | ↔ | 26 | `<B3i3i` pid, start xyz, end xyz | 26 |
| 15 | StateData | S→C | 32 + mode | `<B` own pid, fog BGR, team1 BGR, team2 BGR (9 B), team1 name 10 B, team2 name 10 B, `<B` gamemode (0 CTF, 1 TC) + mode block | 84 (CTF) |
| 16 | KillAction | S→C | 5 | `<BBBB` victim, killer, type, respawn s. Types: 0 weapon, 1 headshot, 2 melee, 3 grenade, 4 fall, 5 team change, 6 class change | 5 |
| 17 | ChatMessage | ↔ | 3+text | `<BB` pid, type (0 all, 1 team, 2 system; ext 193 adds 3 big, 4 info, 5 warning, 6 error) + CP437 text `\0` | 6–79 |
| 18 | MapStart 0.75 | S→C | 5 | `<I` size (**advisory only**) | 5 |
| 18 | MapStart 0.76 | S→C | 9+ | `<II` size, crc32 + CP437 map name | |
| 19 | MapChunk | S→C | var | raw slice of one zlib stream | 8193 |
| 20 | PlayerLeft | S→C | 2 | `<B` pid | 2 |
| 21 | TerritoryCapture | S→C | 5 | `<BBBB` pid, entity, winning, state(team) | |
| 22 | ProgressBar | S→C | 8 | `<BBbf` entity, capturing team, rate (1 = 5%/s, signed), progress [0,1] | |
| 23 | IntelCapture | S→C | 3 | `<BB` pid, winning | 10 calls |
| 24 | IntelPickup | S→C | 2 | `<B` pid | |
| 25 | IntelDrop | S→C | 14 | `<B3f` pid, xyz | |
| 26 | Restock | S→C | 2 | `<B` pid | |
| 27 | FogColour | S→C | 5 | `<BBBB` alpha(unused), B, G, R | |
| 28 | WeaponReload | ↔ | 4 | `<BBB` pid, clip, reserve | 4 |
| 29 | ChangeTeam | C→S | 3 | `<BB` pid, team | |
| 30 | ChangeWeapon | C→S | 3 | `<BB` pid, weapon (0 rifle, 1 SMG, 2 shotgun) | |
| 31 | EP HandshakeInit | S→C | 5 | `<i` challenge | 5 |
| 31 | MapCached (0.76) | C→S | 2 | `<B` cached | |
| 32 | EP HandshakeResponse | C→S | 5 | `<i` challenge echo | |
| 33 | EP VersionGet | S→C | 1 | — | 1–2 |
| 34 | EP VersionResponse | C→S | var | client id char, major, minor, revision, CP437 os info | |
| 60 | ExtInfo | ↔ | 2+2n | `<B` n, n × (`<BB` ext id, version) | `3c 02 e8 01 c0 01` |
| 64–255 | Packetful extension | ↔ | var | `64+ext_id`, sub-id, data | |

## StateData gamemode blocks

**CTF (52 B):** `<BBBB` team1 score, team2 score, cap limit, intel flags (bit0 team1 held, bit1 team2 held); team1 intel (12 B), team2 intel (12 B); team1 base `<3f`; team2 base `<3f`.
For an intel field, if its flag bit is set: byte 0 = holder pid and 11 bytes of padding. Otherwise it is `<3f` xyz on the ground.

**TC:** `<B` territory count (≤16, or the voxlap client crashes), then per territory `<3fB` xyz and team. (The entry layout follows pyspades `TCState`. Verify it against a TC capture before relying on it.)

Sample decode (observer demo, t = 1.385 s):
```
0f 00 | ff e8 80 | 96 00 00 | 00 00 96 | "Blue\0…"(10) | "Red\0…"(10) | 00 (CTF) | 52 B CTF state
```

## Known extension IDs (packetless, v1)

192 Player Limit (256 players) · 193 Message Types · 194 Kick Reason (chat type 2 with pid 255 right before the kick). The sample servers also advertise **0xE8 (232)**, which is undocumented. Pass it through.

## Sources
piqueserver.org/aosprotocol/protocol075.html, …/extensions.html; pyspades `loaders.pyx` / `contained.pyx`; verified by `docs/sample-captures.md`.
