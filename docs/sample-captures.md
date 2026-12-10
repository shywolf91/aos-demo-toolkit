# Empirical findings from local sample demos (2026-12-08)

Scanned with a throwaway script (header + `<fH` framing loop + zlib inflate + VXL column walk). All files parsed to EOF with **0 trailing bytes**.

| | observer-44b5….demo | long-session.demo |
|---|---|---|
| Size | 3,133,875 B | 41,010,514 B |
| Header | `01 03` (v1, 0.75) | `01 03` |
| Duration | 272.1 s | 9,916.2 s (2.75 h) |
| MapStarts | 1 | **3** (map rotation inside one file) |
| First records | MapStart (5 B) @0.227 s, then MapChunks of 8193 B | MapStart @0.610 s |
| WorldUpdate sizes | always 313 B (N = 13) | 25…241 B (N = 1…10), varies |
| WU Δt median / p1 / p99 / max | 33.3 / 0.1 / 67.7 / 2168 ms | 29.1 / 25.4 / 41.5 / 5071 ms |
| Stalls > 250 ms | 3 | 3 |
| StateData | 84 B (32 + 52 CTF) | 84 B ×3 |

Packet ID histogram (observer): `2:7973 3:4109 4:801 6:6 7:86 8:82 9:9 12:49 13:170 14:13 15:1 16:48 17:54 18:1 19:66 20:2 28:38 31:1 33:2 60:1`
Packet ID histogram (long-session): `2:296617 3:43286 4:10505 6:111 7:857 8:29240 11:88 12:454 13:31352 14:1093 15:3 16:422 17:804 18:3 19:196 20:27 23:10 24:15 25:4 27:75 28:728 31:1 33:4 60:4`

## Map stream (observer)
- MapStart declares **1,572,864**. The real compressed size is 534,783 (66 chunks), and the inflated size is **2,499,316**. The declared value matches neither, so don't trust it.
- zlib header `78 5e`. The inflated VXL walks to exactly 262,144 columns and consumes every byte.

## Opening sequence (observer)
`18 MapStart → 19×66 → 9 ExistingPlayer @1.384 → 15 StateData @1.385 → 31 EP HandshakeInit (5 B) / 60 ExtInfo [ext 0xE8 v1, ext 192 v1] / 33 VersionGet @2.305 → 17 system chat (welcome/MOTD) …`

StateData decode: own pid 0, fog BGR `ff e8 80`, team1 BGR `96 00 00`, team2 BGR `00 00 96`, names "Blue"/"Red", gamemode 0 (CTF).

## Implications
- Never assume a 32-slot WorldUpdate. The legacy `Downloads\demo.py` would see 0 poses in both files.
- These servers broadcast at about **30 Hz**, not 10 Hz.
- Sub-ms Δt clusters (observer p1 = 0.1 ms) mean ENet batching at the recorder, so client arrival time is not server tick time.
- float32 `t` at 9,916 s has about 1 ms resolution.
- The long-session sample was received twice; both copies are byte-identical.

The PDF's capture (`2026-11-02_10-09-29_2172410698_32000.demo`, about 16 Hz, 8→7 slot WorldUpdates) isn't in the local folder. Its filename pattern matches OpenSpades/ZeroSpades client auto-recording (`<date>_<time>_<ip-as-int>_<port>.demo`; `2172410698` = an IPv4 address in AoS integer form).

## Aim / kill-window findings (`python -m aos_forensics aim`, 2026-12-08)
- **Orientation really updates at the broadcast rate.** About 2/3 of consecutive WorldUpdate samples repeat a player's orientation exactly, but those are idle stretches: while the view is moving, 83% (observer) / 82.5% (long-session) of changes land on consecutive ticks. No resampling is needed at ~30 Hz.
- **WeaponInput fire can arrive after the KillAction.** 14/44 (observer) and 32/359 (long-session) aim kills show the primary-fire bit only *after* the kill packet, so `is_fire` can't time the shot. Use KillAction as the anchor (as XGuardian does).
- **Kill types:** observer `{headshot 43, weapon 1, melee 2, grenade 1, fall 1}`; long-session `{headshot 291, weapon 79, grenade 16, fall 16, melee 9, class change 6, team change 5}`. Rifle-heavy servers make headshot ratio a weak discriminator on its own.
- **Single-ray LOS is too strict.** A ray to the head centre flickers while someone peeks over cover, which made long-range (84–93 m) rifle duels look like wall tracking. Count a target as hidden only if the head centre, head top, head sides and chest are all blocked.
- **Holding an angle ≠ wallhack.** Aiming at a hidden *stationary* enemy is normal. Flag only when the hidden target's bearing moves (≥ 5°) while the aim follows it.
- The player table groups by **session** (one stay in one slot: new on a new name or after PlayerLeft; map rotations keep it), not by name. In the ToB and long-session captures the big `Deuce` row is a single session in **pid 0, the recorder's own slot** (StateData byte 1 = 0, no PlayerLeft for pid 0): it is the person who recorded the demo, not a pool of strangers. Rejoins show up as separate rows (in long-session, one player has three sessions, in pids 9, 9 and 3). Use `--by-name` for the old pooled view.
- ToB capture (`2026-11-25 aloha_pk tower_of_babel-citadelmirror-ctf.dem`): 0.75, 4,004 s, 288,222 records, 30.0 Hz, 628 aim kills (605 clean), 8 flagged.
- Long-session reconstructs at 34.1 Hz (median Δt) vs observer 30.0 Hz.
- **Aim update rate differs per client.** In the ToB capture a player's aim angle changes on anywhere from 9% to 83% of server ticks; low-rate clients (about every 3rd tick, ~10 Hz) make per-tick angular speed overstate real speed ~3x. Compare against clients with a similar rate before reading `peak_omega` or step sizes.
- **Duplicate KillActions exist.** The same victim can get a second KillAction within ~0.15 s, sometimes credited to a different player (ToB t=3999.16: grenade kill, then two "kills" by another player). `aim.py` drops repeat kills of one victim within `DUP_KILL_S` = 1 s.
