"""demo2mp4: render a player's first-person view from an AoS .demo to .mp4.

    python demo2mp4.py match.demo "PlayerName" -o out.mp4
    python demo2mp4.py match.demo 7                 # by player id
    python demo2mp4.py match.demo --list            # show who is in the demo
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _size(s: str) -> tuple[int, int]:
    w, _, h = s.lower().partition("x")
    return int(w), int(h)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="demo2mp4", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("demo", type=Path, help=".demo file (aos_replay v1)")
    ap.add_argument("player", nargs="?", help="player name (exact, case-insensitive, or unique substring) or numeric id")
    ap.add_argument("-o", "--out", type=Path, help="output .mp4 (default: <demo>_<player>.mp4)")
    ap.add_argument("--id", dest="force_id", action="store_true", help="treat PLAYER as an id even if a player has that name")
    ap.add_argument("--name", dest="force_name", action="store_true", help="treat PLAYER as a name even if it is numeric")
    ap.add_argument("--session", type=int, help="which stint to render if the name/id appears more than once (1-based; default: the one connected at --start, else the first)")
    ap.add_argument("--list", action="store_true", help="list player sessions and exit")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--size", type=_size, default=(1280, 720), help="WxH, default 1280x720")
    ap.add_argument("--fov", type=float, default=90.0, help="horizontal field of view in degrees")
    ap.add_argument("--start", type=float, help="start at this demo time (s), clamped to the session")
    ap.add_argument("--end", type=float, help="stop at this demo time (s)")
    ap.add_argument("--duration", type=float, help="render at most this many seconds")
    ap.add_argument("--no-hud", action="store_true", help="no crosshair/text overlay")
    ap.add_argument("--no-debris", action="store_true", help="debug/speed only: skip floating-block removal; the map then diverges from the game, which always drops detached blocks")
    ap.add_argument("--models", help="folder with the Ace of Spades .kv6 models (default: auto-detect, e.g. C:/Ace of Spades/kv6)")
    ap.add_argument("--no-models", action="store_true", help="draw players as simple boxes")
    ap.add_argument("--no-viewmodel", action="store_true", help="hide the player's own weapon")
    ap.add_argument("--reveal", action="store_true", help="review aid: show players through walls as ghosts (red enemy, cyan team)")
    ap.add_argument("--esp", action="store_true", help="review aid: box outline + name on every player in their team colour (solid = in line of sight, dashed = hidden)")
    ap.add_argument("--meta", type=Path, help="server recorder sidecar for the HP/ammo/damage display (default: <demo>.meta.json next to the demo, if present)")
    ap.add_argument("--no-meta", action="store_true", help="ignore the sidecar: no HP/ammo/damage display")
    ap.add_argument("--codec", default="auto", choices=("auto", "x264", "nvenc", "qsv", "amf", "vp9", "av1"),
                    help="video encoder: auto = first working GPU H.264 encoder (NVENC, Quick Sync, AMF), else x264; "
                         "vp9/av1 write .webm by default")
    g = ap.add_argument_group("GPU-free rendering (servers)")
    g.add_argument("--backend", choices=("auto", "gpu", "cpu"), default="auto",
                   help="gpu, cpu (Mesa llvmpipe software OpenGL: no GPU needed, same picture) "
                        "or auto (GPU if available, else CPU). Default auto")
    g.add_argument("--threads", type=int, help="CPU mode: rasterizer threads (encoder gets half). Default: half the cores, max 8")
    g.add_argument("--max-cpu", type=float, metavar="PCT",
                   help="cap this render's average CPU at PCT%% of the whole machine (sleeps between frames)")
    g.add_argument("--low-priority", dest="low_priority", action="store_true", default=None,
                   help="run at idle priority (default in CPU mode)")
    g.add_argument("--normal-priority", dest="low_priority", action="store_false",
                   help="don't lower priority in CPU mode")
    g.add_argument("--mesa", help="Windows CPU mode: path to Mesa's opengl32.dll (or set AOS_MESA_DLL)")
    ap.add_argument("--crf", type=int, default=20, help="quality on the x264 CRF scale (mapped for other codecs)")
    ap.add_argument("--preset", default="veryfast", help="x264 preset (x264 only)")
    a = ap.parse_args(argv)

    from aos_demo.reader import read_demo
    from aos_demo.timeline import find_session, list_sessions

    demo = read_demo(a.demo)
    ver = {3: "0.75", 4: "0.76"}.get(demo.aos_version, f"?{demo.aos_version}")
    print(f"{a.demo.name}: AoS {ver}, {len(demo.records)} records, {demo.duration:.1f}s", file=sys.stderr)

    if a.list or not a.player:
        for s in list_sessions(demo):
            print(s.describe())
        if not a.player and not a.list:
            print("\nGive a player name or id to render.", file=sys.stderr)
            return 2
        return 0

    key: str | int = a.player
    if not a.force_name and a.player.isdigit():
        names = {s.name for s in list_sessions(demo)}
        if a.force_id or a.player not in names:
            key = int(a.player)
    try:
        sess = find_session(demo, key, a.session, at=a.start)
    except LookupError as e:
        print(f"error: {e}", file=sys.stderr)
        print("players in this demo:", file=sys.stderr)
        for s in list_sessions(demo):
            print("  " + s.describe(), file=sys.stderr)
        return 1

    from aos_render.headless.ffmpeg_writer import default_extension
    out = a.out or a.demo.with_name(f"{a.demo.stem}_{_safe(sess.name)}{default_extension(a.codec)}")
    from aos_render.headless.pov import NoPoseError, RenderOptions, print_progress, render_pov

    end = a.end
    if a.duration is not None:
        base = max(a.start or 0.0, sess.first_pose or sess.t_join)
        end = min(end, base + a.duration) if end is not None else base + a.duration
    opts = RenderOptions(fps=a.fps, size=a.size, fov=a.fov, hud=not a.no_hud, crf=a.crf,
                         preset=a.preset, codec=a.codec, start=a.start, end=end, drop_floating=not a.no_debris,
                         models_dir=a.models, use_models=not a.no_models, viewmodel=not a.no_viewmodel, reveal=a.reveal, esp=a.esp,
                         meta=_meta_path(a), backend=a.backend, threads=a.threads, max_cpu=a.max_cpu,
                         low_priority=a.low_priority, mesa_dll=a.mesa)
    if opts.meta:
        print(f"HP/ammo from {opts.meta}", file=sys.stderr)
    print(f"rendering {sess.name!r} (id {sess.pid}) -> {out}", file=sys.stderr)
    try:
        res = render_pov(demo, sess, out, opts, progress=print_progress)
    except NoPoseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        from aos_render.headless.backend import BackendError
        if isinstance(e, BackendError):
            print(f"error: {e}", file=sys.stderr)
            return 1
        raise
    print(f"done: {res.out}  [{res.t_start:.1f}s -> {res.t_end:.1f}s, {res.frames} frames, "
          f"stopped: {res.end_reason}, took {res.seconds:.0f}s, "
          f"{res.frames / max(res.seconds, 1e-9):.1f} fps, avg CPU {res.cpu_seconds / max(res.seconds, 1e-9):.1f} cores "
          f"(renderer, excl. ffmpeg)]", file=sys.stderr)
    return 0


def _meta_path(a) -> str | None:
    if a.no_meta:
        return None
    if a.meta is not None:
        if not a.meta.exists():
            print(f"warning: sidecar {a.meta} not found; no HP/ammo display", file=sys.stderr)
            return None
        return str(a.meta)
    from aos_demo.meta import find_meta
    found = find_meta(a.demo)
    return str(found) if found else None


def _safe(name: str) -> str:
    keep = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
    return keep.strip("_") or "player"


if __name__ == "__main__":
    raise SystemExit(main())
