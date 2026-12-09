"""aos-viz: tactical visualisations from an AoS .demo.

    aos-viz stats    match.demo                      maps, players, kills, block activity
    aos-viz minimap  match.demo -o replay.mp4        top-down animated replay (.mp4/.webm/.gif)
    aos-viz heatmap  match.demo --kind kills nests   PNG heatmaps (movement kills nests digging building grief)
    aos-viz timelapse match.demo -o forts.mp4        isometric 3D build/destroy time-lapse
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _progress(label: str):
    def cb(done: int, total: int, secs: float) -> None:
        print(f"\r{label}: {done}/{total} frames  {secs:5.1f}s", end="", file=sys.stderr, flush=True)
    return cb


def _fmt_t(t: float) -> str:
    h, rem = divmod(int(t), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def _region(s: str) -> tuple[int, int, int, int]:
    p = [int(v) for v in s.split(",")]
    if len(p) != 4:
        raise argparse.ArgumentTypeError("expected x0,y0,x1,y1")
    return p[0], p[1], p[2], p[3]


def _load(path: Path):
    from aos_demo.reader import read_demo
    demo = read_demo(path)
    ver = {3: "0.75", 4: "0.76"}.get(demo.aos_version, f"?{demo.aos_version}")
    print(f"{path.name}: AoS {ver}, {len(demo.records)} records, {demo.duration:.1f}s", file=sys.stderr)
    return demo


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("demo", type=Path)
    p.add_argument("--map", dest="map_index", type=int, help="map number (1-based) if the demo has several (default: the longest/busiest)")
    p.add_argument("--start", type=float, help="start demo time (s)")
    p.add_argument("--end", type=float, help="end demo time (s)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aos-viz", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("stats", help="summary of maps, kills and block activity")
    _common(st)

    mm = sub.add_parser("minimap", help="animated top-down replay")
    _common(mm)
    mm.add_argument("-o", "--out", type=Path)
    mm.add_argument("--speed", type=float, default=10.0, help="demo seconds per video second (default 10)")
    mm.add_argument("--fps", type=float, default=20.0)
    mm.add_argument("--size", type=int, default=768, help="pixels of the longest side (default 768)")
    mm.add_argument("--region", type=_region, help="x0,y0,x1,y1 in blocks (default: whole map)")
    mm.add_argument("--trail", type=float, default=20.0, help="trail length in demo seconds")
    mm.add_argument("--no-sightlines", action="store_true")
    mm.add_argument("--heat", action="store_true", help="accumulate a live movement heatmap under the players")
    mm.add_argument("--names", action="store_true", help="label players")

    hm = sub.add_parser("heatmap", help="PNG heatmaps")
    _common(hm)
    hm.add_argument("-o", "--out", type=Path, help="output prefix (default: <demo>_heat)")
    hm.add_argument("--kind", nargs="+", default=["all"],
                    help="movement kills nests digging building grief, or 'all' (default)")
    hm.add_argument("--team", type=int, choices=(0, 1), help="only this team (killer's / builder's team)")
    hm.add_argument("--player", help="only this player (name or id)")
    hm.add_argument("--sigma", type=float, default=3.0, help="blur radius in blocks")
    hm.add_argument("--scale", type=int, default=2, help="pixels per block in the PNG (default 2)")
    hm.add_argument("--nest-dist", type=float, default=50.0, help="min kill distance for a sniper nest (blocks)")
    hm.add_argument("--nest-speed", type=float, default=1.0, help="max shooter speed for a sniper nest (blocks/s)")
    hm.add_argument("--final-map", action="store_true", help="draw over the map's final state instead of its start")

    tl = sub.add_parser("timelapse", help="isometric 3D voxel time-lapse")
    _common(tl)
    tl.add_argument("-o", "--out", type=Path)
    tl.add_argument("--frames", type=int, default=240)
    tl.add_argument("--fps", type=float, default=24.0)
    tl.add_argument("--size", default=None, help="WxH (default 960x720, or 1280x960 with --full-map)")
    tl.add_argument("--region", type=_region, help="x0,y0,x1,y1 in blocks (default: auto around block activity)")
    tl.add_argument("--full-map", action="store_true", help="show the whole 512x512 map (slower; default size becomes 1280x960)")
    tl.add_argument("--no-players", action="store_true", help="terrain only, no player figures")
    tl.add_argument("--yaw", type=float, default=45.0)
    tl.add_argument("--pitch", type=float, default=38.0)
    tl.add_argument("--orbit", type=float, default=0.0, help="extra degrees of camera yaw over the clip")
    tl.add_argument("--no-highlight", action="store_true")

    a = ap.parse_args(argv)
    demo = _load(a.demo)
    try:
        return {"stats": _stats, "minimap": _minimap, "heatmap": _heatmap, "timelapse": _timelapse}[a.cmd](a, demo)
    except (LookupError, ValueError, RuntimeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _stats(a, demo) -> int:
    from collections import Counter

    from .events import collect
    ev = collect(demo, a.start, a.end)
    for e in ev.epochs:
        nb = int(((ev.blocks[:, 1] == e.index) & (ev.blocks[:, 4] == 0)).sum()) if len(ev.blocks) else 0
        nd = int(((ev.blocks[:, 1] == e.index) & (ev.blocks[:, 4] == 1)).sum()) if len(ev.blocks) else 0
        npz = int((ev.poses[:, 6] == e.index).sum()) if len(ev.poses) else 0
        nk = sum(1 for k in ev.kills if k.epoch == e.index)
        print(f"map {e.index}: {_fmt_t(e.t_start)} - {_fmt_t(e.t_end)}  pose samples {npz}  kills {nk}  "
              f"blocks placed {nb}  destroyed {nd}")
    print(f"intel events: {len(ev.intel)} (captures {sum(1 for i in ev.intel if i.kind == 'capture')})")
    top = Counter(k.killer_name for k in ev.kills if k.killer != k.victim).most_common(8)
    print("top killers:", ", ".join(f"{n} {c}" for n, c in top) or "-")
    if len(ev.blocks):
        own = Counter(nm for r, nm in zip(ev.blocks, ev.block_names) if r[4] == 1 and r[5] == 1)
        print("own-team blocks destroyed (grief candidates):", ", ".join(f"{n} {c}" for n, c in own.most_common(8)) or "-")
    return 0


def _minimap(a, demo) -> int:
    from .minimap import MinimapOptions, render_minimap
    opts = MinimapOptions(fps=a.fps, speed=a.speed, size=a.size, map_index=a.map_index, start=a.start,
                          end=a.end, region=a.region, trail_secs=a.trail, sightlines=not a.no_sightlines,
                          names=a.names, heat=a.heat)
    out = a.out or a.demo.with_name(f"{a.demo.stem}_minimap.mp4")
    r = render_minimap(demo, out, opts, _progress("minimap"))
    print(f"\nwrote {r.out}  map {r.map_index}  {_fmt_t(r.t_start)}-{_fmt_t(r.t_end)}  {r.frames} frames  {r.seconds:.0f}s",
          file=sys.stderr)
    return 0


def _heatmap(a, demo) -> int:
    from aos_demo.timeline import find_session

    from .events import collect
    from .heatmap import KINDS, TITLES, Filter, build_grid, render_heatmap, top_players
    kinds = list(KINDS) if "all" in a.kind else a.kind
    for k in kinds:
        if k not in KINDS:
            raise ValueError(f"unknown kind {k!r}; choose from {', '.join(KINDS)}")
    t0, t1, pid = a.start, a.end, None
    if a.player:
        key = int(a.player) if a.player.isdigit() else a.player
        s = find_session(demo, key)
        pid = s.pid
        t0 = max(s.t_join, t0) if t0 is not None else s.t_join
        t1 = min(s.t_left, t1) if (s.t_left is not None and t1 is not None) else (s.t_left if s.t_left is not None else t1)
        print(f"player {s.name!r} (id {pid}), {_fmt_t(t0)} - {_fmt_t(t1) if t1 is not None else 'end'}", file=sys.stderr)
    ev = collect(demo, t0, t1)
    ep = ev.epoch_by_index(a.map_index) if a.map_index else ev.busiest_epoch()
    base = ep.end_img if a.final_map and ep.end_img is not None else ep.start_img
    f = Filter(ep.index, t0 if t0 is not None else float("-inf"), t1 if t1 is not None else float("inf"),
               a.team, pid, a.nest_dist, a.nest_speed)
    prefix = a.out or a.demo.with_name(f"{a.demo.stem}_heat")
    from PIL import Image
    for kind in kinds:
        grid, n = build_grid(ev, kind, f)
        if n == 0:
            print(f"{kind}: no events, skipped", file=sys.stderr)
            continue
        img = render_heatmap(base, grid, a.sigma, TITLES[kind], n, a.scale)
        path = Path(f"{prefix}_{kind}.png")
        Image.fromarray(img).save(path)
        tp = top_players(ev, kind, f, 3)
        extra = "  top: " + ", ".join(f"{nm} {c}" for nm, c in tp) if tp else ""
        print(f"{kind}: n={n} -> {path}{extra}", file=sys.stderr)
    return 0


def _timelapse(a, demo) -> int:
    from .events import collect
    from .timelapse import TimelapseOptions, render_timelapse
    w, _, h = (a.size or ("1280x960" if a.full_map else "960x720")).lower().partition("x")
    opts = TimelapseOptions(fps=a.fps, frames=a.frames, size=(int(w), int(h)), map_index=a.map_index,
                            start=a.start, end=a.end, region=(0, 0, 512, 512) if a.full_map else a.region, yaw=a.yaw, pitch=a.pitch,
                            orbit=a.orbit, highlight=not a.no_highlight, players=not a.no_players)
    ev = None if (a.region or a.full_map) else collect(demo, a.start, a.end, pose_hz=1.0)
    out = a.out or a.demo.with_name(f"{a.demo.stem}_timelapse.mp4")
    r = render_timelapse(demo, out, opts, ev, _progress("timelapse"))
    print(f"\nwrote {r.out}  map {r.map_index}  region {r.region}  {_fmt_t(r.t_start)}-{_fmt_t(r.t_end)}  "
          f"{r.frames} frames  {r.seconds:.0f}s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
