from __future__ import annotations

import math

import numpy as np
import pytest

from aos_demo.reader import Demo
from aos_forensics import aim
from tests.fixtures.synth import (block_action, create_player, flat_vxl, kill_action,
                                  map_records, player_left, state_data, weapon_input, world_update)

HZ = 30
EYE_Z = 57.75
KILLER = (100.5, 100.5, EYE_Z)
VICTIM = (120.5, 100.5, EYE_Z)        # 20 blocks along +x


def _ori(yaw_deg: float, pitch_deg: float = 0.0) -> tuple[float, float, float]:
    y, p = math.radians(yaw_deg), math.radians(pitch_deg)
    return (math.cos(p) * math.cos(y), math.cos(p) * math.sin(y), -math.sin(p))


def _duel(yaws: list[float], kill_k: int, times: list[float] | None = None,
          wall: bool | range = False, ktype: int = 1, extra=None, victim_at=None) -> Demo:
    """Killer (pid 1, team 0) aims with the given yaw per tick; victim (pid 2,
    team 1) stands still at +x. Kill at tick ``kill_k``."""
    d = Demo(1, 3)
    d.records += map_records(0.1, flat_vxl())
    d.records.append(state_data(0.2))
    d.records.append(create_player(0.3, 1, 0, KILLER, "Killer"))
    d.records.append(create_player(0.3, 2, 1, VICTIM, "Victim"))
    if wall:
        ys = wall if isinstance(wall, range) else range(100, 101)
        for y in ys:                    # wall plane at x=110, ground is z=60
            for z in range(50, 60):
                d.records.append(block_action(0.35, 1, 0, 110, y, z))
    times = times or [0.5 + k / HZ for k in range(len(yaws))]
    for k, (t, yaw) in enumerate(zip(times, yaws)):
        slots = {1: (*KILLER, *_ori(yaw))}
        if k <= kill_k:
            slots[2] = (*(victim_at(k) if victim_at else VICTIM), *_ori(180.0))
        d.records.append(world_update(t, slots))
        if k == kill_k - 3:
            d.records.append(weapon_input(t, 1, 1))
        if k == kill_k:
            d.records.append(kill_action(t + 0.001, 2, 1, ktype))
        if extra:
            d.records += extra(k, t)
    return d


def test_snap_then_lock_flagged():
    # slow drift around yaw 90 for 1.2 s, one 88 degree snap onto the victim, hold 4 ticks
    n_pre = 36
    yaws = [90.0 + 0.2 * k for k in range(n_pre)] + [0.0] * 4 + [0.5 * k for k in range(20)]
    kill_k = n_pre + 3
    rep = aim.extract_kill_windows(_duel(yaws, kill_k))
    assert rep.clock.hz == pytest.approx(HZ, rel=1e-3)
    (w,) = rep.windows
    s = w.summary
    assert s["clean"], s["reason"]
    assert s["killer"] == "Killer" and s["victim"] == "Victim" and s["headshot"] == 1
    assert s["aim_err_at_kill"] == pytest.approx(0.0, abs=1e-3)
    assert s["dist_at_kill"] == pytest.approx(20.0, abs=1e-6)
    assert s["lock_ticks"] == 4 and s["snap_then_lock"] == 1
    assert s["max_step_pre"] == pytest.approx(97.0, abs=0.01)    # 90 + 35*0.2 -> 0
    assert s["peak_omega_pre"] == pytest.approx(97.0 * HZ, rel=1e-3)
    assert "snap_lock" in s["flags"]
    T = w.ticks
    assert T["is_kill"].sum() == 1 and T["tick"][T["is_kill"]][0] == 0
    assert T["t_rel"].min() >= -aim.PRE_S - 1e-9 and T["t_rel"].max() <= aim.POST_S + 1e-9
    assert T["is_fire"][T["is_kill"]][0]
    assert not np.isnan(T["vx"]).any()            # lead ticks gave every kept row a derivative
    assert np.nanmax(T["victim_occluded"]) == 0.0


def test_smooth_tracking_not_flagged():
    yaws = [30.0 - k for k in range(31)] + [0.0] * 30   # 1 degree per tick onto target
    rep = aim.extract_kill_windows(_duel(yaws, 35))
    s = rep.windows[0].summary
    assert s["clean"] and s["snap_then_lock"] == 0 and s["flags"] == ""
    assert s["peak_omega_pre"] == pytest.approx(HZ * 1.0, rel=1e-3) or s["peak_omega_pre"] < 31


def _walker(k: int) -> tuple[float, float, float]:
    """Victim walks +y behind the wall at x=120.5: y 92 -> 108 over 60 ticks."""
    return (120.5, 92.0 + 16.0 * k / 59, EYE_Z)


def _tracking_yaws(n: int) -> list[float]:
    return [math.degrees(math.atan2(_walker(k)[1] - KILLER[1], _walker(k)[0] - KILLER[0]))
            for k in range(n)]


def test_tracking_moving_target_through_wall():
    rep = aim.extract_kill_windows(_duel(_tracking_yaws(60), 40, wall=range(80, 121), victim_at=_walker))
    s = rep.windows[0].summary
    T = rep.windows[0].ticks
    assert np.all(T["victim_occluded"][T["t_rel"] <= 0] == 1.0)
    assert s["occluded_lock_s"] >= aim.OCCLUDED_LOCK_MIN_S
    assert s["occluded_track_deg"] >= aim.OCCLUDED_TRACK_MIN_DEG
    assert "occluded_track" in s["flags"]


def test_holding_angle_on_still_hidden_target_not_flagged():
    rep = aim.extract_kill_windows(_duel([0.0] * 60, 40, wall=range(95, 106)))
    s = rep.windows[0].summary
    assert s["occluded_lock_s"] >= aim.OCCLUDED_LOCK_MIN_S      # hidden and aimed at...
    assert s["occluded_track_deg"] == pytest.approx(0.0)        # ...but never moved
    assert s["flags"] == ""


def test_peeking_head_counts_as_visible():
    # one voxel on the eye line hides the head centre but not the chest:
    # a single-ray LOS check would call this target hidden
    solid = np.zeros((512, 512, 64), dtype=bool)
    solid[110, 100, 57] = True
    eye, head = np.array(KILLER), np.array(VICTIM)
    assert aim.los_blocked(solid, eye, head)
    assert not aim.target_hidden(solid, eye, head)


def test_preaim_when_moving_target_rounds_corner():
    # wall ends at y=101: the walker comes out from behind it with the crosshair already on him
    rep = aim.extract_kill_windows(_duel(_tracking_yaws(60), 50, wall=range(80, 102), victim_at=_walker))
    s = rep.windows[0].summary
    T = rep.windows[0].ticks
    assert T["victim_occluded"][0] == 1.0 and T["victim_occluded"][T["is_kill"]][0] == 0.0
    assert s["preaim"] == 1 and s["preaim_err_at_los"] == pytest.approx(0.0, abs=1e-3)
    assert s["preaim_hidden_move_deg"] >= aim.PREAIM_MIN_MOVE_DEG


def test_arrival_bursts_do_not_fake_snaps():
    # steady 3 deg/tick turn, but every other packet arrives 0.1 ms after the previous one
    n = 60
    times, t = [], 0.5
    for k in range(n):
        t += 0.0001 if k % 2 else 2 / HZ - 0.0001
        times.append(t)
    yaws = [90.0 - 3 * k for k in range(n)]
    rep = aim.extract_kill_windows(_duel(yaws, 45, times=times))
    T = rep.windows[0].ticks
    om = T["omega"][np.isfinite(T["omega"])]
    raw = 3.0 / 0.0001
    assert om.max() < raw / 100            # nowhere near the 30,000 deg/s an arrival-dt would give
    assert rep.windows[0].summary["snap_then_lock"] == 0


def test_real_stall_kept_as_gap_and_marked():
    times = [0.5 + k / HZ for k in range(30)] + [0.5 + 30 / HZ + 1.0 + k / HZ for k in range(30)]
    rep = aim.extract_kill_windows(_duel([0.0] * 60, 35, times=times))
    s = rep.windows[0].summary
    assert not s["clean"] and "stall" in s["reason"]
    gap = np.diff(rep.clock.server)
    assert gap.max() == pytest.approx(1.0 + 1 / HZ, abs=1.5 / HZ)


def test_killer_leaving_breaks_window_and_non_aim_kills_skipped():
    def leave(k, t):
        return [player_left(t + 0.002, 1)] if k == 42 else []
    d = _duel([0.0] * 60, 40, extra=leave)
    d.records.append(kill_action(5.0, 2, 2, 4))   # fall death: skipped
    rep = aim.extract_kill_windows(d)
    assert rep.skipped_kills == 1 and len(rep.windows) == 1
    assert "killer_left" in rep.windows[0].summary["reason"]


def test_yaw_unwrap_across_180():
    ori = np.array([_ori(a) for a in (170.0, 179.0, -172.0, -163.0)])
    yaw, pitch = aim.yaw_pitch(ori)
    assert np.allclose(np.diff(yaw), 9.0) and np.allclose(pitch, 0.0)
    _, up = aim.yaw_pitch(np.array([_ori(0, 30.0)]))
    assert up[0] == pytest.approx(30.0)            # looking up is positive (z is inverted)


def test_csv_export(tmp_path):
    yaws = [90.0] * 36 + [0.0] * 24
    rep = aim.extract_kill_windows(_duel(yaws, 39))
    p_ticks, p_win, p_play = aim.write_csvs(rep, tmp_path)
    head = p_ticks.read_text().splitlines()
    assert head[0].split(",") == aim.TICK_COLUMNS and len(head) == 1 + len(rep.windows[0].ticks["t"])
    assert "Killer" in p_play.read_text() and p_win.read_text().count("\n") == 2


@pytest.mark.skipif(not __import__("os").environ.get("AOS_SAMPLES_DIR"), reason="AOS_SAMPLES_DIR not set")
def test_observer_sample_windows():
    import os
    from pathlib import Path
    from aos_demo.reader import read_demo
    p = Path(os.environ["AOS_SAMPLES_DIR"]) / "observer-44b554fe7201e540408ba49ce6d4fd0e.demo"
    if not p.exists():
        pytest.skip("sample missing")
    rep = aim.extract_kill_windows(read_demo(p))
    assert rep.clock.hz == pytest.approx(30.0, abs=1.0)
    assert len(rep.windows) == 44 and len(rep.clean_windows()) >= 35
    for w in rep.clean_windows():
        T = w.ticks
        assert T["is_kill"].sum() == 1
        assert np.isfinite(T["omega"]).all() and np.isfinite(T["aim_err_victim"]).all()
        assert T["omega"].max() < 20000          # no arrival-burst artefacts
        assert w.summary["aim_err_at_kill"] < 15 # aim kills: crosshair is near the victim


def test_sessions_split_a_reused_name_slot():
    """The same pid and name, left and rejoined, is two sessions; by-name pools them."""
    def extra(k: int, t: float):
        if k == 40:
            return [kill_action(t + 0.001, 2, 1, 1)]
        if k == 60:
            return [player_left(t + 0.002, 1), create_player(t + 0.003, 1, 0, KILLER, "Killer")]
        return []

    rep = aim.extract_kill_windows(_duel([0.0] * 130, 100, extra=extra))
    a, b = rep.windows
    assert a.killer_name == b.killer_name == "Killer" and a.session != b.session
    assert a.session >= 0 and b.session >= 0
    assert a.summary["session"] == a.session
    by_sess = aim.player_table(rep, clean_only=False)
    assert len(by_sess) == 2 and {r["session"] for r in by_sess} == {a.session, b.session}
    pooled = aim.player_table(rep, clean_only=False, by="name")
    assert len(pooled) == 1 and pooled[0]["kills"] == 2


def test_duplicate_kill_action_dropped():
    def extra(k: int, t: float):
        return [kill_action(t + 0.05, 2, 1, 0)] if k == 40 else []     # repeat 50 ms later

    rep = aim.extract_kill_windows(_duel([0.0] * 80, 40, extra=extra))
    assert len(rep.windows) == 1 and rep.skipped_kills == 1
