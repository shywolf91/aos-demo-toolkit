# Feature catalogue (v1)

All angles are in degrees and all times in seconds. `o` = unit orientation, `p` = position, both from WorldUpdate. The eye/head offset is a constant you calibrate from pyspades (`player.eye`). Head ≈ position with z reduced (inverted axis), and crouch changes it.

## Per-tick (sequence) features

| name | definition |
|---|---|
| `dt` | t_i − t_{i−1} for this player's slot |
| `omega` | acos(clip(o_i·o_{i−1})) / dt |
| `omega_yaw`, `omega_pitch` | decomposed: yaw = atan2(oy, ox), pitch = asin(−oz) (inverted z) |
| `aim_err_nearest_enemy` | min over alive enemies of angle(o_i, head_e − eye_i) |
| `aim_err_target_occluded` | same, but over enemies whose eye→head ray hits `solid` in the live map |
| `speed_xy`, `speed_z` | ‖Δp_xy‖/dt, Δz/dt (positive = falling) |
| `keys` | InputData bitmask, forward-filled |
| `firing` | WeaponInput primary bit, forward-filled |
| `tool`, `weapon` | from 7 / roster |
| `in_solid` | `solid[floor(p)]` at the feet and eye cells |
| `ground_gap` | first solid z below the feet − feet z |

## Window aggregates (2 s / 0.5 s hop, and ±1 s around kills)

`omega_p50/p95/max`, `snap_count` (omega·dt > 40°), `snap_then_lock` (a snap followed within 2 ticks by `aim_err` < 3° held ≥ 2 ticks), `lock_on_occluded_s` (time with `aim_err_target_occluded` < 5°), `preaim_before_los` (aim error at the moment LOS opens), `speed_over_cap_s`, `airtime_no_jump_s`, `in_solid_ticks`, `kills`, `headshot_ratio`, `kill_dist_mean` (sniper nests), `blocks_destroyed_own_team`, and context: `tick_hz`, `dt_p95`, `n_players`, `has_sidecar`.

## Sidecar-only features (server HitPacket)

`hits_per_s`, `hit_dt_min` vs the weapon cooldown (rifle ≈ 0.5 s, SMG ≈ 0.1 s, shotgun ≈ 1.0 s: confirm against the pyspades weapon tables), `head_hit_ratio_nonlethal`, `hit_while_occluded`, `hit_dist`.

## Movement caps (verify against pyspades `world.pyx` before using as hard thresholds)

The walk speed baseline is multiplied by sprint 1.3, crouch 0.3, sneak 0.5 and water 0.5. Use `cap × 1.25 + network slack` and require ≥ 3 consecutive ticks over the cap.

## Lag tables

`ticks.csv`: t, dt, n_slots, n_records_since_prev, bytes_since_prev
`stalls.csv`: t_start, gap_s, burst_after (count of WU with dt < 2 ms), players_teleported, preceding_ids_histogram
`floods.csv`: second, packet_id, pid (if any), count
