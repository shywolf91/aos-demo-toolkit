# Zhang research: XGuardian-style aim forensics for Ace of Spades

This folder holds `aos_forensics`, our adaptation of the kill-window aim analysis from
**Zhang, Sun & Qian, "XGuardian" (USENIX Security '26)** to Ace of Spades 0.75/0.76 `.demo` files.

> **Read this first.** Everything here *ranks kills for a human to review*. A flag is a lead, never proof.
> Nothing in this folder should be used to ban someone on its own. Watch the clip (see `../demo-to-mp4`) and use judgement.

## 1. The idea we borrowed

XGuardian looks at a player's view angles (pitch and yaw) in a fixed time window around every **elimination**,
instead of around every shot. The reasoning:

- A cheater can spam shots to drown the signal, but can't fake a kill. Kills are reliable anchors.
- Aim-assist leaves a shape in the trajectory: fast acceleration into the target, then an unnaturally
  steady lock. You can describe that shape with angular **velocity**, **acceleration** and **change of direction**.
- The paper (on CS2 at 64 Hz) uses 64 ticks before and 32 after each kill: **1.0 s before, 0.5 s after**. We use the same window in seconds.

## 2. What is different in Ace of Spades

AoS demos are a client-side packet capture (`aos_replay` v1), not a server-side input log, so the method needs changes:

| XGuardian (CS2) | Our AoS version |
|---|---|
| Server ticks at a fixed 64 Hz | WorldUpdate rate varies by server. Our samples run at **30–34 Hz**, and piqueserver's default is 10 Hz. We measure it from each demo. |
| Ticks have exact timestamps | Demo timestamps are **client arrival times**. ENet batching makes sub-millisecond bursts (observer sample p1 Δt = 0.1 ms) that would show up as huge fake angular speeds. |
| Shot timing available | WeaponInput's fire bit can arrive **after** the KillAction (14/44 and 32/359 kills in our samples), so we can't time the shot. We anchor on the KillAction alone. |
| Angles only | We also have the **whole live voxel map**, including every block placed or destroyed. That lets us raycast line of sight, so we add wallhack and pre-aim signals. |

### Reconstructed server clock
`TickClock` treats each WorldUpdate as one server tick. Network delay only ever *postpones* a packet, so a late
arrival is paid back by an early one. Gaps shorter than 2.5× the median tick count as one tick. Longer gaps
are real stalls or dropped ticks and count as `round(gap / tick)` ticks. All derivatives use this clock,
never the raw arrival Δt.

### Line of sight
`target_hidden()` casts rays from the killer's eye to five points on the victim: head centre, head top, chest, and
both sides of the head. The victim counts as **hidden only if all five are blocked**. With a single ray to the head
centre, the result flickered whenever someone peeked over cover. That made ordinary long-range rifle duels
(84–93 m) look like tracking through walls.

## 3. Features

Run `python -m aos_forensics aim <demo>` (or `aos-forensics aim <demo>` after install). It writes three CSVs (schema v1):

**`aim_ticks.csv`** has one row per WorldUpdate inside each kill window:
`yaw, pitch` (unwrapped degrees), `vx, vy` (°/s), `ax, ay` (°/s²), `dir_change`, `omega` (total angular speed),
`step_deg`, `aim_err_victim` (degrees between the view and the victim's head), `victim_occluded`, `victim_dist`,
`victim_bearing_step`, `aim_err_nearest` / `nearest_occluded` (nearest live enemy), `is_fire`, `crouch`,
`t_since_join`, `t_since_map`, `tick_hz`.

**`aim_windows.csv`** has one row per kill, with summary features and these flags:

| Flag | Fires when | Why |
|---|---|---|
| `snap_lock` | A ≥ 30° single-tick view step lands within 3° of the victim's head and stays there until the kill | Classic aimbot snap |
| `occluded_track` | Over ≥ 0.2 s while the victim is fully hidden, the aim stays within 5° of them, **and** the victim's bearing moves ≥ 5° | Following a hidden, *moving* target (ESP/wallhack). Holding an angle on a still, hidden enemy is normal play, so it doesn't count. |
| `preaim` | A victim at least 8 m away was hidden for ≥ 0.2 s and moved ≥ 5° across the view, and the aim was already within 5° when they came into view | Pre-aiming someone who comes round a corner |

The last two ticks before the kill are excluded from the occlusion checks, because pose lag can put the body behind an edge.

Each window also gets `clean = 0/1` and a `reason`: `stall`, `teleport` (a > 5-block jump), `truncated_pre/post`,
`map_change`, `disconnect`. Unclean windows stay in the CSVs, but flags and per-player tables only use clean ones.

**`aim_players.csv`** has per-player aggregates: kills, headshot ratio, median aim error at the kill, median peak angular speed, flag counts and flag rate.

## 4. Results so far (2 local captures, 2026-12-08)

| | Observer sample | Long-session sample |
|---|---|---|
| Length | 272 s, 1 map | 9,916 s (2.75 h), 3 maps |
| Reconstructed tick rate | 30.0 Hz | 34.1 Hz |
| Aim kills (weapon + headshot) | 44 | 363 |
| Clean windows | 38 (dropped: 3 stall, 3 truncated, 1 teleport) | 362 (1 teleport) |
| Flagged clean kills | 0 | 8 (6 `preaim`, 2 `occluded_track`) |

What we learned:

1. **Orientation really does update at the broadcast rate.** About 2/3 of consecutive samples repeat the angle exactly,
   but those are idle stretches. While the view is moving, 82–83 % of changes land on consecutive ticks, so no resampling is needed at ~30 Hz.
2. **Headshot ratio means little on its own** on rifle-heavy servers. Honest players sit at 75–100 %.
3. **Default names (`Deuce`, `Deuce1`, …) pool many different people.** Per-name aggregates for them are meaningless. Group by session (connect → disconnect).
4. The first single-ray line-of-sight version and the "aiming at any hidden enemy" rule produced many false positives.
   The multi-point check and the "hidden target must move" rule removed them. Every remaining flag still needs a human to watch the clip.

Per-player results are **deliberately not published here**, because they contain real player names.

## 5. How to review a flagged kill

1. Run the aim CLI. The terminal lists flagged kills with a timestamp, killer, victim, distance and error.
2. Render the killer's POV around that time, with ESP boxes for context:
   ```powershell
   python demo-to-mp4/demo2mp4.py match.demo "Killer" --start 1234 --duration 8 --esp -o review.mp4
   ```
   Solid boxes are in line of sight; dashed boxes are hidden.
3. Judge it yourself. Look for: tracking a dashed (hidden) box through walls, snapping onto targets
   that weren't visible, and a crosshair that sticks perfectly during fast strafes.

## 6. Open problems and next steps

- **No labels yet.** The thresholds (`SNAP_DEG`, `LOCK_DEG`, …) at the top of `aim.py` are hand-picked. We need confirmed-cheater
  and confirmed-clean demos from aloha.pk staff to tune them and to train a classifier on the tick sequences (the paper's actual approach).
- **Client demos can't see other players' hits.** HitPacket is client→server. Hit-level analysis needs the planned server-side recorder with its `.meta.json` sidecar.
- Point-sampled raycasts (0.25-block steps) can miss a ray that only clips a voxel corner. A DDA traversal would be exact.
- The arrival-time jitter model assumes no packet reordering.
- Planned in the same package: lag/stall/jitter audits, packet-flood detection, speed/fly/noclip checks against InputData, and grief attribution.

## Contributing data

If you have demos of **confirmed** cheaters (or confirmed clean play), please share them privately with the maintainer.
Don't open a public issue or attach them to one: demos contain player names and sometimes IP-derived filenames.
