"""Compare server-side demos with a client demo recorded in the same session.

    python compare.py <server demo dir> <client .demo>

Runs on the toolkit's own Python (needs numpy and aos_demo from ../../core).
For each server demo it checks that it parses cleanly, that the viewer id is
in StateData, and that its map is voxel-identical to the map the client
downloaded; then it prints packet-id counts and chat for each map, server
next to client. Exit code 1 if a check fails.

Expected differences: the server demo has no welcome/private messages
(sent to one player only), has both teams' team chat, starts a new map
snapshot on every split, and covers a slightly different time window.
"""
from __future__ import annotations

import collections
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core"))
from aos_demo.reader import Demo, read_demo  # noqa: E402
from aos_demo.state import new_state  # noqa: E402

MAP_START, CHAT = 18, 17


def map_segments(demo: Demo) -> list[list]:
    segs: list[list] = []
    for r in demo.records:
        if r.pid == MAP_START:
            segs.append([])
        if segs:
            segs[-1].append(r)
    return segs


def load(records, aos_version: int = 3):
    ws = new_state(Demo(1, aos_version, list(records)))
    ws.apply_all(records)
    ws.finish_map()
    return ws


def chat_lines(records) -> list[str]:
    return [r.data[3:].split(b"\0")[0].decode("cp437") for r in records if r.pid == CHAT]


def main(server_dir: str, client_path: str) -> int:
    client = read_demo(client_path)
    segments = map_segments(client)
    seg_maps = [load(seg, client.aos_version).map for seg in segments]
    print("client %s: %d map download(s)" % (Path(client_path).name, len(segments)))
    by_segment: dict[int, list] = collections.defaultdict(list)
    ok = True
    paths = list(Path(server_dir).glob("*.demo")) + list(Path(server_dir).glob("*.demo.gz"))
    for path in sorted(paths):
        demo = read_demo(path)
        ws = load(demo.records, demo.aos_version)
        match = next((i for i, m in enumerate(seg_maps)
                      if m is not None and ws.map is not None
                      and np.array_equal(m.solid, ws.map.solid)
                      and np.array_equal(m.color, ws.map.color)), None)
        good = not demo.trailing and ws.unknown == 0 and ws.own_pid >= 32 and match is not None
        ok &= good
        print("%s %s: viewer id %d, unknown %d, trailing %d B, map matches client download %s"
              % ("OK  " if good else "FAIL", path.name, ws.own_pid, ws.unknown,
                 len(demo.trailing), "#%d" % (match + 1) if match is not None else "none"))
        if match is not None:
            by_segment[match].append(demo)
    for i, seg in enumerate(segments):
        demos = by_segment.get(i)
        if not demos:
            continue
        c = collections.Counter(r.pid for r in seg)
        s = collections.Counter(r.pid for d in demos for r in d.records)
        print("\nmap #%d (%d server file(s))\n  id  client  server" % (i + 1, len(demos)))
        for pid in sorted(set(c) | set(s)):
            print("  %3d  %6d  %6d%s" % (pid, c[pid], s[pid], "" if c[pid] == s[pid] else "  *"))
        print("  chat, client:", chat_lines(seg))
        print("  chat, server:", [line for d in demos for line in chat_lines(d.records)])
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2]))
