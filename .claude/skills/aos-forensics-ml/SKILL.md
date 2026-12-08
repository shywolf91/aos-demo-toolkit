---
name: aos-forensics-ml
description: Anti-cheat forensics, lag/crash diagnostics and ML dataset building from Ace of Spades .demo files. Use when measuring WorldUpdate Δt stalls or jitter, packet floods, aimbot angular snaps and head-lock error, wallhack/ESP occlusion via live-VXL raycasts, speed/fly/noclip checks against InputData, grief attribution, or exporting CSV/Parquet feature tables for cheat classifiers.
---

# Forensics and ML (`aos_forensics`)

Feature definitions and thresholds are in [reference/features.md](reference/features.md).

## What a client demo can and cannot tell you

| Visible | Not visible |
|---|---|
| Every player's pose at the server broadcast rate (WorldUpdate) | Poses between ticks; local recoil, ADS, mouse micro-motion |
| Input keys (3), fire buttons (4), tools, reloads, grenades | **Other players' HitPackets (C→S 5)**, so non-lethal hits and multi-bullet are invisible |
| Every block edit with its author (13/14) | Server CPU, memory, exceptions, host network |
| Kills with killer, victim and headshot type (16) | Damage dealt by others (SetHP only reaches the recorder) |
| Arrival timing at the recorder (Δt) | The server's actual send time |

Every report must say which side of this table its conclusion relies on. Hit-level claims (rapid fire, no-spread, damage) require the **server sidecar** (`*.meta.json` written by `piqueserver_recorder`).

## Network and lag diagnostics

1. **Tick cadence:** take Δt between consecutive WorldUpdates. Estimate the nominal period as the median, and **measure it per file** (samples run at about 30 Hz; Piqueserver's default is 10 Hz; the PDF capture was about 16 Hz).
2. **Stall:** Δt > max(3 × nominal, 200 ms). The local samples have 3 stalls each (max 2.17 s and 5.07 s).
3. **Jitter pair vs real stall:** an early arrival (Δt < 0.5 × nominal) next to a late one, with a sum ≈ 2 × nominal, is jitter or ENet batching. A long gap followed by **no** compensating burst is a stall. A gap followed by a burst of many WorldUpdates at sub-ms Δt means the recorder's link buffered: the server kept ticking and **the recorder's own network** was the problem.
4. **Server freeze vs client link:** during a true server stall, every player's position jumps at resumption *and* there's no burst of queued packets. To be certain, compare two recordings (two clients, or the client vs the server recorder).
5. **Flood analysis:** per-second counts per packet ID. Flag chat (17) > 10/s, BlockAction (13) > 30/s from one pid, Grenade (6) bursts, SetColour (8) storms (the long-session sample has 29k SetColours, so check per-pid rates before calling it abuse). A chat flood right before EOF points to an **OpenSpades client crash**, not a server outage.
6. **Map-transfer timeouts:** a MapStart followed by a slow MapChunk cadence (> 5 s total) or EOF before the zlib eof is the slow-map-load disconnect pattern.
7. Host faults (exceptions, OOM, DHCP lease drops) emit no packets. Correlate with Piqueserver logs and the sidecar's server-side tick timestamps.

## Anti-cheat signals (summary)

- **Aimbot / soft aim:** angular velocity `ω_t = acos(o_t·o_{t-1}) / Δt` per player. Flag snap-then-lock: a large `ω` followed by a near-zero aim error to an enemy **head** (position minus a head offset in z, remember z is inverted) that holds for ≥ 2 ticks before WeaponInput primary or a KillAction headshot. Aggregate across engagements: one flick at 10–30 Hz proves nothing.
- **Wallhack / ESP:** fraction of time the crosshair tracks an enemy that is **occluded** in the live VXL (DDA ray from eye to target through `solid`). Pre-aim at corners right before line of sight opens. Use the live map at that tick, including block edits.
- **Speed / fly / noclip:** horizontal speed vs the InputData-allowed maximum (sprint/crouch/sneak multipliers), sustained z hold with no ground below, and positions inside solid voxels (allow 1-tick tolerance for interpolation and block-placement races).
- **Grief:** destroyed blocks per pid on **own-team** structures (blocks originally built by teammates, or within own base radius), BlockLine tunnels under own base, team-colour attribution.
- **Rapid fire:** needs the sidecar (HitPacket cadence vs weapon cooldown). From a client demo you only get WeaponInput toggles and kill spacing, so present those as weak evidence.

## ML dataset rules

- One row = (match, pid, window). Use a 2 s window and 0.5 s hop by default, plus event-centred rows (±1 s around each kill).
- Always include `tick_hz`, `dt_median`, `dt_p95` and `has_sidecar`, so the model can condition on sampling quality. Resample to a canonical rate **only** for sequence models, and keep the raw tick features too.
- Split by **player and match**, never by row. Stratify by server.
- Labels come from the evidence repo (`aos-demo-tooling` → `labels.json`). Without negatives from the same servers, a model learns "server X" instead of "cheater".
- Export Parquet (pyarrow) with a schema version column, plus a CSV mirror for small sets.
- Report precision at fixed low FPR. These outputs support staff review; they never trigger automatic bans. Piqueserver's own docs warn the same about `badmin`.

## Existing server-side tools to align with

Piqueserver `aimbot2` (`/hackinfo`, `collect_data` CSV), `analyze` (`/an`: per-hit dT, distance, body part), `blockinfo` (`/griefcheck`), `badmin`, `ratio`, `memcheck`. Mirror their definitions where they overlap, so staff see consistent numbers.

## Reuse note

`C:\Users\shywolf91\Downloads\demo.py` is a prior snap/aim-error prototype. Its logic (`ang_between`, snap > 40° within 0.6 s pre-kill, aim error at kill) is a useful baseline, but it **only accepts 32-slot WorldUpdates**, so it sees zero poses in both sample files. Port the ideas, not the parsing.
