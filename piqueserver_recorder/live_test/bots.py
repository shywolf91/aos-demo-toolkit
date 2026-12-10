"""Two minimal AoS 0.75 bots for a local recorder test (see ../README.md).

Each bot records what it receives as a client-side .demo, joins a team after
every map load and chats; bot A shoots bot B, logs in as admin, splits the
recording and advances the map.

Run with the Python that has Piqueserver installed (it provides `enet`):
    python -I bots.py <port> <outdir> <admin-password>
Only point it at a local test server.
"""
import struct
import sys
import time

import enet

PORT, OUT, ADMIN_PW = int(sys.argv[1]), sys.argv[2], sys.argv[3]


class Bot:
    def __init__(self, name, team):
        self.name, self.team = name, team
        self.host = enet.Host(None, 1, 1, 0, 0)
        self.host.compress_with_range_coder()
        self.peer = self.host.connect(enet.Address(b"127.0.0.1", PORT), 1, 3)
        self.t0 = time.monotonic()
        self.demo = bytearray(struct.pack("<BB", 1, 3))
        self.pid = None
        self.joined_maps = 0
        self.maps = 0
        self.connected = False

    def send(self, data):
        self.peer.send(0, enet.Packet(data, enet.PACKET_FLAG_RELIABLE))

    def chat(self, text, team=False):
        self.send(bytes([17, self.pid or 0, 1 if team else 0]) + text.encode() + b"\0")

    def hit(self, victim):
        self.send(bytes([5, victim, 1]))           # torso

    def pump(self):
        while True:
            ev = self.host.service(0)
            if ev is None or ev.type == enet.EVENT_TYPE_NONE:
                return
            if ev.type == enet.EVENT_TYPE_CONNECT:
                self.connected = True
            elif ev.type == enet.EVENT_TYPE_RECEIVE:
                data = bytes(ev.packet.data)
                self.demo += struct.pack("<fH", time.monotonic() - self.t0, len(data)) + data
                if data[0] == 18:
                    self.maps += 1
                elif data[0] == 15:
                    self.pid = data[1]
                    # join: ExistingPlayer(pid, team, weapon, tool, kills, b, g, r, name)
                    self.send(bytes([9]) + struct.pack("<BbBBI3B", self.pid, self.team, 0, 2, 0, 0, 0, 0)
                              + self.name.encode() + b"\0")
                    self.joined_maps += 1

    def close(self, path):
        self.peer.disconnect()
        end = time.monotonic() + 1
        while time.monotonic() < end:
            self.host.service(50)
        with open(path, "wb") as fh:
            fh.write(self.demo)


def run_for(bots, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        for b in bots:
            b.pump()
        time.sleep(0.005)


def wait_joined(bots, n, timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not all(b.joined_maps >= n for b in bots):
        run_for(bots, 0.1)
    assert all(b.joined_maps >= n for b in bots), [(b.name, b.joined_maps) for b in bots]


a, b = Bot("BotA", 0), Bot("BotB", 1)
bots = [a, b]
wait_joined(bots, 1)
run_for(bots, 2)
a.chat("hello everyone")
b.chat("green team only", team=True)
a.hit(b.pid)
a.chat("/login " + ADMIN_PW)
run_for(bots, 1)
a.chat("/demo status")
run_for(bots, 2)
a.chat("/demo split")
run_for(bots, 2)
a.chat("/advancemap")
wait_joined(bots, 2)
run_for(bots, 2)
a.chat("after the map change")
run_for(bots, 3)
a.close(OUT + "/client_BotA.demo")
b.close(OUT + "/client_BotB.demo")
print("bots done: pids", a.pid, b.pid, "maps seen", a.maps, b.maps)
