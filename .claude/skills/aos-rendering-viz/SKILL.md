---
name: aos-rendering-viz
description: Rendering Ace of Spades .demo files to video and images. Use when building player-POV .mp4 renders (Pipeline A Xvfb+ZeroSpades/OpenSpades+FFmpeg x11grab, or Pipeline B headless ModernGL DDA voxel raymarcher / Numba raycaster piped to FFmpeg), pose interpolation to 30/60 FPS, ESP/aim overlays, 2D minimap replay animations, Gaussian heatmaps, or 3D voxel build/destroy time-lapses.
---

# Rendering and visualization (`aos_render`, `aos_viz`)

Pipeline details and code skeletons are in [reference/pipelines.md](reference/pipelines.md).

## Choosing a pipeline

| | Pipeline A: real client | Pipeline B: headless renderer (preferred) |
|---|---|---|
| Fidelity | Authentic client look, models, particles | Voxels + simple player boxes/models, deterministic |
| Speed | Real time (1×) at best, and seeking costs a fast-forward | Faster than real time on GPU, and parallelisable |
| Deps | Linux/WSL, Xvfb, ZeroSpades/OpenSpades build, py3 playback server | Python, numpy, moderngl (EGL/standalone) or numba, ffmpeg |
| Determinism | Timing jitter, client crashes on chat floods | Frame-exact, repeatable for evidence |
| Overlays | Client ESP only | Arbitrary: ESP boxes, aim rays, ω graphs, occlusion flags |

Use A for "what the player saw" presentation clips. Use B for batch evidence, Discord `!clip`, and anything automated.

## Shared building blocks

- **Timeline:** `WorldState` from `aos_demo`, stepped to each frame time `T = t0 + k/fps`. Apply all records with `t ≤ T`.
- **Pose interpolation:** for the target pid, find the bracketing WorldUpdates `(t_a, t_b)`. Interpolate position linearly. **Slerp** the orientation (normalise and handle the `o_a ≈ −o_b` edge case). If the gap is > 3 × nominal tick, hold the pose and mark the frame "stall" in the overlay instead of interpolating across a lag spike.
- **Camera:** eye = position (the WorldUpdate position is already eye-ish in pyspades, so verify the offset with a known standing pose). Forward = o. World up = `(0,0,-1)` because **z is inverted**. Use FOV 90° (AoS default), and 1280×720 or 1920×1080.
- **Coordinate flip for GL:** map AoS `(x, y, z)` to GL `(x, -z, y)` or similar, and keep it in one function. Never sprinkle sign flips.
- **Fog:** the StateData/FogColour colour, with distance fog ending at about 128 blocks (the classic view distance).
- **Map updates:** keep a dirty-column set from `VXLMap`, and re-upload only dirty columns to the 3D texture (`texture.write(..., viewport=...)`) each frame.
- **FFmpeg pipe:** `ffmpeg -f rawvideo -pix_fmt rgb24 -s WxH -r FPS -i - -c:v <enc> ... -pix_fmt yuv420p out.mp4`, built by `headless/ffmpeg_writer.py`: `--codec auto` picks the first GPU H.264 encoder that opens (NVENC, Quick Sync, AMF), else libx264; `vp9`/`av1` write WebM. `--crf` is on the x264 scale and mapped per codec. Write `frame.tobytes()` to `proc.stdin`, flipping GL frames vertically first. `ffmpeg` is installed locally (winget Gyan.FFmpeg 8.1).

## Pipeline A essentials

1. Port `aos_replay/playback.py` to Python 3 (`data[0]` not `ord`, bytes packing, `'<'` formats).
2. Add `--player <name|pid>`. Resolve the name from ExistingPlayer/CreatePlayer, then after spawn send the client into first-person follow of that pid (spectator follow keys, or a CreatePlayer trick per client: document which works for ZeroSpades).
3. `--start` fast-forward: drop **chat (17)** while seeking (OpenSpades crashes on chat floods), and coalesce WorldUpdates to the last one per seek window.
4. `--end`: disconnect the peer at `end`, so the client returns to the menu and the capture script stops.
5. Run under `Xvfb :99 -screen 0 1920x1080x24`, launch the client with `aos://16777343:<port>`, and capture with `ffmpeg -f x11grab -video_size 1920x1080 -framerate 60 -i :99 ...`. Trim the startup frames by detecting the first non-menu frame or by using `--start` timing.

## Pipeline B essentials

- **GPU (ModernGL):** upload `solid|color` as an `R32UI` 3D texture (512×512×64). A fullscreen-triangle fragment shader does Amanatides–Woo DDA from the camera through the volume (≤ 256 steps), with face-normal shading × the VXL colour and fog. Players are drawn as boxes in a second pass using the depth from the raymarch (write `gl_FragDepth`). Use `moderngl.create_standalone_context(backend="egl")` on headless Linux, and the default context on Windows.
- **CPU fallback (Numba):** `@njit(parallel=True)` per-pixel DDA over the numpy arrays. Expect about 2–10 FPS at 720p. That's fine for short clips.
- Overlays are drawn in numpy/PIL after the readback: nameplates, ESP boxes, the aim ray to the nearest enemy, a live ω sparkline, an "OCCLUDED" tag, and a tick-stall banner.

## 2D/3D visualization (`aos_viz`)

- **Minimap base:** top-down heightmap, using the first solid z per column, shaded by the VXL top colour (that is what `aos://` map previews look like). Cache it per map epoch and refresh dirty columns.
- **Animated minimap:** matplotlib or PIL frames → ffmpeg/GIF. Show team-coloured dots, trails (last N s), sightline wedges from o, intel icons from StateData/MoveObject/IntelPickup/Drop/Capture, kill markers, and block-edit flashes.
- **Heatmaps:** a 2D histogram on 512² followed by `scipy.ndimage.gaussian_filter(σ≈4)`. Types: occupancy, deaths, kills, long-range kills (> 60 blocks = sniper nests, plotting the killer location), and blocks destroyed/built per team. Use a perceptual colormap over the greyscale minimap. Follow the `dataviz` skill for palette and legends.
- **3D time-lapse:** render the map from a fixed orbit camera every N seconds of game time with Pipeline B's renderer (no players). Highlight newly built voxels (team tint) and destroyed ones (ghost red for a few frames).

## Correctness checks

- Render frame 0 of the observer demo from the recorder's spawn. The horizon must be level and the sky up (inverted z handled).
- A pose-interpolation unit test: slerp the midpoint of two known vectors.
- Golden-image test at tiny resolution (64×36) with a tolerance, regenerated only on purpose.
