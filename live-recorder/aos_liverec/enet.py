"""Minimal pure-Python ENet 1.3 client peer (one server, UDP, IPv4).

Covers what an Ace of Spades client needs: the CONNECT / VERIFY_CONNECT
handshake, acknowledgements, reliable, unreliable, unsequenced and fragmented
receives with ENet's in-order delivery, reliable sends with retransmission,
pings, RTT tracking, graceful and forced disconnects, and the range coder
(``rangecoder.py``) in both directions.

It deliberately builds the same CONNECT command a C ENet client would, so the
server sees an ordinary peer. ``connect_params`` let a profile copy a specific
client (OpenSpades calls ``enet_host_create(NULL, 1, 1, 100000, 100000)``).

Wire format: network byte order (big-endian) throughout ENet's own headers;
the payloads are AoS packets and stay little-endian.
"""
from __future__ import annotations

import errno
import random
import select
import socket
import struct
import time
from dataclasses import dataclass, field

from . import rangecoder

# commands
ACKNOWLEDGE = 1
CONNECT = 2
VERIFY_CONNECT = 3
DISCONNECT = 4
PING = 5
SEND_RELIABLE = 6
SEND_UNRELIABLE = 7
SEND_FRAGMENT = 8
SEND_UNSEQUENCED = 9
BANDWIDTH_LIMIT = 10
THROTTLE_CONFIGURE = 11
SEND_UNRELIABLE_FRAGMENT = 12

FLAG_ACKNOWLEDGE = 0x80
FLAG_UNSEQUENCED = 0x40
HEADER_FLAG_COMPRESSED = 1 << 14
HEADER_FLAG_SENT_TIME = 1 << 15
HEADER_SESSION_MASK = 3 << 12
MAX_PEER_ID = 0xFFF

COMMAND_SIZES = {
    ACKNOWLEDGE: 8, CONNECT: 48, VERIFY_CONNECT: 44, DISCONNECT: 8, PING: 4,
    SEND_RELIABLE: 6, SEND_UNRELIABLE: 8, SEND_FRAGMENT: 24, SEND_UNSEQUENCED: 8,
    BANDWIDTH_LIMIT: 12, THROTTLE_CONFIGURE: 16, SEND_UNRELIABLE_FRAGMENT: 24,
}

MAX_MTU = 4096
MAX_FRAGMENT_COUNT = 1024 * 1024
MAX_PACKET_SIZE = 32 * 1024 * 1024
RELIABLE_WINDOW_SIZE = 0x1000
FREE_RELIABLE_WINDOWS = 8
UNSEQUENCED_WINDOW_SIZE = 1024
PING_INTERVAL = 0.5
TIMEOUT_MINIMUM = 5.0
TIMEOUT_MAXIMUM = 30.0

_CMD_HDR = struct.Struct(">BBH")
_ACK = struct.Struct(">BBHHH")
_CONNECT = struct.Struct(">BBHHBBIIIIIIIIII")       # 48
_VERIFY = struct.Struct(">HBBIIIIIIIII")            # after the 4-byte header (40)
_FRAGMENT = struct.Struct(">HHIIII")                # after the 4-byte header (20)

# Event kinds
EV_CONNECT = "connect"
EV_RECEIVE = "receive"
EV_DISCONNECT = "disconnect"
# Disconnect data for local causes (outside the 32-bit range a server can send)
DISCONNECT_TIMEOUT = -1
DISCONNECT_REFUSED = -2


@dataclass(slots=True)
class Event:
    kind: str
    data: bytes | int          # packet payload, or disconnect data
    time: float                # time.monotonic() when the completing datagram arrived
    channel: int = 0


@dataclass(slots=True)
class ConnectParams:
    """Fields of ENet's CONNECT command (C defaults unless a profile changes them)."""
    channels: int = 1
    incoming_bandwidth: int = 0
    outgoing_bandwidth: int = 0
    mtu: int = 1400
    throttle_interval: int = 5000
    throttle_acceleration: int = 2
    throttle_deceleration: int = 2
    compress: bool = True          # enet_host_compress_with_range_coder


@dataclass(slots=True)
class _Sent:
    channel: int
    seq: int
    payload: bytes             # the full command bytes
    sent_at: float = 0.0
    first_sent: float = 0.0
    timeout: float = 0.5
    command: int = 0


@dataclass(slots=True)
class _Fragments:
    total: int
    count: int
    buf: bytearray
    got: set = field(default_factory=set)


@dataclass(slots=True)
class _Channel:
    in_rel: int = 0                    # last delivered reliable sequence number
    in_unrel: int = 0
    out_rel: int = 0
    out_unrel: int = 0
    reliable: dict = field(default_factory=dict)     # seq -> bytes | _Fragments (+count)
    held_unrel: list = field(default_factory=list)   # (rel, unrel, bytes)
    unrel_frags: dict = field(default_factory=dict)  # (rel, start) -> _Fragments


def _ahead(seq: int, base: int) -> int:
    """Distance of u16 ``seq`` past ``base`` (0..65535)."""
    return (seq - base) & 0xFFFF


class Peer:
    """One ENet connection to a server. Drive it with ``service()``."""

    def __init__(self, address: tuple[str, int], connect_data: int,
                 params: ConnectParams | None = None, rcvbuf: int = 4 << 20) -> None:
        self.params = params or ConnectParams()
        self.connect_data = connect_data & 0xFFFFFFFF
        infos = socket.getaddrinfo(address[0], address[1], socket.AF_INET, socket.SOCK_DGRAM)
        self.address = infos[0][4]
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        except OSError:
            pass
        self.sock.setblocking(False)
        self.sock.bind(("0.0.0.0", 0))
        self.state = "disconnected"
        self.channels = [_Channel() for _ in range(max(1, self.params.channels))]
        self.peer_out_rel = 0                  # sequence numbers of channel 0xFF commands
        self.outgoing_peer_id = MAX_PEER_ID
        self.incoming_session = 0xFF
        self.outgoing_session = 0xFF
        self.mtu = self.params.mtu
        self.connect_id = random.getrandbits(32)
        self.t0 = time.monotonic()
        self.sent: dict[tuple[int, int], _Sent] = {}
        self.queue: list[bytes] = []           # commands waiting for the next datagram
        self.acks: list[tuple[int, int, int]] = []
        self.events: list[Event] = []
        self.rtt = 0.5
        self.rtt_var = 0.0
        self.rtt_samples = 0
        self.last_receive = time.monotonic()   # any datagram from the server
        self.last_ack = time.monotonic()
        self.connect_started = 0.0
        self.disconnect_data = 0
        self.disconnect_started = 0.0
        self.unseq_seen: set[int] = set()
        self.unseq_base = 0
        self.bytes_in = 0
        self.bytes_out = 0
        self.datagrams_in = 0
        self.compressed_in = 0
        self.dropped = 0

    # ------------------------------------------------------------------ time
    def _ms(self, now: float) -> int:
        return int((now - self.t0) * 1000) & 0xFFFFFFFF

    # --------------------------------------------------------------- control
    def connect(self) -> None:
        p = self.params
        if p.outgoing_bandwidth == 0:
            window = 65536
        else:
            window = (p.outgoing_bandwidth // 65536) * 4096
        window = min(65536, max(4096, window))
        self.state = "connecting"
        self.connect_started = time.monotonic()
        self.peer_out_rel = (self.peer_out_rel + 1) & 0xFFFF
        cmd = _CONNECT.pack(CONNECT | FLAG_ACKNOWLEDGE, 0xFF, self.peer_out_rel,
                            0,                    # outgoingPeerID = our incomingPeerID
                            0xFF, 0xFF,           # session ids (reset values)
                            self.mtu, window, len(self.channels),
                            p.incoming_bandwidth, p.outgoing_bandwidth,
                            p.throttle_interval, p.throttle_acceleration,
                            p.throttle_deceleration, 0, self.connect_data)
        # connectID is copied unswapped by C ENet: write it in native order
        cmd = cmd[:40] + struct.pack("=I", self.connect_id) + cmd[44:]
        self._queue_reliable(0xFF, self.peer_out_rel, cmd, CONNECT)
        self._flush(time.monotonic())

    def send(self, data: bytes, channel: int = 0, reliable: bool = True) -> None:
        if self.state != "connected":
            return
        ch = self.channels[channel]
        if len(data) > self.mtu - 4 - 24:
            raise ValueError("packet larger than one datagram; fragmenting sends is not implemented")
        if reliable:
            ch.out_rel = (ch.out_rel + 1) & 0xFFFF
            ch.out_unrel = 0
            cmd = struct.pack(">BBHH", SEND_RELIABLE | FLAG_ACKNOWLEDGE, channel, ch.out_rel,
                              len(data)) + data
            self._queue_reliable(channel, ch.out_rel, cmd, SEND_RELIABLE)
        else:
            ch.out_unrel = (ch.out_unrel + 1) & 0xFFFF
            self.queue.append(struct.pack(">BBHHH", SEND_UNRELIABLE, channel, ch.out_rel,
                                          ch.out_unrel, len(data)) + data)

    def disconnect(self, data: int = 0) -> None:
        """Graceful disconnect: the DISCONNECT event follows once the server acks."""
        if self.state in ("disconnected", "disconnecting"):
            return
        if self.state == "connecting":
            self.disconnect_now(data)
            return
        self.sent.clear()
        self.queue.clear()
        self.peer_out_rel = (self.peer_out_rel + 1) & 0xFFFF
        cmd = struct.pack(">BBHI", DISCONNECT | FLAG_ACKNOWLEDGE, 0xFF, self.peer_out_rel, data)
        self._queue_reliable(0xFF, self.peer_out_rel, cmd, DISCONNECT)
        self.state = "disconnecting"
        self.disconnect_started = time.monotonic()
        self.disconnect_data = data
        self._flush(time.monotonic())

    def disconnect_now(self, data: int = 0) -> None:
        """Tell the server once (unreliably) and drop the connection."""
        if self.state in ("connected", "disconnecting"):
            cmd = struct.pack(">BBHI", DISCONNECT | FLAG_UNSEQUENCED, 0xFF, 0, data)
            self._send_datagram([cmd], time.monotonic(), want_time=False)
        self.state = "disconnected"
        self.sent.clear()
        self.queue.clear()

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    # --------------------------------------------------------------- service
    def service(self, timeout: float = 0.0) -> list[Event]:
        """Wait up to ``timeout`` s for traffic, handle it, run timers, flush.
        Returns the events that became ready (possibly several)."""
        if self.state != "disconnected":
            try:
                ready, _, _ = select.select([self.sock], [], [], max(0.0, timeout))
            except (OSError, ValueError):
                ready = []
            if ready:
                self._drain()
            now = time.monotonic()
            self._timers(now)
            self._flush(now)
        out, self.events = self.events, []
        return out

    def _drain(self) -> None:
        while True:
            try:
                dgram, addr = self.sock.recvfrom(65535)
            except BlockingIOError:
                return
            except OSError as exc:
                # Windows reports an ICMP port-unreachable as WSAECONNRESET
                if getattr(exc, "winerror", None) == 10054 or exc.errno in (errno.ECONNREFUSED,
                                                                              errno.ECONNRESET):
                    continue
                return
            if addr != self.address:
                continue
            now = time.monotonic()
            self.bytes_in += len(dgram)
            self.datagrams_in += 1
            self._datagram(dgram, now)
            if self.state == "disconnected":
                return

    def _timers(self, now: float) -> None:
        if self.state == "connecting" and now - self.connect_started > 10.0:
            self._lost(DISCONNECT_TIMEOUT, now)
            return
        if self.state == "disconnecting" and now - self.disconnect_started > 3.0:
            self._lost(self.disconnect_data, now)
            return
        for s in list(self.sent.values()):
            if now - s.first_sent > TIMEOUT_MAXIMUM or (
                    now - s.first_sent > TIMEOUT_MINIMUM and now - self.last_receive > TIMEOUT_MINIMUM):
                self._lost(DISCONNECT_TIMEOUT, now)
                return
            if now - s.sent_at >= s.timeout:
                s.timeout = min(s.timeout * 2, TIMEOUT_MAXIMUM)
                s.sent_at = now
                self.queue.append(s.payload)
        if (self.state == "connected" and not self.sent
                and now - self.last_ack >= PING_INTERVAL):
            self.peer_out_rel = (self.peer_out_rel + 1) & 0xFFFF
            cmd = struct.pack(">BBH", PING | FLAG_ACKNOWLEDGE, 0xFF, self.peer_out_rel)
            self._queue_reliable(0xFF, self.peer_out_rel, cmd, PING)
            self.last_ack = now           # one ping in flight at a time

    def _lost(self, data: int, now: float) -> None:
        self.state = "disconnected"
        self.sent.clear()
        self.queue.clear()
        self.events.append(Event(EV_DISCONNECT, data, now))

    # -------------------------------------------------------------- outgoing
    def _queue_reliable(self, channel: int, seq: int, cmd: bytes, command: int) -> None:
        now = time.monotonic()
        rto = self.rtt + 4 * self.rtt_var if self.rtt_samples else 0.5
        s = _Sent(channel, seq, cmd, now, now, max(rto, 0.05), command)
        self.sent[(channel, seq)] = s
        self.queue.append(cmd)

    def _flush(self, now: float) -> None:
        if self.state == "disconnected" or not (self.acks or self.queue):
            return
        cmds: list[bytes] = []
        for ch, seq, sent_time in self.acks:
            cmds.append(_ACK.pack(ACKNOWLEDGE, ch, seq, seq, sent_time))
        self.acks.clear()
        cmds.extend(self.queue)
        self.queue.clear()
        # pack into MTU-sized datagrams
        batch: list[bytes] = []
        size = 4
        for c in cmds:
            if batch and size + len(c) > self.mtu:
                self._send_datagram(batch, now)
                batch, size = [], 4
            batch.append(c)
            size += len(c)
        if batch:
            self._send_datagram(batch, now)

    def _send_datagram(self, cmds: list[bytes], now: float, want_time: bool | None = None) -> None:
        body = b"".join(cmds)
        if want_time is None:
            want_time = any(c[0] & FLAG_ACKNOWLEDGE for c in cmds)
        flags = 0
        if self.params.compress and len(body) > 0:
            z = rangecoder.compress(body, len(body))
            if z is not None and len(z) < len(body):
                body = z
                flags |= HEADER_FLAG_COMPRESSED
        peer_id = self.outgoing_peer_id
        if peer_id < MAX_PEER_ID:
            flags |= (self.outgoing_session & 3) << 12
        if want_time:
            flags |= HEADER_FLAG_SENT_TIME
            header = struct.pack(">HH", peer_id | flags, self._ms(now) & 0xFFFF)
        else:
            header = struct.pack(">H", peer_id | flags)
        dgram = header + body
        try:
            self.sock.sendto(dgram, self.address)
            self.bytes_out += len(dgram)
        except OSError:
            pass

    # -------------------------------------------------------------- incoming
    def _datagram(self, dgram: bytes, now: float) -> None:
        if len(dgram) < 2:
            return
        (raw_peer,) = struct.unpack_from(">H", dgram, 0)
        flags = raw_peer & (HEADER_FLAG_COMPRESSED | HEADER_FLAG_SENT_TIME)
        session = (raw_peer & HEADER_SESSION_MASK) >> 12
        peer_id = raw_peer & MAX_PEER_ID
        if peer_id != 0 and peer_id != MAX_PEER_ID:
            return
        if self.outgoing_peer_id < MAX_PEER_ID and session != (self.incoming_session & 3):
            return
        hsize = 4 if flags & HEADER_FLAG_SENT_TIME else 2
        if len(dgram) < hsize:
            return
        sent_time = struct.unpack_from(">H", dgram, 2)[0] if hsize == 4 else None
        body = dgram[hsize:]
        if flags & HEADER_FLAG_COMPRESSED:
            body = rangecoder.decompress(body, MAX_MTU - hsize)
            if not body:
                self.dropped += 1
                return
            self.compressed_in += 1
        self.last_receive = now
        pos, end = 0, len(body)
        while pos + 4 <= end:
            command, channel, seq = _CMD_HDR.unpack_from(body, pos)
            number = command & 0x0F
            size = COMMAND_SIZES.get(number)
            if size is None or pos + size > end:
                break
            start = pos
            pos += size
            payload_len = 0
            if number in (SEND_RELIABLE,):
                payload_len = struct.unpack_from(">H", body, start + 4)[0]
            elif number in (SEND_UNRELIABLE, SEND_UNSEQUENCED):
                payload_len = struct.unpack_from(">H", body, start + 6)[0]
            elif number in (SEND_FRAGMENT, SEND_UNRELIABLE_FRAGMENT):
                payload_len = struct.unpack_from(">H", body, start + 6)[0]
            if pos + payload_len > end:
                break
            payload = body[pos:pos + payload_len]
            pos += payload_len
            ok = self._command(number, channel, seq, body, start, payload, now, sent_time)
            if ok is False:
                break
            if command & FLAG_ACKNOWLEDGE and sent_time is not None and self.state != "disconnected":
                self.acks.append((channel, seq, sent_time))
            if self.state == "disconnected":
                return

    def _command(self, number: int, channel: int, seq: int, body: bytes, start: int,
                 payload: bytes, now: float, sent_time: int | None) -> bool | None:
        if number == ACKNOWLEDGE:
            _c, ch, _s, rseq, rtime = _ACK.unpack_from(body, start)
            self._on_ack(ch, rseq, rtime, now)
        elif number == VERIFY_CONNECT:
            if self.state != "connecting":
                return None
            (out_peer, in_sess, out_sess, mtu, window, nchan, _ib, _ob,
             ti, ta, td, _cid) = _VERIFY.unpack_from(body, start + 4)
            cid = struct.unpack_from("=I", body, start + 40)[0]
            p = self.params
            if (cid != self.connect_id or (ti, ta, td) != (p.throttle_interval,
                                                         p.throttle_acceleration,
                                                         p.throttle_deceleration)
                    or not 1 <= nchan <= 255):
                self._lost(DISCONNECT_REFUSED, now)
                return False
            self.sent.pop((0xFF, 1), None)
            self.sent = {k: v for k, v in self.sent.items() if v.command != CONNECT}
            self.outgoing_peer_id = out_peer
            self.incoming_session = in_sess
            self.outgoing_session = out_sess
            self.mtu = min(self.mtu, max(576, min(MAX_MTU, mtu)))
            if nchan < len(self.channels):
                del self.channels[nchan:]
            self.state = "connected"
            self.last_ack = now
            self.events.append(Event(EV_CONNECT, self.connect_data, now))
        elif number == DISCONNECT:
            if self.state == "disconnected":
                return None
            data = struct.unpack_from(">I", body, start + 4)[0]
            # ack it now: _lost() ends the connection before _datagram would
            self.acks.clear()
            self.queue.clear()
            self.sent.clear()
            if body[start] & FLAG_ACKNOWLEDGE and sent_time is not None:
                ack = _ACK.pack(ACKNOWLEDGE, channel, seq, seq, sent_time)
                self._send_datagram([ack], now, want_time=False)
            self._lost(data, now)
            return False
        elif number in (PING, BANDWIDTH_LIMIT, THROTTLE_CONFIGURE, CONNECT):
            pass
        elif self.state not in ("connected", "disconnecting"):
            return False
        elif channel >= len(self.channels):
            return False
        elif number == SEND_RELIABLE:
            self._recv_reliable(self.channels[channel], channel, seq, payload, now)
        elif number == SEND_FRAGMENT:
            start_seq, _len, count, number_, total, offset = _FRAGMENT.unpack_from(body, start + 4)
            self._recv_fragment(self.channels[channel], channel, seq, start_seq, count, number_,
                                total, offset, payload, now)
        elif number == SEND_UNRELIABLE:
            unrel = struct.unpack_from(">H", body, start + 4)[0]
            self._recv_unreliable(self.channels[channel], channel, seq, unrel, payload, now)
        elif number == SEND_UNRELIABLE_FRAGMENT:
            start_seq, _len, count, number_, total, offset = _FRAGMENT.unpack_from(body, start + 4)
            self._recv_unrel_fragment(self.channels[channel], channel, seq, start_seq, count,
                                      number_, total, offset, payload, now)
        elif number == SEND_UNSEQUENCED:
            group = struct.unpack_from(">H", body, start + 4)[0]
            self._recv_unsequenced(channel, group, payload, now)
        return None

    def _on_ack(self, channel: int, rseq: int, rtime: int, now: float) -> None:
        s = self.sent.pop((channel, rseq), None)
        sample_ms = (self._ms(now) - rtime) & 0xFFFF
        if sample_ms < 0x8000:
            sample = max(sample_ms, 1) / 1000.0
            if self.rtt_samples == 0:
                self.rtt, self.rtt_var = sample, sample / 2
            else:
                self.rtt_var -= self.rtt_var / 4
                diff = abs(sample - self.rtt)
                self.rtt_var += diff / 4
                self.rtt += (sample - self.rtt) / 8
            self.rtt_samples += 1
        self.last_ack = now
        if s is not None and s.command == DISCONNECT and self.state == "disconnecting":
            self._lost(self.disconnect_data, now)

    # reliable ------------------------------------------------------------
    def _window_ok(self, ch: _Channel, seq: int) -> bool:
        d = _ahead(seq, ch.in_rel)
        return 0 < d < (FREE_RELIABLE_WINDOWS - 1) * RELIABLE_WINDOW_SIZE

    def _recv_reliable(self, ch: _Channel, channel: int, seq: int, payload: bytes, now: float) -> None:
        if not self._window_ok(ch, seq) or seq in ch.reliable:
            return                                  # duplicate or out of window (still acked)
        ch.reliable[seq] = (payload, 1)
        self._dispatch_reliable(ch, channel, now)

    def _recv_fragment(self, ch: _Channel, channel: int, seq: int, start_seq: int, count: int,
                       number: int, total: int, offset: int, payload: bytes, now: float) -> None:
        if not self._window_ok(ch, start_seq):
            return
        if (count > MAX_FRAGMENT_COUNT or number >= count or total > MAX_PACKET_SIZE
                or offset >= total or len(payload) > total - offset):
            return
        entry = ch.reliable.get(start_seq)
        if entry is None:
            entry = (_Fragments(total, count, bytearray(total)), count)
            ch.reliable[start_seq] = entry
        frag = entry[0]
        if not isinstance(frag, _Fragments) or frag.total != total or frag.count != count:
            return
        if number not in frag.got:
            frag.got.add(number)
            frag.buf[offset:offset + len(payload)] = payload
            if len(frag.got) == count:
                self._dispatch_reliable(ch, channel, now)

    def _dispatch_reliable(self, ch: _Channel, channel: int, now: float) -> None:
        while True:
            nxt = (ch.in_rel + 1) & 0xFFFF
            entry = ch.reliable.get(nxt)
            if entry is None:
                return
            data, count = entry
            if isinstance(data, _Fragments):
                if len(data.got) < data.count:
                    return
                data = bytes(data.buf)
            del ch.reliable[nxt]
            ch.in_rel = (nxt + count - 1) & 0xFFFF
            ch.in_unrel = 0
            self.events.append(Event(EV_RECEIVE, data, now, channel))
            self._dispatch_unreliable(ch, channel, now)

    # unreliable ----------------------------------------------------------
    def _recv_unreliable(self, ch: _Channel, channel: int, rel: int, unrel: int, payload: bytes,
                         now: float) -> None:
        if rel == ch.in_rel:
            if unrel <= ch.in_unrel:
                return
            ch.in_unrel = unrel
            self.events.append(Event(EV_RECEIVE, payload, now, channel))
            return
        if not self._window_ok(ch, rel):
            return                                   # older than the reliable stream: stale
        ch.held_unrel.append((rel, unrel, payload))

    def _recv_unrel_fragment(self, ch: _Channel, channel: int, rel: int, start: int, count: int,
                             number: int, total: int, offset: int, payload: bytes,
                             now: float) -> None:
        if rel != ch.in_rel and not self._window_ok(ch, rel):
            return
        if rel == ch.in_rel and start <= ch.in_unrel:
            return
        if (count > MAX_FRAGMENT_COUNT or number >= count or total > MAX_PACKET_SIZE
                or offset >= total or len(payload) > total - offset):
            return
        key = (rel, start)
        frag = ch.unrel_frags.get(key)
        if frag is None:
            frag = ch.unrel_frags[key] = _Fragments(total, count, bytearray(total))
        if frag.total != total or frag.count != count or number in frag.got:
            return
        frag.got.add(number)
        frag.buf[offset:offset + len(payload)] = payload
        if len(frag.got) == count:
            del ch.unrel_frags[key]
            self._recv_unreliable(ch, channel, rel, start, bytes(frag.buf), now)
        if len(ch.unrel_frags) > 64:                 # abandon stale partial packets
            for k in list(ch.unrel_frags)[:-32]:
                del ch.unrel_frags[k]

    def _dispatch_unreliable(self, ch: _Channel, channel: int, now: float) -> None:
        if not ch.held_unrel:
            return
        keep = []
        ready = []
        for rel, unrel, payload in ch.held_unrel:
            if rel == ch.in_rel:
                ready.append((unrel, payload))
            elif self._window_ok(ch, rel):
                keep.append((rel, unrel, payload))
            # else: its reliable has passed; ENet drops it too
        ch.held_unrel = keep
        for unrel, payload in sorted(ready, key=lambda r: r[0]):
            if unrel > ch.in_unrel:
                ch.in_unrel = unrel
                self.events.append(Event(EV_RECEIVE, payload, now, channel))

    def _recv_unsequenced(self, channel: int, group: int, payload: bytes, now: float) -> None:
        d = _ahead(group, self.unseq_base)
        if d >= 32 * UNSEQUENCED_WINDOW_SIZE:
            return
        if d >= UNSEQUENCED_WINDOW_SIZE:
            self.unseq_base = (group - group % UNSEQUENCED_WINDOW_SIZE) & 0xFFFF
            self.unseq_seen = set()
        if group in self.unseq_seen:
            return
        self.unseq_seen.add(group)
        self.events.append(Event(EV_RECEIVE, payload, now, channel))
