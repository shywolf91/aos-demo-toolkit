# demo-to-mp4: render a player's POV from a `.demo`

`aos_render` turns an Ace of Spades 0.75/0.76 `.demo` into a first-person `.mp4` for any player in it. The recorder can be a spectator or another player.
It doesn't need a game client: it replays the packets into a world model (`../core`), draws each frame with a
ModernGL voxel renderer, and pipes the frames to FFmpeg.

## Requirements

- Python 3.11+, `pip install -e .[render]` from the repo root (numpy, moderngl, pillow)
- `ffmpeg` on your `PATH`
- A GPU with OpenGL 3.3, **or no GPU at all**: see [Rendering on a server without a GPU](#rendering-on-a-server-without-a-gpu)
- Optional: your own Ace of Spades install, for the `.kv6` player/weapon models. The renderer auto-detects
  `C:\Ace of Spades\kv6` and the usual Program Files paths, or you can pass `--models DIR`. **No game assets are shipped
  in this repo.** Without them, players are drawn as boxes.

## Usage

```powershell
# who is in the demo? (sessions = connect -> disconnect stints)
python demo-to-mp4/demo2mp4.py match.demo --list

# render a player by name (exact, case-insensitive, or a unique substring) or by id
python demo-to-mp4/demo2mp4.py match.demo "PlayerName" -o player.mp4
python demo-to-mp4/demo2mp4.py match.demo 7 --id

# just a clip around a timestamp, at 60 fps / 1080p
python demo-to-mp4/demo2mp4.py match.demo "PlayerName" --start 1234 --duration 10 --fps 60 --size 1920x1080
```

After `pip install -e .` the same command is also available as `demo2mp4`.

| Option | Meaning |
|---|---|
| `--session N` | Which stint to render if the name reconnects (1-based) |
| `--start / --end / --duration` | Demo time in seconds, clamped to the session |
| `--fps`, `--size WxH`, `--fov` | Default 30, 1280x720, 90° horizontal |
| `--no-hud` | No crosshair, kill feed or chat overlay |
| `--no-debris` | Debug/speed only: skip floating-block removal. The game always drops detached blocks, so the rendered map **diverges** from what players saw |
| `--no-models` / `--models DIR` | Box players / where to find the `.kv6` files |
| `--no-viewmodel` | Hide the player's own weapon |
| `--esp` | **Review aid:** box and name on every player, solid when in line of sight, dashed when hidden |
| `--reveal` | **Review aid:** draw players through walls as ghosts (red enemy, cyan team) |
| `--codec` | `auto` (default: first working GPU H.264 encoder: NVENC, Quick Sync or AMF; else x264), `x264`, `nvenc`, `qsv`, `amf`, `vp9`, `av1`. VP9/AV1 default to a `.webm` output |
| `--crf`, `--preset` | Quality on the x264 CRF scale, mapped per codec (default 20); `--preset` is x264 only (default veryfast) |

| `--backend` | `auto` (default: GPU if there is one, else CPU), `gpu`, or `cpu` (Mesa llvmpipe, no GPU needed) |
| `--threads N` | CPU mode: rasterizer threads; ffmpeg gets half. Default: half the cores, max 8 |
| `--max-cpu PCT` | Cap the renderer's average CPU at PCT% of the whole machine (it sleeps between frames) |
| `--low-priority` / `--normal-priority` | Idle priority for the renderer and ffmpeg. On by default in CPU mode |
| `--mesa PATH` | Windows CPU mode: Mesa's `opengl32.dll` (or set `AOS_MESA_DLL`) |

`--esp` and `--reveal` are for staff reviewing a suspected wallhack. They show what an ESP cheat *would* show, so you
can check whether the player's aim follows hidden targets. Pair them with flags from `../zhang-research`.

## Rendering on a server without a GPU

`--backend cpu` runs the **same shader** on Mesa's llvmpipe, a software OpenGL rasterizer, so the video matches a GPU
render. A lossless 4-second test differed on 0.001% of pixels, all of them voxel edges. Three settings keep it from
hogging the box:

1. **Idle priority** (default in CPU mode): the renderer and ffmpeg only get CPU the game server isn't using.
2. **`--threads N`**: hard cap on rasterizer threads; ffmpeg's encoder gets `-threads N/2`.
3. **`--max-cpu PCT`**: average ceiling for the renderer process, measured from its own CPU time (llvmpipe threads included) and enforced by sleeping between frames. ffmpeg runs separately and is held down by points 1 and 2.

```bash
# Debian/Ubuntu server: Mesa's EGL + llvmpipe, no X server needed
sudo apt install ffmpeg libegl1 libgl1-mesa-dri
python demo-to-mp4/demo2mp4.py match.demo "PlayerName" --backend cpu --size 854x480 \
    --start 1234 --duration 60 --threads 4 --max-cpu 25 -o clip.mp4
```

On Windows, download a Mesa build (for example mesa-dist-win), then pass `--mesa C:\path\to\x64\opengl32.dll` or set
`AOS_MESA_DLL`. Each render prints its speed and measured CPU use on the last line, for example
`9.5 fps, avg CPU 5.1 cores (renderer, excl. ffmpeg)`.

Measured on a 12-core desktop with an old Mesa 12 llvmpipe (128-bit SIMD). Current Mesa on AVX2 should be faster.

| Output | Threads | `--max-cpu` | Speed | Renderer CPU |
|---|---|---|---|---|
| 1280x720 | 4 | none | ~4.4 fps | ~4 cores |
| 854x480 | 6 | none | 9.5 fps | 5.1 cores |
| 854x480 | 6 | 25 (3 of 12 cores) | 5.2 fps | 3.0 cores |
| 854x480 | 6 | 10 | 2.1 fps | 1.2 cores |
| 640x360 | 4 | none | ~12 fps | ~4 cores |

A 1-minute clip at 480p/30 fps is 1,800 frames, so about 3 minutes uncapped, or 6 minutes at `--max-cpu 25`.
Full hour-long demos take hours on a CPU. Use CPU mode for clips around the moments you care about, and a GPU machine for whole matches.

## How it works

1. **Parse** (`aos_demo.reader`): `<BB` header, then `<fH` + payload records. The parser is total: unknown packets are kept, and a truncated tail is tolerated.
2. **Simulate** (`aos_demo.state`): inflate the map stream (ignoring the unreliable MapStart size), apply
   BlockAction/BlockLine edits, and track the roster, teams, HP, weapons, tools, colours, kills and chat.
3. **Poses** (`aos_demo.timeline`): split players into sessions and interpolate position and orientation
   (slerp) between WorldUpdates to the output frame rate. The source rate is measured, never assumed (we've seen 10–34 Hz).
4. **Render** (`headless/gl_renderer.py`, context from `headless/backend.py`): DDA raymarch on the GPU (or on the CPU via llvmpipe) through the 512×512×64 voxel grid with fog, plus
   KV6 player and weapon models (`models.py`, `kv6.py`) and a viewmodel.
5. **Overlay** (`headless/overlay.py`): HUD, kill feed, chat and the ESP/reveal layers.
6. **Encode** (`headless/ffmpeg_writer.py`): raw RGB frames piped to `ffmpeg` (GPU H.264 when available, else libx264; VP9/AV1 on request).

Remember that Z is inverted in AoS: `z = 0` is the sky and `z = 63` is the water.

## Limitations

- Only what the recorder's client received gets drawn. Players outside the server's update range, and other players' hit markers, aren't in a client demo.
- Rendering stops when the player disconnects (`stopped: player disconnected`).
- Pipeline A (replaying through a real client such as ZeroSpades/OpenSpades with `x11grab`) is planned but not built.
  OpenSpades crashes on chat floods while fast-forwarding, so that pipeline has to drop chat packets while seeking.
