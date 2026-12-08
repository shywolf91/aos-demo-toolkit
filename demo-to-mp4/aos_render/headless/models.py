"""Placing KV6 models in the world the way the AoS/OpenSpades client does.

All matrices map model-voxel coordinates -> AoS world coordinates (z down).
Body layout follows OpenSpades' ``Player::AddToSceneThirdPersonView``:
origin = eye + (0.9 standing | 0.45 crouched) + 0.3, models scaled by 0.1 and
mirrored in x/y, yaw = atan2(fy, fx) + pi/2, head/arms pitched about local x.
Measured check against real demos: standing feet = eye + 2.25, crouched 1.35.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .kv6 import KV6, load_kv6

MODEL_FILES = {
    "head": "playerhead", "torso": "playertorso", "torsoc": "playertorsoc",
    "arms": "playerarms", "leg": "playerleg", "legc": "playerlegc", "dead": "playerdead",
    "semi": "semi", "smg": "smg", "shotgun": "shotgun", "spade": "spade",
    "block": "block", "grenade": "grenade", "intel": "intel", "cp": "cp",
}
WEAPON_MODEL = {0: "semi", 1: "smg", 2: "shotgun"}


@dataclass(slots=True)
class Instance:
    model: str
    m: np.ndarray        # 4x4 model-voxel -> world
    tint: int            # 0xRRGGBB: team colour (black voxels) or block colour


# ---------------------------------------------------------------- matrices
def T(x: float, y: float, z: float) -> np.ndarray:
    m = np.eye(4)
    m[:3, 3] = (x, y, z)
    return m


def S(x: float, y: float | None = None, z: float | None = None) -> np.ndarray:
    return np.diag([x, x if y is None else y, x if z is None else z, 1.0])


def RZ(a: float) -> np.ndarray:
    c, s = math.cos(a), math.sin(a)
    m = np.eye(4)
    m[0, 0], m[0, 1], m[1, 0], m[1, 1] = c, -s, s, c
    return m


def RX(a: float) -> np.ndarray:
    c, s = math.cos(a), math.sin(a)
    m = np.eye(4)
    m[1, 1], m[1, 2], m[2, 1], m[2, 2] = c, -s, s, c
    return m


class ModelSet:
    def __init__(self, models: dict[str, KV6]) -> None:
        self.models = models
        # pack along x with a 1-voxel gap
        xs = sum(m.size[0] + 1 for m in models.values())
        ys = max(m.size[1] for m in models.values())
        zs = max(m.size[2] for m in models.values())
        atlas = np.zeros((zs, ys, xs), dtype=np.uint32)
        self.offset: dict[str, int] = {}
        x = 0
        for name, m in models.items():
            sx, sy, sz = m.size
            atlas[:sz, :sy, x:x + sx] = m.grid
            self.offset[name] = x
            x += sx + 1
        self.atlas = atlas
        self.atlas_size = (xs, ys, zs)

    @classmethod
    def load(cls, directory: str | Path) -> ModelSet:
        d = Path(directory)
        models = {}
        for key, stem in MODEL_FILES.items():
            p = d / f"{stem}.kv6"
            if p.is_file():
                models[key] = load_kv6(p, tint_all=(key == "block"))
        for need in ("head", "torso", "arms", "leg"):
            if need not in models:
                raise FileNotFoundError(f"{d}: missing {MODEL_FILES[need]}.kv6")
        return cls(models)

    def piv(self, name: str) -> np.ndarray:
        px, py, pz = self.models[name].pivot
        return T(-px, -py, -pz)

    def has(self, name: str) -> bool:
        return name in self.models

    # ------------------------------------------------------------ players
    def player(self, eye, ori, team_rgb: int, block_rgb: int, crouch: bool, sprint: bool,
               weapon: int, tool: int, dead: bool, walk: float = 0.0, moving: float = 0.0
               ) -> list[Instance]:
        ex, ey, ez = (float(v) for v in eye)
        fx, fy, fz = (float(v) for v in ori)
        h = math.hypot(fx, fy)
        yaw = math.atan2(fy, fx) + math.pi / 2 if h > 1e-6 else 0.0
        pitch = -math.atan2(fz, h) if (h > 1e-6 or abs(fz) > 1e-6) else 0.0
        sc = S(0.1) @ S(-1, -1, 1)
        out: list[Instance] = []

        if dead:
            if self.has("dead"):
                feet = ez + 2.25
                m = T(ex, ey, feet - 0.25) @ RZ(yaw) @ sc @ self.piv("dead")
                out.append(Instance("dead", m, team_rgb))
            return out

        origin = (ex, ey, ez + (0.45 if crouch else 0.9) + 0.3)
        lower = T(*origin) @ RZ(yaw)
        swing = math.sin(walk) * 0.6 * moving
        if crouch and self.has("legc") and self.has("torsoc"):
            for side, sgn in ((-0.25, 1), (0.25, -1)):
                m = lower @ T(side, 0.2, -0.1) @ RX(sgn * swing) @ sc @ self.piv("legc")
                out.append(Instance("legc", m, team_rgb))
            torso = lower @ T(0, 0, -0.55)
            out.append(Instance("torsoc", torso @ sc @ self.piv("torsoc"), team_rgb))
            head = torso
            arms = torso
        else:
            for side, sgn in ((-0.25, 1), (0.25, -1)):
                m = lower @ T(side, 0, -0.1) @ RX(sgn * swing) @ sc @ self.piv("leg")
                out.append(Instance("leg", m, team_rgb))
            torso = lower @ T(0, 0, -1.0)
            out.append(Instance("torso", torso @ sc @ self.piv("torso"), team_rgb))
            head = torso
            arms = torso @ T(0, 0, 0.1)
        arm_pitch = pitch - (0.5 if sprint else 0.0)
        arms = arms @ RX(arm_pitch)
        out.append(Instance("arms", arms @ sc @ self.piv("arms"), team_rgb))
        out.append(Instance("head", head @ RX(pitch) @ sc @ self.piv("head"), team_rgb))

        held = self._held_model(weapon, tool)
        if held:
            name, s = held
            m = arms @ T(0.35, -1.0, 0.0) @ S(s) @ S(-1, -1, 1) @ self.piv(name)
            out.append(Instance(name, m, block_rgb if name == "block" else team_rgb))
        return out

    def _held_model(self, weapon: int, tool: int) -> tuple[str, float] | None:
        if tool == 0:
            name, s = "spade", 0.05
        elif tool == 1:
            name, s = "block", 0.05
        elif tool == 3:
            name, s = "grenade", 0.05
        else:
            name, s = WEAPON_MODEL.get(weapon, "semi"), 0.05
        return (name, s) if self.has(name) else None

    # -------------------------------------------------- first-person weapon
    def viewmodel(self, eye, fwd, right, up, weapon: int, tool: int, block_rgb: int, team_rgb: int,
                  kick: float = 0.0, bob: float = 0.0) -> list[Instance]:
        held = self._held_model(weapon, tool)
        if not held:
            return []
        name, _ = held
        f = np.asarray(fwd, dtype=np.float64)
        r = np.asarray(right, dtype=np.float64)
        u = np.asarray(up, dtype=np.float64)
        # camera basis: model local -y = forward, +x = right, -z = up (after mirror)
        basis = np.eye(4)
        basis[:3, 0] = r
        basis[:3, 1] = -f
        basis[:3, 2] = -u
        pos = (np.asarray(eye, dtype=np.float64) + f * (0.55 - 0.12 * kick)
               + r * 0.22 - u * (0.24 - 0.02 * math.sin(bob)))
        m = T(*pos) @ basis @ RX(0.25 * kick) @ S(0.025) @ S(-1, -1, 1) @ self.piv(name)
        return [Instance(name, m, block_rgb if name == "block" else team_rgb)]

    # ------------------------------------------------------- CTF objects
    def intel(self, pos, team_rgb: int) -> list[Instance]:
        if not self.has("intel"):
            return []
        x, y, z = (float(v) for v in pos)
        return [Instance("intel", T(x, y, z) @ S(0.1) @ self.piv("intel"), team_rgb)]

    def tent(self, pos, team_rgb: int) -> list[Instance]:
        if not self.has("cp"):
            return []
        x, y, z = (float(v) for v in pos)
        return [Instance("cp", T(x, y, z) @ S(0.3) @ self.piv("cp"), team_rgb)]
