# Recorder hook reference

Verify every name against the installed server version (`grep -n "def broadcast_contained\|def update_network\|def on_hit\|on_hit_recieved" -r <server>/pyspades <server>/piqueserver`). The names below are the pyspades/piqueserver conventions.

| Need | Hook | Notes |
|---|---|---|
| Install | `def apply_script(protocol, connection, config): ... return P, C` | listed in the server config `scripts` |
| New map | `Protocol.on_map_change(self, map)` | start the new recording and synthesize the keyframe |
| Map end | `Protocol.on_map_leave(self)` | finalize |
| Broadcasts | `Protocol.broadcast_contained(self, contained, unsequenced=False, sender=None, team=None, save=False, rule=None)` | use `*args, **kwargs` passthrough so minor piqueserver signature changes do not break the override |
| World tick | `Protocol.update_network(self)` | build or copy the WorldUpdate here; VierEck supports `parallel_ups` |
| Hits (accepted) | `Connection.on_hit(self, hit_amount, hit_player, type, grenade)` | return the value from super; `False` cancels |
| Hits (raw) | `Connection.on_hit_recieved(self, contained)` (pyspades handler, misspelled) | log even when the server rejects it |
| Disconnect | `Connection.on_disconnect(self)` | the roster changes are already broadcast as PlayerLeft |
| Server time | `self.loop` / `reactor.seconds()` / `time.monotonic()` | use monotonic for `t` |

## Buffer and flush shim

```python
class _Sink(object):                      # py2/py3 compatible on purpose
    def __init__(self, path, schedule_thread):
        self.path, self.buf, self.lock = path, bytearray(), threading.Lock()
        self.schedule_thread = schedule_thread   # reactor.callInThread or loop.run_in_executor wrapper
    def add(self, t, payload):            # called on the game thread: O(len) memcpy only
        self.buf += struct.pack('<fH', t, len(payload)); self.buf += payload
    def flush(self):                      # called by a LoopingCall / periodic task
        if not self.buf: return
        chunk, self.buf = self.buf, bytearray()
        self.schedule_thread(self._write, bytes(chunk))
    def _write(self, data):               # worker thread
        with self.lock, open(self.path, 'ab') as fh: fh.write(data)
```
Writes are ordered because `_write` takes the lock and chunks are scheduled in order. With a thread pool, use a **single-thread** executor or a queue plus one dedicated writer thread to guarantee ordering.

## Keyframe synthesis on map change

Reuse the server's join path. The bytes a fresh spectator receives are MapStart + MapChunks (the server's map generator), StateData, and ExistingPlayer per player. Generate them into the sink with the recorder's virtual pid in StateData byte 1. Choose a pid that's unused for the whole map (VierEck uses 33 when full). Playback tools (aos_replay `playback.py`) read this byte to spawn the viewer.
