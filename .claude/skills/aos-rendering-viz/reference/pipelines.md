# Pipeline skeletons

## Pipeline B: frame loop

```python
def render_pov(demo: Demo, pid: int, t0: float, t1: float, fps: int, out: Path,
               size=(1280, 720), overlay: OverlayOpts | None = None) -> None:
    ws = WorldState()                      # from aos_demo
    cursor = ws.fast_forward(demo, t0)     # apply records with t < t0 (no rendering)
    track = PoseTrack.from_demo(demo, pid) # sorted (t, pos, ori) arrays for interpolation
    renderer = GLVoxelRenderer(size)       # or NumbaRenderer
    renderer.upload_map(ws.map)
    with FFmpegWriter(out, size, fps) as ff:
        for k in range(int((t1 - t0) * fps)):
            T = t0 + k / fps
            cursor = ws.advance(demo, cursor, T)          # applies block edits, roster, etc.
            renderer.update_columns(ws.map.pop_dirty())
            pose = track.sample(T)                          # lerp pos, slerp ori, stall flag
            img = renderer.draw(pose, ws.visible_players(T, exclude=pid), fog=ws.fog)
            if overlay: img = draw_overlay(img, ws, pose, overlay)
            ff.write(img)
```

## DDA fragment shader (outline)

```glsl
uniform usampler3D vox;     // r = 0 air, else 0x01RRGGBB
uniform vec3 eye; uniform mat3 basis; uniform float tanHalfFov, aspect;
uniform vec3 fogColor; uniform float fogEnd;
// ray dir in AoS space; z inverted, so "up" = -z
vec3 dir = normalize(basis * vec3(uv.x * tanHalfFov * aspect, uv.y * tanHalfFov, 1.0));
ivec3 cell = ivec3(floor(eye)); vec3 tDelta = abs(1.0 / dir);
ivec3 stp = ivec3(sign(dir));
vec3 tMax = (vec3(cell) + max(vec3(stp), 0.0) - eye) / dir;
for (int i = 0; i < 384; ++i) {
    // pick axis of min tMax, advance, record face normal
    // out of bounds in x/y -> sky; z>63 -> water colour; z<0 -> sky
    uint v = texelFetch(vox, cell, 0).r;
    if (v != 0u) { /* shade by normal, apply fog by distance, write depth */ break; }
}
```

## FFmpeg writer

The real implementation is `demo-to-mp4/aos_render/headless/ffmpeg_writer.py`. Shape of the command:

```
ffmpeg -f rawvideo -pix_fmt rgb24 -s WxH -r FPS -i - -c:v <encoder> <quality flags> -pix_fmt yuv420p [-movflags +faststart] out
```

| `--codec` | Encoder | Quality flags (x264 CRF `q`) |
|---|---|---|
| `auto` | first of nvenc → qsv → amf whose 0.1 s probe encode succeeds, else x264 | |
| `x264` | libx264 | `-preset P -crf q` |
| `nvenc` | h264_nvenc | `-preset p5 -rc vbr -cq q -b:v 0` |
| `qsv` | h264_qsv | `-global_quality q` |
| `amf` | h264_amf | `-rc cqp -qp_i q -qp_p q` |
| `vp9` | libvpx-vp9 (WebM) | `-crf q+11 -b:v 0 -row-mt 1 -deadline good -cpu-used 4` |
| `av1` | libsvtav1 (WebM) | `-crf q+12 -preset 8` |

## Pipeline A: process topology (Linux/WSL)

```
Xvfb :99 ──┐
           ├── zerospades (DISPLAY=:99) ──ENet──> playback3.py --player NAME --start S --end E (port 32888)
ffmpeg x11grab :99 ──> out.mp4
orchestrator: start Xvfb → playback3 → client(aos://16777343:32888) → ffmpeg; stop all when playback3 disconnects the peer
```
Note: Windows has no Xvfb. Run Pipeline A in WSL2 or Docker. Pipeline B runs natively on Windows (this machine has an NVIDIA GPU + CUDA).

## Minimap frame (matplotlib, Agg)

- A fixed 512×512 extent with `origin="upper"` so y grows down like the map. Draw the heightmap once and reuse it with `set_data` for the dynamic artists.
- Render to an RGB array via `fig.canvas.buffer_rgba()` and pipe it to the same FFmpegWriter. For GIFs, encode with `ffmpeg -vf palettegen/paletteuse`.
