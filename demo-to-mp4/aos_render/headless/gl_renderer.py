"""ModernGL voxel raymarcher (Pipeline B).

The map lives in an R32UI 3D texture of size 512x512x64 (texel = x, y, z):
0 = air, otherwise 0x01RRGGBB. A fullscreen triangle runs an Amanatides-Woo
DDA per pixel in AoS coordinates (z down), then tests player boxes.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

MAX_BOXES = 192

VERT = """
#version 330
in vec2 in_pos;
out vec2 uv;
void main() { uv = in_pos; gl_Position = vec4(in_pos, 0.0, 1.0); }
"""

FRAG = """
#version 330
uniform usampler3D vox;
uniform vec3 eye;
uniform vec3 fwd;
uniform vec3 right;
uniform vec3 up;
uniform float tanX;
uniform float tanY;
uniform vec3 fogColor;
uniform float fogEnd;
uniform int nbox;
uniform vec4 bmin[MAX_BOXES];
uniform vec4 bmax[MAX_BOXES];
uniform vec4 bcol[MAX_BOXES];
uniform float tint;     // 0 = normal, 1 = full red death tint
uniform usampler3D atlas;   // KV6 model atlas: 0 | flags<<24 | RGB
uniform sampler2D inst;     // RGBA32F, 6 texels per instance row
uniform int ngroup;
uniform vec4 gsph[MAX_GROUPS];   // bounding sphere xyz, r
uniform vec4 grng[MAX_GROUPS];   // first instance, count
uniform vec4 grect[MAX_GROUPS];  // conservative screen rect in uv (xmin, ymin, xmax, ymax)
uniform vec4 vmRect;
uniform int vmStart;             // first-person weapon instances (drawn on top)
uniform int vmCount;
uniform int reveal;              // 1 = show occluded players as ghosts (review aid)
in vec2 uv;
out vec4 frag;

const float SHADE_X = 0.86;
const float SHADE_Y = 0.74;
const float SHADE_TOP = 1.0;
const float SHADE_BOTTOM = 0.55;

float shade_for(int axis, float dirc) {
    if (axis == 2) return dirc > 0.0 ? SHADE_TOP : SHADE_BOTTOM;   // +z = going down = hit a top face
    return axis == 0 ? SHADE_X : SHADE_Y;
}

vec3 apply_fog(vec3 c, float t, vec3 dir) {
    float dh = t * length(dir.xy);
    float f = clamp(dh / fogEnd, 0.0, 1.0);
    f = f * f;
    return mix(c, fogColor, f);
}

const vec3 LIGHT = normalize(vec3(0.35, 0.55, -1.0));

void trace_inst(int i, vec3 dir, inout float tHit, inout vec3 colHit) {
    vec4 r0 = texelFetch(inst, ivec2(0, i), 0);
    vec4 r1 = texelFetch(inst, ivec2(1, i), 0);
    vec4 r2 = texelFetch(inst, ivec2(2, i), 0);
    vec4 r3 = texelFetch(inst, ivec2(3, i), 0);
    vec4 r4 = texelFetch(inst, ivec2(4, i), 0);
    vec3 o = vec3(dot(r0.xyz, eye) + r0.w, dot(r1.xyz, eye) + r1.w, dot(r2.xyz, eye) + r2.w);
    vec3 d = vec3(dot(r0.xyz, dir), dot(r1.xyz, dir), dot(r2.xyz, dir));
    vec3 sz = r3.yzw;
    vec3 inv = 1.0 / d;
    vec3 a0 = -o * inv, a1 = (sz - o) * inv;
    vec3 mn = min(a0, a1), mx = max(a0, a1);
    float tn = max(max(mn.x, mn.y), mn.z);
    float tf = min(min(mx.x, mx.y), mx.z);
    if (tn >= tf || tf < 0.02 || tn > tHit) return;
    int axis = (mn.x >= mn.y && mn.x >= mn.z) ? 0 : ((mn.y >= mn.z) ? 1 : 2);
    float t = max(tn, 0.02);
    vec3 p = o + d * (t + 1e-4);
    ivec3 isz = ivec3(sz);
    ivec3 cell = clamp(ivec3(floor(p)), ivec3(0), isz - 1);
    ivec3 stp = ivec3(sign(d));
    vec3 tDelta = abs(inv);
    vec3 tMax = (vec3(cell) + max(vec3(stp), 0.0) - o) * inv;
    int off = int(r3.x);
    int nsteps = isz.x + isz.y + isz.z + 2;
    for (int k = 0; k < nsteps; ++k) {
        if (t > tHit) return;
        uint v = texelFetch(atlas, ivec3(cell.x + off, cell.y, cell.z), 0).r;
        if (v != 0u) {
            vec3 c = vec3(float((v >> 16) & 255u), float((v >> 8) & 255u), float(v & 255u)) / 255.0;
            if ((v & 0x02000000u) != 0u) c = r4.rgb;
            else if ((v & 0x04000000u) != 0u) c = clamp(c * r4.rgb * 2.0, 0.0, 1.0);
            vec3 nm = vec3(0.0);
            nm[axis] = -float(stp[axis]);
            vec3 nw = normalize(nm.x * r0.xyz + nm.y * r1.xyz + nm.z * r2.xyz);
            float sh = 0.55 + 0.45 * max(dot(nw, -LIGHT), 0.0);
            tHit = t;
            colHit = c * sh;
            return;
        }
        if (tMax.x < tMax.y && tMax.x < tMax.z) { t = tMax.x; tMax.x += tDelta.x; cell.x += stp.x; axis = 0; }
        else if (tMax.y < tMax.z) { t = tMax.y; tMax.y += tDelta.y; cell.y += stp.y; axis = 1; }
        else { t = tMax.z; tMax.z += tDelta.z; cell.z += stp.z; axis = 2; }
        if (any(lessThan(cell, ivec3(0))) || any(greaterThanEqual(cell, isz))) return;
    }
}

void main() {
    vec3 dir = normalize(fwd + uv.x * tanX * right + uv.y * tanY * up);
    vec3 inv = 1.0 / dir;
    float hxy = max(length(dir.xy), 1e-4);
    float tFar = fogEnd / hxy;                    // fog fully opaque past here

    // --- voxel DDA ---------------------------------------------------------
    float tHit = 1e30;
    vec3 colHit = fogColor;
    // enter the volume [0,512]x[0,512]x[-inf? no: 0..64]
    vec3 lo = vec3(0.0, 0.0, 0.0), hi = vec3(512.0, 512.0, 64.0);
    vec3 t0s = (lo - eye) * inv, t1s = (hi - eye) * inv;
    vec3 tmin3 = min(t0s, t1s), tmax3 = max(t0s, t1s);
    float tEnter = max(max(tmin3.x, tmin3.y), max(tmin3.z, 0.0));
    float tExit = min(min(tmax3.x, tmax3.y), tmax3.z);
    if (tEnter < tExit && tEnter < tFar) {
        vec3 p = eye + dir * (tEnter + 1e-4);
        ivec3 cell = ivec3(floor(p));
        cell = clamp(cell, ivec3(0), ivec3(511, 511, 63));
        ivec3 stp = ivec3(sign(dir));
        vec3 tDelta = abs(inv);
        vec3 tMax = (vec3(cell) + max(vec3(stp), 0.0) - eye) * inv;
        int axis = 2;
        float t = tEnter;
        for (int i = 0; i < 640; ++i) {
            if (t > tFar) break;
            uint v = texelFetch(vox, cell, 0).r;
            if (v != 0u) {
                vec3 c = vec3(float((v >> 16) & 255u), float((v >> 8) & 255u), float(v & 255u)) / 255.0;
                float s = shade_for(axis, axis == 0 ? dir.x : (axis == 1 ? dir.y : dir.z));
                tHit = t;
                colHit = c * s;
                break;
            }
            if (tMax.x < tMax.y && tMax.x < tMax.z) {
                t = tMax.x; tMax.x += tDelta.x; cell.x += stp.x; axis = 0;
            } else if (tMax.y < tMax.z) {
                t = tMax.y; tMax.y += tDelta.y; cell.y += stp.y; axis = 1;
            } else {
                t = tMax.z; tMax.z += tDelta.z; cell.z += stp.z; axis = 2;
            }
            if (cell.x < 0 || cell.y < 0 || cell.x > 511 || cell.y > 511 || cell.z > 63) break;
            if (cell.z < 0) break;   // left through the sky ceiling
        }
    }

    // --- player boxes ------------------------------------------------------
    for (int b = 0; b < nbox; ++b) {
        vec3 a0 = (bmin[b].xyz - eye) * inv;
        vec3 a1 = (bmax[b].xyz - eye) * inv;
        vec3 mn = min(a0, a1), mx = max(a0, a1);
        float tn = max(max(mn.x, mn.y), mn.z);
        float tf = min(min(mx.x, mx.y), mx.z);
        if (tn < tf && tn > 0.05 && tn < tHit) {
            int ax = (mn.x >= mn.y && mn.x >= mn.z) ? 0 : ((mn.y >= mn.z) ? 1 : 2);
            float s = shade_for(ax, ax == 0 ? dir.x : (ax == 1 ? dir.y : dir.z));
            tHit = tn;
            colHit = bcol[b].rgb * s;
        }
    }

    // --- KV6 models (players, weapons, intel, tents) ----------------------
    float ghostT = 1e30;
    vec3 ghostCol = vec3(0.0);
    for (int g = 0; g < ngroup; ++g) {
        if (uv.x < grect[g].x || uv.y < grect[g].y || uv.x > grect[g].z || uv.y > grect[g].w) continue;
        vec3 oc = eye - gsph[g].xyz;
        float b = dot(oc, dir);
        float cc = dot(oc, oc) - gsph[g].w * gsph[g].w;
        float disc = b * b - cc;
        if (disc < 0.0) continue;
        float sq = sqrt(disc);
        if (-b + sq < 0.0) continue;
        bool ghostable = reveal == 1 && grng[g].z > 0.5;
        if (-b - sq > tHit && !ghostable) continue;
        int st = int(grng[g].x), cnt = int(grng[g].y);
        float tBefore = tHit;
        for (int i = st; i < st + cnt; ++i) trace_inst(i, dir, tHit, colHit);
        if (ghostable && tHit == tBefore) {
            float tg = 1e30; vec3 cg = vec3(0.0);
            for (int i = st; i < st + cnt; ++i) trace_inst(i, dir, tg, cg);
            if (tg < 1e29 && tg > tHit) { ghostT = min(ghostT, tg); ghostCol = grng[g].w > 0.5 ? vec3(1.0, 0.25, 0.2) : vec3(0.2, 0.9, 1.0); }
        }
    }

    vec3 c = tHit < 1e29 ? apply_fog(colHit, tHit, dir) : fogColor;
    if (ghostT < 1e29) c = mix(c, ghostCol, 0.55);

    // first-person weapon, always on top, no fog
    float tVm = 1e30;
    vec3 colVm = vec3(0.0);
    if (uv.x >= vmRect.x && uv.y >= vmRect.y && uv.x <= vmRect.z && uv.y <= vmRect.w)
        for (int i = vmStart; i < vmStart + vmCount; ++i) trace_inst(i, dir, tVm, colVm);
    if (tVm < 1e29) c = colVm;
    if (tint > 0.0) {
        float g = dot(c, vec3(0.299, 0.587, 0.114));
        c = mix(c, vec3(g * 0.9 + 0.1, g * 0.35, g * 0.35), tint);
    }
    frag = vec4(c, 1.0);
}
""".replace("MAX_BOXES", str(MAX_BOXES)).replace("MAX_GROUPS", str(128))

MAX_GROUPS = 128
MAX_INST = 2048


@dataclass(slots=True)
class Box:
    lo: tuple[float, float, float]
    hi: tuple[float, float, float]
    rgb: tuple[float, float, float]   # 0..1


def rgb01(c: int) -> tuple[float, float, float]:
    return (((c >> 16) & 255) / 255.0, ((c >> 8) & 255) / 255.0, (c & 255) / 255.0)


def pack_volume(solid: np.ndarray, color: np.ndarray) -> np.ndarray:
    """(512,512,64)[x,y,z] -> contiguous (64,512,512)[z,y,x] uint32 texels."""
    v = np.where(solid, (color & 0xFFFFFF) | 0x01000000, 0).astype(np.uint32)
    return np.ascontiguousarray(v.transpose(2, 1, 0))


class GLVoxelRenderer:
    def __init__(self, size: tuple[int, int], fov_x_deg: float = 90.0, fog_end: float = 128.0,
                 backend: str = "auto", threads: int | None = None, mesa_dll: str | None = None) -> None:
        from .backend import create_context

        self.w, self.h = size
        self.ctx, self.backend = create_context(backend, threads, mesa_dll)
        self.prog = self.ctx.program(vertex_shader=VERT, fragment_shader=FRAG)
        tri = np.array([-1, -1, 3, -1, -1, 3], dtype="f4")
        self.vbo = self.ctx.buffer(tri.tobytes())
        self.vao = self.ctx.vertex_array(self.prog, [(self.vbo, "2f", "in_pos")])
        self.fbo = self.ctx.simple_framebuffer((self.w, self.h), components=3)
        self.tex = None
        tan_x = np.tan(np.radians(fov_x_deg) / 2)
        self.tan_x = float(tan_x)
        self.tan_y = float(tan_x * self.h / self.w)
        self.prog["tanX"].value = float(tan_x)
        self.prog["tanY"].value = float(tan_x * self.h / self.w)
        self.prog["fogEnd"].value = float(fog_end)
        self.fog_end = float(fog_end)
        self._map = None
        self.models = None
        self.atlas_tex = None
        self.inst_tex = None
        self.prog["ngroup"].value = 0
        self.prog["reveal"].value = 0
        self.prog["atlas"].value = 1
        self.prog["inst"].value = 2
        self.prog["vmCount"].value = 0
        self.prog["vmStart"].value = 0

    def set_reveal(self, on: bool) -> None:
        self.prog["reveal"].value = 1 if on else 0

    def load_models(self, models) -> None:
        """``models``: a ``ModelSet``. Enables KV6 player rendering."""
        import moderngl
        self.models = models
        xs, ys, zs = models.atlas_size
        self.atlas_tex = self.ctx.texture3d((xs, ys, zs), 1, models.atlas.tobytes(), dtype="u4")
        self.atlas_tex.filter = (moderngl.NEAREST, moderngl.NEAREST)
        self.inst_tex = self.ctx.texture((6, MAX_INST), 4, dtype="f4")
        self.inst_tex.filter = (moderngl.NEAREST, moderngl.NEAREST)

    def _sphere_rect(self, center, radius: float, eye, f, r, u):
        """Conservative uv rect of a sphere, or None if it cannot be on screen
        (behind the camera, outside the view, or past the fog)."""
        v = np.asarray(center, dtype=np.float64) - eye
        if np.hypot(v[0], v[1]) - radius > self.fog_end:
            return None
        d = float(v @ f)
        if d < -radius:
            return None
        if d <= radius * 1.05:                 # camera inside / touching the sphere
            return (-1.0, -1.0, 1.0, 1.0)
        dn = d - radius                         # nearest depth: largest projection
        cx = float(v @ r) / (d * self.tan_x)
        cy = float(v @ u) / (d * self.tan_y)
        hx = radius / (dn * self.tan_x) * 1.1
        hy = radius / (dn * self.tan_y) * 1.1
        rect = (cx - hx, cy - hy, cx + hx, cy + hy)
        if rect[2] < -1 or rect[0] > 1 or rect[3] < -1 or rect[1] > 1:
            return None
        return rect

    def _instance_rect(self, ins, eye, f, r, u):
        sx, sy, sz = self.models.models[ins.model].size
        xs, ys = [], []
        for cx in (0, sx):
            for cy in (0, sy):
                for cz in (0, sz):
                    v = (ins.m @ np.array([cx, cy, cz, 1.0]))[:3] - eye
                    d = float(v @ f)
                    if d < 0.02:
                        return (-1.0, -1.0, 1.0, 1.0)
                    xs.append(float(v @ r) / (d * self.tan_x))
                    ys.append(float(v @ u) / (d * self.tan_y))
        return (min(xs) - 0.02, min(ys) - 0.02, max(xs) + 0.02, max(ys) + 0.02)

    def _upload_instances(self, groups, viewmodel, eye, f, r, u) -> None:
        """groups: list of (center xyz, radius, [Instance][, kind]); viewmodel: [Instance].
        Groups that cannot be on screen are dropped here, so the per-pixel loop stays short
        (matters most for the CPU rasterizer)."""
        rows = []
        gs, gr, grc = [], [], []
        eye = np.asarray(eye, dtype=np.float64)
        for grp in groups:
            center, radius, insts = grp[0], grp[1], grp[2]
            kind = grp[3] if len(grp) > 3 else 0
            if len(gs) >= MAX_GROUPS or len(rows) + len(insts) > MAX_INST - 8:
                break
            rect = self._sphere_rect(center, float(radius), eye, f, r, u)
            if rect is None:
                continue
            grc.append(rect)
            gs.append((float(center[0]), float(center[1]), float(center[2]), float(radius)))
            gr.append((float(len(rows)), float(len(insts)), 1.0 if kind else 0.0, 1.0 if kind == 2 else 0.0))
            rows.extend(insts)
        vm_start = len(rows)
        rows.extend(viewmodel[:8])
        data = np.zeros((MAX_INST, 6, 4), dtype=np.float32)
        ms = self.models
        for i, ins in enumerate(rows):
            inv = np.linalg.inv(ins.m)
            data[i, 0:3] = inv[:3]
            sx, sy, sz = ms.models[ins.model].size
            data[i, 3] = (ms.offset[ins.model], sx, sy, sz)
            data[i, 4, :3] = rgb01(ins.tint)
        n = max(len(rows), 1)
        self.inst_tex.write(data[:n].tobytes(), viewport=(0, 0, 6, n))
        p = self.prog
        p["ngroup"].value = len(gs)
        if gs:
            pad = [(0.0, 0.0, 0.0, 0.0)] * (MAX_GROUPS - len(gs))
            p["gsph"].value = gs + pad
            p["grng"].value = gr + pad
            p["grect"].value = grc + pad
        p["vmStart"].value = vm_start
        p["vmCount"].value = len(rows) - vm_start
        vmr = [self._instance_rect(ins, eye, f, r, u) for ins in rows[vm_start:]]
        if vmr:
            p["vmRect"].value = (min(a[0] for a in vmr), min(a[1] for a in vmr),
                                 max(a[2] for a in vmr), max(a[3] for a in vmr))

    # ---------------------------------------------------------------- map
    def upload_map(self, vmap) -> None:
        data = pack_volume(vmap.solid, vmap.color)
        if self.tex is None:
            self.tex = self.ctx.texture3d((512, 512, 64), 1, data.tobytes(), dtype="u4")
            import moderngl
            self.tex.filter = (moderngl.NEAREST, moderngl.NEAREST)
            self.tex.repeat_x = self.tex.repeat_y = self.tex.repeat_z = False
        else:
            self.tex.write(data.tobytes())
        self._map = vmap

    def update_columns(self, cols: set[tuple[int, int]]) -> None:
        if not cols or self._map is None:
            return
        m = self._map
        if len(cols) > 4096:
            self.upload_map(m)
            return
        for (x, y) in cols:
            col = np.where(m.solid[x, y], (m.color[x, y] & 0xFFFFFF) | 0x01000000, 0).astype(np.uint32)
            self.tex.write(col.tobytes(), viewport=(x, y, 0, 1, 1, 64))

    # ---------------------------------------------------------------- draw
    def draw(self, eye: np.ndarray, fwd: np.ndarray, boxes: list[Box], fog: int, tint: float = 0.0,
             groups=None, viewmodel=None) -> np.ndarray:
        f, r, u = camera_basis(fwd)
        p = self.prog
        if self.models is not None:
            self._upload_instances(groups or [], viewmodel or [], eye, f, r, u)
            self.atlas_tex.use(1)
            self.inst_tex.use(2)
            p["atlas"].value = 1
            p["inst"].value = 2
        p["eye"].value = tuple(float(v) for v in eye)
        p["fwd"].value = tuple(float(v) for v in f)
        p["right"].value = tuple(float(v) for v in r)
        p["up"].value = tuple(float(v) for v in u)
        p["fogColor"].value = rgb01(fog)
        p["tint"].value = float(tint)
        boxes = boxes[:MAX_BOXES]
        p["nbox"].value = len(boxes)
        if boxes:
            pad = [(0.0, 0.0, 0.0, 0.0)] * (MAX_BOXES - len(boxes))
            p["bmin"].value = [(*b.lo, 0.0) for b in boxes] + pad
            p["bmax"].value = [(*b.hi, 0.0) for b in boxes] + pad
            p["bcol"].value = [(*b.rgb, 1.0) for b in boxes] + pad
        self.fbo.use()
        self.tex.use(0)
        p["vox"].value = 0
        self.vao.render()
        img = np.frombuffer(self.fbo.read(components=3, alignment=1), dtype=np.uint8)
        return img.reshape(self.h, self.w, 3)[::-1]

    def release(self) -> None:
        self.ctx.release()


def camera_basis(fwd) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """forward, right, up for an AoS forward vector (world up is -z)."""
    f = np.asarray(fwd, dtype=np.float64)
    n = np.linalg.norm(f)
    f = f / n if n > 1e-9 else np.array([1.0, 0.0, 0.0])
    r = np.cross(f, np.array([0.0, 0.0, -1.0]))
    if np.linalg.norm(r) < 1e-6:                      # looking straight up/down
        r = np.array([0.0, 1.0, 0.0])
    r /= np.linalg.norm(r)
    return f, r, np.cross(r, f)


def player_boxes(pos: np.ndarray, ori: np.ndarray, team_rgb: int, crouch: bool, dead: bool) -> list[Box]:
    """Simple 3-box humanoid. pos = eye; standing eye is 2.25 above the feet
    (1.35 crouched), measured from sample demos."""
    x, y, z = (float(v) for v in pos)
    feet = z + (1.35 if crouch else 2.25)
    team = rgb01(team_rgb)
    dark = tuple(c * 0.55 for c in team)
    skin = (0.86, 0.72, 0.55)
    if dead:  # corpse lying on the ground
        return [Box((x - 0.9, y - 0.4, feet - 0.4), (x + 0.9, y + 0.4, feet), dark)]
    hw = 0.3
    torso_top = z + 0.3
    legs_top = torso_top + (0.6 if crouch else 0.95)
    boxes = [
        Box((x - 0.25, y - 0.25, z - 0.3), (x + 0.25, y + 0.25, z + 0.3), skin),
        Box((x - hw, y - hw, torso_top), (x + hw, y + hw, legs_top), team),
        Box((x - 0.25, y - 0.25, legs_top), (x + 0.25, y + 0.25, feet), dark),
    ]
    # a small "gun" box pointing along the horizontal facing, so direction reads
    o = np.asarray(ori, dtype=np.float64)
    h = np.hypot(o[0], o[1])
    if h > 1e-3:
        gx, gy = o[0] / h, o[1] / h
        cx, cy, cz = x + gx * 0.55, y + gy * 0.55, torso_top + 0.25
        boxes.append(Box((cx - 0.12, cy - 0.12, cz - 0.08), (cx + 0.12, cy + 0.12, cz + 0.08), (0.15, 0.15, 0.15)))
    return boxes
