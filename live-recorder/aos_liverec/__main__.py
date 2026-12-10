"""CLI: ``python -m aos_liverec [address] [--config file.toml] [options]``.

Command-line options override the config file; the config file overrides
the defaults. See ``live-recorder/config.example.toml``.
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import tomllib
from pathlib import Path

from . import __version__
from .client import Recorder, Settings, parse_address
from .identity import PROFILES


def _settings(args: argparse.Namespace) -> Settings:
    cfg: dict = {}
    base = Path.cwd()
    if args.config:
        path = Path(args.config)
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
        base = path.resolve().parent
    srv = cfg.get("server", {})
    out = cfg.get("output", {})
    ident = cfg.get("identity", {})
    conn = cfg.get("connection", {})

    address = args.address or srv.get("address")
    if not address:
        raise SystemExit("no server address: give one on the command line or in [server] address")
    host, port = parse_address(address)

    def path_opt(value, root: Path) -> Path | None:
        if not value:
            return None
        p = Path(value).expanduser()
        return p if p.is_absolute() else root / p

    label = args.label or srv.get("label") or f"{host}_{port}"
    out_root = path_opt(args.out or out.get("directory") or "demos", base)
    if out.get("per_server_subdir", True):
        out_dir = out_root / label
    else:
        out_dir = out_root
    profiles = args.client or ident.get("client", ["openspades"])
    if isinstance(profiles, str):
        profiles = [profiles]
    history = ident.get("name_history", "names_used.txt")

    return Settings(
        host=host, port=port, label=label,
        aos_version=int(args.aos_version or srv.get("aos_version", 3)),
        out_dir=out_dir,
        file_name=out.get("file_name", "{date}_{time}Z_{server}_{map}"),
        compress=bool(args.gzip or out.get("compress", False)),
        sidecar=bool(out.get("sidecar", True)),
        max_minutes=float(args.max_minutes if args.max_minutes is not None
                          else out.get("max_minutes", 30)),
        split_on_map=bool(out.get("split_on_map", True)),
        min_players=int(args.min_players if args.min_players is not None
                        else out.get("min_players", 1)),
        empty_grace=float(out.get("empty_grace", 60)),
        profiles=tuple(profiles),
        os_info=ident.get("os_info") or None,
        names_file=path_opt(ident.get("names_file"), base),
        name_history=path_opt(history, out_dir) if history else None,
        join_delay=tuple(ident.get("join_delay", (1.5, 4.0))),
        reconnect_min=float(conn.get("reconnect_min", 5)),
        reconnect_max=float(conn.get("reconnect_max", 120)),
        banned_retry=float(conn.get("banned_retry", 1800)),
        require_spectator=bool(conn.get("require_spectator", True)),
        rtt_interval=float(conn.get("rtt_interval", 10)),
        once=bool(args.once),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="aos-liverec",
        description="Spectate a live Ace of Spades server and record client-format .demo files.")
    ap.add_argument("address", nargs="?", help="host[:port] or aos://<int>[:port]")
    ap.add_argument("-c", "--config", help="TOML config file")
    ap.add_argument("-o", "--out", help="output directory (default: demos)")
    ap.add_argument("--label", help="server label used in file names and subfolder")
    ap.add_argument("--aos-version", type=int, choices=(3, 4), help="3 = 0.75 (default), 4 = 0.76")
    ap.add_argument("--client", action="append", choices=sorted(PROFILES),
                    help="client profile; repeat to pick one at random per connection")
    ap.add_argument("--max-minutes", type=float, help="split files after this long (0 = per map only)")
    ap.add_argument("--min-players", type=int, help="pause recording below this many other players (0 = never)")
    ap.add_argument("--gzip", action="store_true", help="gzip finished demos")
    ap.add_argument("--duration", type=float, help="stop after this many seconds")
    ap.add_argument("--once", action="store_true", help="exit after the first disconnect")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--version", action="version", version=__version__)
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    settings = _settings(args)
    stop = threading.Event()

    def on_signal(signum, _frame):
        logging.getLogger("aos_liverec").info("signal %d: finishing files", signum)
        stop.set()

    signal.signal(signal.SIGINT, on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, on_signal)
    if args.duration:
        timer = threading.Timer(args.duration, stop.set)
        timer.daemon = True
        timer.start()
    Recorder(settings, stop).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
