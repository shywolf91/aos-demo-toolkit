---
name: aos-protocol
description: Ace of Spades 0.75/0.76 network protocol and VXL map format. Use when parsing or writing AoS packets (WorldUpdate, BlockAction, StateData, ExistingPlayer, KillAction, SetHP/HitPacket ID 5, MapStart/MapChunk, extension packets 31-34/60), decoding or encoding VXL span columns, applying BlockAction/BlockLine voxel mutations, or handling ENet/CP437/endianness details.
---

# Ace of Spades protocol and VXL

Ground truth for every byte-level decision. Full tables are in:
- [reference/packets.md](reference/packets.md): every packet layout, verified against piqueserver.org and the local sample demos
- [reference/vxl.md](reference/vxl.md): VXL span math, a decoder/encoder sketch, and mutation rules

## Transport

- ENet with the range-coder compressor (`host.compress_with_range_coder()`), channel 0, reliable flags.
- The handshake `connect(..., data=version)` uses `3` = 0.75 and `4` = 0.76. A server rejects the wrong version with disconnect code 3.
- Disconnect codes: 1 Banned, 2 IP connection limit, 3 Wrong protocol version, 4 Server full, 10 Kicked. (aos_replay's `record.py` indexes a list here and misnames them, so don't copy it.)
- The first C→S packet must be ExistingPlayer (9). Anything else gets the client kicked and temp-banned.

## Encoding rules

- Byte 0 of every packet is a UByte packet ID.
- All multi-byte fields are little-endian: `<f` float32, `<i` int32 (block coords are **signed**), `<I` uint32 (kills, map size).
- Strings are CP437. They are either fixed-width null-padded (team names, 10 B) or run to the end of the packet with an optional trailing `\x00` (names, chat). Decode with `aos_demo.text.decode`: the game's CP-437 variant draws glyphs (☺☻♥…▼, ⌂) for 0x01–0x1F/0x7F, which Python's `cp437` codec maps to control characters instead; a string starting with `\xff` whose rest is valid UTF-8 is UTF-8 (0x01–0x08 are then colour codes). Encode with `aos_demo.text.encode` (CP-437, else `\xff` + UTF-8). Source: the 0.75.015 client doc, "Character sets".
- Colours are **B, G, R** byte order everywhere (SetColour, StateData, ExistingPlayer, VXL).
- Team IDs: 0 Blue, 1 Green, 255 (or -1 as a signed byte) Spectator.
- Orientation is a **unit forward vector** (x, y, z), not Euler angles. Its norm ≈ 1 is the best alignment checksum for a parser.
- Player IDs 0–31 (ext 192 raises the limit to 256; VierEck's recorder takes ID 33 when the server is full).

## Coordinates (inverted Z)

`x, y ∈ [0, 511]`, `z ∈ [0, 63]`, and **z grows downward**: `z = 0` is the sky ceiling, `z = 62` is the lowest destructible/ground layer, `z = 63` is water (indestructible). Player positions are float eye/feet positions in the same frame. "Height above ground" means `ground_z - z`. Pitch "up" means `oz < 0`.

## The traps

1. **ID 5 means two different packets.** The direction decides it: S→C SetHP (15 B: hp, type 0 fall / 1 weapon, source xyz). C→S HitPacket (3 B: victim, hit type 0 torso / 1 head / 2 arms / 3 legs / 4 melee). A client `.demo` only holds SetHPs addressed to the recorder.
2. **WorldUpdate 0.75** = `1 + 24*N` with N variable (the server trims to the highest occupied slot). A slot that is all zeros means empty. Never assume N = 32. **0.76** = `1 + 25*N` entries with an explicit player ID.
3. **IDs 31–34 collide**: EP Version Handshake (31 init / 32 response / 33 version get / 34 version response), 0.76 MapCached (31, C→S), and Powerthirst scripting. In a 0.75 S→C demo, 31 (5 B) and 33 (1 B) are the EP handshake. Treat them as opaque and pass them through.
4. **ID 60 = ExtInfo**: `count, (ext_id, version) * count`. Packetful extensions use packet IDs 64–255 as `64 + ext_id`, followed by a sub-ID.
5. **MapStart size is advisory**. Inflate MapChunks until zlib reports `eof`.
6. ChangeTeam (29) and ChangeWeapon (30) are C→S requests. The server answers with KillAction (type 5/6) plus CreatePlayer. Server-echoed 30s should be ignored for state.

## BlockAction / BlockLine mutation rules

Apply these to the live `VXLMap` in record order:

| Action | Effect |
|---|---|
| 0 Build | set `(x,y,z)` solid with the player's current colour (last SetColour 8 for that player; the default is the team colour) |
| 1 Bullet / spade left | clear `(x,y,z)` |
| 2 Spade right | clear `(x,y,z-1)`, `(x,y,z)`, `(x,y,z+1)` (vertical column of 3) |
| 3 Grenade | clear the 3×3×3 cube centred on `(x,y,z)` |
| BlockLine 14 | build every cell `aos_demo.vxl.cube_line` returns: an exact port of pyspades `cube_line` (ties step z then y over x, capped at 64 cells so a longer line drops its endpoint, stops at the map edge) |

Never clear `z >= 62`. Clip to map bounds. Afterwards, floating blocks are removed server-side by connectivity checks. The server **does not** send extra packets for those, so a faithful replay has to run the same "detached chunk falls" flood-fill (pyspades `check_node`) after each destructive action. Without it, floating debris remains in reconstructed maps. Flag this approximation in any output that depends on it.

## Gotchas checklist for new parser code

- [ ] Unknown IDs are kept raw, never raised
- [ ] The WorldUpdate slot count is derived from `len(payload)`
- [ ] Colours stay BGR end-to-end until render time
- [ ] Block coords are unpacked as signed `<3i`
- [ ] Map state resets on every MapStart (map rotations: one sample has 3)
- [ ] The recorder ID comes from StateData byte 1
