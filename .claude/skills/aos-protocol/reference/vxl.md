# VXL v1 map format

512 × 512 columns × 64 levels. The uncompressed size is variable (a sample map inflated to 2,499,316 B). On the wire it is a single zlib stream (header `78 5e` in the samples) split across MapChunk (19) packets of 8192 payload bytes.

## Column order

Columns are stored with **x fastest**: `(0,0), (1,0) … (511,0), (0,1) …`, i.e. `for y in range(512): for x in range(512)`.

## Span layout

Each column is one or more spans. A span is a 4-byte header `N, S, E, A` followed by 4-byte **B, G, R, A** colour records (A is a shading byte. Keep it when round-tripping, and treat it as `0x7F`-ish when generating).

- `N`: span length in 4-byte units, **including the header**. `N = 0` marks the last span of the column.
- `S`: top of the top-coloured run. `E`: bottom of the top-coloured run (inclusive). `K = E - S + 1`.
- `A`: air start for *this* span (ignored on the first span, where 0 is implied). It is meaningful as `M` for the previous span.
- Colours: the K top colours come first, then the Z bottom colours.
  - Non-final span: `Z = (N - 1) - K`.
  - Final span (`N = 0`): `Z = 0`, and the span length is `4 * (K + 1)` bytes.
- `M` = next span's `A`, or 64 on the final span.

| Run | z from | z to (incl) | length |
|---|---|---|---|
| Air | A | S-1 | S-A |
| Top coloured | S | E | K |
| Interior solid (no colour stored) | E+1 | M-Z-1 | M-Z-E-1 |
| Bottom coloured | M-Z | M-1 | Z |

The final span's interior solid runs from `E+1` to `63`.

## Decoder (reference; verified to consume the sample stream exactly)

```python
def decode_vxl(raw: bytes) -> tuple[np.ndarray, np.ndarray]:
    solid = np.ones((512, 512, 64), dtype=bool)          # default solid
    color = np.zeros((512, 512, 64), dtype=np.uint32)    # 0x00RRGGBB after conversion
    i = 0
    for y in range(512):
        for x in range(512):
            z = 0
            while True:
                n, s, e, a = raw[i], raw[i+1], raw[i+2], raw[i+3]
                k = e - s + 1
                solid[x, y, z:s] = False                  # air [z, s)
                for j in range(k):                        # top colours
                    b, g, r, _ = raw[i+4+4*j : i+8+4*j]
                    color[x, y, s+j] = (r << 16) | (g << 8) | b
                if n == 0:
                    i += 4 * (k + 1)
                    break
                zb = (n - 1) - k
                i += 4 * n
                m = raw[i+3]                              # next span's A
                for j in range(zb):                       # bottom colours
                    off = i - 4 * zb + 4 * j
                    b, g, r, _ = raw[off:off+4]
                    color[x, y, m - zb + j] = (r << 16) | (g << 8) | b
                z = m
    return solid, color
```
This is pure Python and takes seconds. Production code should use a Numba `@njit` version of the same loop.
Validation: after decoding, `i == len(raw)` and the column count is 262,144.

## Encoder rules (for trim re-bake)

1. A voxel is **surface** if it is solid and any of its 6 neighbours is air. Out-of-bounds counts as solid horizontally, and `z<0` counts as air. Only surface voxels store colour. Interior colour is lost by design.
2. Per column, walk `z = 0..63`, emitting alternating (air, top-colour run, interior, bottom-colour run) spans.
3. The last span has `N = 0` and holds only its top run. Everything below it is implicitly solid to 63.
4. `z = 63` must always be solid (water).
5. Compress with `zlib.compress(data, 9)` and split into ≤8192-byte MapChunks. Write MapStart with `len(raw)` (0.76 also needs the crc32 of the **compressed** data per pyspades, so check `pyspades/vxl` before shipping 0.76 support).

Round-trip test: `encode(decode(raw))` must decode to identical `solid` and identical colours **on surface voxels**. Byte equality with the original isn't guaranteed: hidden colours and span splitting may differ.

## Mutation helpers

- `set_block(x,y,z,bgr)`, `remove_block(x,y,z)`: bounds-check, refuse `z >= 62` removals, and update a dirty-column set so re-encoding and GPU texture uploads stay incremental.
- `cube_line(x1,y1,z1,x2,y2,z2)`: port of pyspades `world_c.cpp::cube_line` (Voxlap fixed-point walk: ties step z, then y over x; stops at the endpoint, after 64 cells, or when the next step leaves the map). It is **not** a plain DDA: a generic 3D line differs on ties and on long lines.
- Floating-block removal after destructive edits: 6-connected flood fill from the edited neighbours toward `z = 62`. Unreached solids are dropped.
