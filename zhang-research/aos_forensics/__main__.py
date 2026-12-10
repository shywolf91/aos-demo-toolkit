"""CLI: ``python -m aos_forensics aim <demo> [--out DIR]``."""
from __future__ import annotations

import argparse
import math
import sys
import time
from pathlib import Path

from aos_demo.reader import read_demo

from . import aim


def _cmd_aim(args: argparse.Namespace) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    t0 = time.perf_counter()
    demo = read_demo(args.demo)
    types = aim.AIM_KILL_TYPES + ((2,) if args.melee else ())
    rep = aim.extract_kill_windows(demo, kill_types=types, occlusion=not args.no_occlusion)
    out = Path(args.out) if args.out else Path("out") / (Path(args.demo).stem + "_aim")
    paths = aim.write_csvs(rep, out)
    clean = rep.clean_windows()
    c = rep.clock
    print(f"{Path(args.demo).name}: {len(rep.windows)} aim kills, {len(clean)} clean, "
          f"{rep.skipped_kills} non-aim kills skipped; tick {c.hz:.1f} Hz, dt_p95 {c.dt_p95 * 1000:.0f} ms "
          f"({time.perf_counter() - t0:.1f} s)")
    reasons: dict[str, int] = {}
    for w in rep.windows:
        for r in filter(None, str(w.summary.get("reason", "")).split(";")):
            reasons[r] = reasons.get(r, 0) + 1
    if reasons:
        print("  not clean: " + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])))
    rows = aim.player_table(rep, by="name" if args.by_name else "session")
    print(f"\n{'player (pid, first-last s)':<34} {'kills':>5} {'hs%':>5} {'err@kill':>8} {'peak_w':>7} "
          f"{'snap':>4} {'occl':>4} {'pre':>4}")
    for r in rows[: args.top]:
        def f(v: object, spec: str) -> str:
            return format(v, spec) if isinstance(v, (int, float)) and not (isinstance(v, float) and math.isnan(v)) else "-"
        label = (r["player"][:14] if args.by_name else
                 f"{r['player'][:14]} (#{r['pid']}, {r['t_first']:.0f}-{r['t_last']:.0f})")
        print(f"{label:<34} {r['kills']:>5} {f(100 * r['headshot_ratio'], '5.0f')} "
              f"{f(r['med_aim_err_kill'], '8.2f')} {f(r['med_peak_omega'], '7.0f')} "
              f"{r['snap_lock']:>4} {r['occluded_track']:>4} {r['preaim']:>4}")
    flagged = sorted((w for w in clean if w.summary.get("flags")),
                     key=lambda w: (-len(str(w.summary["flags"]).split(";")), w.kill.t))
    if flagged:
        print("\nflagged kills (review these first):")
        for w in flagged[: args.top]:
            s = w.summary
            print(f"  t={s['t_kill']:9.2f}  {s['killer'][:16]:<16} -> {s['victim'][:16]:<16} "
                  f"{s['kill_type']:<8} {s['dist_at_kill']:6.1f}m  err {s['aim_err_at_kill']:5.2f}deg  "
                  f"[{s['flags']}]")
    print("\nwrote " + ", ".join(str(p) for p in paths))
    print("Heuristic flags rank kills for review; they are not proof of cheating.")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aos_forensics")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("aim", help="kill-window aim trajectories (XGuardian-style features)")
    a.add_argument("demo")
    a.add_argument("--out", help="output directory (default out/<demo>_aim)")
    a.add_argument("--melee", action="store_true", help="also include spade kills")
    a.add_argument("--no-occlusion", action="store_true", help="skip live-map raycasts")
    a.add_argument("--top", type=int, default=15)
    a.add_argument("--by-name", action="store_true", help="pool the player table by name instead of session")
    a.set_defaults(fn=_cmd_aim)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
