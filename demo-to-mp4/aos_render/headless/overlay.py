"""HUD drawn over rendered frames with Pillow."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(slots=True)
class EspTarget:
    rect: tuple[float, float, float, float]   # x0, y0, x1, y1 in pixels
    name: str
    rgb: tuple[int, int, int]
    visible: bool          # clear line of sight from the POV eye
    dist: float


@dataclass(slots=True)
class HudInfo:
    t: float
    t_rel: float
    name: str
    pid: int
    team_name: str
    team_rgb: int
    weapon: str
    tool: str
    kills: int
    status: str          # "" | "DEAD" | "waiting for spawn"
    respawn_in: float
    stalled: bool
    feed: list[tuple[str, str]]   # (kind, text), newest last
    firing: bool = False
    reveal: bool = False
    esp: list | None = None
    # from the server recorder's sidecar (None = unknown, panel hidden)
    hp: int | None = None
    clip: int | None = None
    reserve: int | None = None
    blocks: int | None = None
    grenades: int | None = None
    # recent damage: (age 0..1, screen angle in degrees from straight ahead, or None)
    damage: list | None = None


class Hud:
    def __init__(self, size: tuple[int, int]) -> None:
        from PIL import ImageFont  # lazy

        self.w, self.h = size
        scale = self.h / 720
        self.font = _font(ImageFont, int(18 * scale))
        self.big = _font(ImageFont, int(44 * scale))
        self.small = _font(ImageFont, int(15 * scale))
        self.scale = scale

    def _draw_esp(self, d, e: EspTarget) -> None:
        s = self.scale
        x0, y0, x1, y1 = e.rect
        # keep tiny far-away boxes readable
        minw = 6 * s
        if x1 - x0 < minw:
            cx = (x0 + x1) / 2
            x0, x1 = cx - minw / 2, cx + minw / 2
        col = (*e.rgb, 255)
        w = max(2, int(2 * s))
        if e.visible:
            d.rectangle((x0 - 1, y0 - 1, x1 + 1, y1 + 1), outline=(0, 0, 0, 160), width=w + 2)
            d.rectangle((x0, y0, x1, y1), outline=col, width=w)
        else:
            _dashed_rect(d, x0, y0, x1, y1, (0, 0, 0, 160), w + 2, dash=int(5 * s) or 5)
            _dashed_rect(d, x0, y0, x1, y1, col, w, dash=int(5 * s) or 5)
        label = e.name
        tw = d.textlength(label, font=self.small)
        _shadow_text(d, ((x0 + x1) / 2 - tw / 2, y0 - int(18 * s)), label, self.small, e.rgb)
        sub = f"{e.dist:.0f}m" + ("" if e.visible else " hidden")
        tw = d.textlength(sub, font=self.small)
        _shadow_text(d, ((x0 + x1) / 2 - tw / 2, y1 + int(3 * s)), sub, self.small, (230, 230, 230))

    def _draw_status(self, d, info: HudInfo) -> None:
        """Bottom-right panel: HP, ammo, blocks, grenades (as the player saw them)."""
        s = self.scale
        hp = max(0, info.hp)
        hp_col = (255, 80, 70) if hp <= 25 else (255, 210, 90) if hp <= 50 else (235, 235, 235)
        right = self.w - int(16 * s)
        y = self.h - int(62 * s)
        text = f"{hp}"
        tw = d.textlength(text, font=self.big)
        _shadow_text(d, (right - tw, y - int(10 * s)), text, self.big, hp_col)
        label = "HP"
        lw = d.textlength(label, font=self.small)
        _shadow_text(d, (right - tw - lw - int(8 * s), y + int(14 * s)), label, self.small, hp_col)
        # health bar
        bar_w, bar_h = int(150 * s), max(4, int(6 * s))
        x0 = right - bar_w
        yb = self.h - int(14 * s) - bar_h
        d.rectangle((x0, yb, right, yb + bar_h), fill=(0, 0, 0, 150))
        d.rectangle((x0, yb, x0 + int(bar_w * min(hp, 100) / 100), yb + bar_h), fill=(*hp_col, 230))

        parts = []
        if info.clip is not None:
            parts.append(f"ammo {max(0, info.clip)}" + (f" / {info.reserve}" if info.reserve is not None else ""))
        if info.blocks is not None:
            parts.append(f"blocks {max(0, info.blocks)}")
        if info.grenades is not None:
            parts.append(f"nades {max(0, info.grenades)}")
        if parts:
            text = "   ".join(parts)
            tw = d.textlength(text, font=self.font)
            low = info.clip is not None and info.clip <= 0
            _shadow_text(d, (right - tw, y - int(36 * s)), text, self.font,
                         (255, 120, 90) if low else (230, 230, 230))

    def _draw_damage(self, d, damage: list) -> None:
        """Red screen edge and a direction marker around the crosshair."""
        import math
        s = self.scale
        cx, cy = self.w / 2, self.h / 2
        strength = max(1.0 - age for age, _ in damage)
        edge = int(26 * s)
        a = int(120 * strength)
        for box in ((0, 0, self.w, edge), (0, self.h - edge, self.w, self.h),
                    (0, 0, edge, self.h), (self.w - edge, 0, self.w, self.h)):
            d.rectangle(box, fill=(200, 0, 0, a))
        rad = int(95 * s)
        for age, ang in damage:
            if ang is None:
                continue
            alpha = int(230 * (1.0 - age))
            th = math.radians(ang)           # 0 = ahead (up on screen), clockwise
            ux, uy = math.sin(th), -math.cos(th)
            px, py = -uy, ux
            tip = (cx + ux * (rad + 16 * s), cy + uy * (rad + 16 * s))
            b1 = (cx + ux * rad + px * 11 * s, cy + uy * rad + py * 11 * s)
            b2 = (cx + ux * rad - px * 11 * s, cy + uy * rad - py * 11 * s)
            d.polygon((tip, b1, b2), fill=(255, 40, 30, alpha), outline=(0, 0, 0, alpha // 2))

    def draw(self, frame: np.ndarray, info: HudInfo) -> np.ndarray:
        from PIL import Image, ImageDraw

        im = Image.fromarray(frame)
        d = ImageDraw.Draw(im, "RGBA")
        s = self.scale
        cx, cy = self.w // 2, self.h // 2

        if info.esp:
            # far first so near boxes draw on top
            for e in sorted(info.esp, key=lambda e: -e.dist):
                self._draw_esp(d, e)

        # crosshair
        if not info.status:
            L, g = int(9 * s), int(3 * s)
            for (x0, y0, x1, y1) in ((cx - L, cy, cx - g, cy), (cx + g, cy, cx + L, cy),
                                      (cx, cy - L, cx, cy - g), (cx, cy + g, cx, cy + L)):
                d.line((x0, y0, x1, y1), fill=(0, 0, 0, 200), width=max(3, int(3 * s)))
                d.line((x0, y0, x1, y1), fill=(255, 255, 255, 255), width=max(1, int(1 * s)))

        # top-left: who and when
        r, g_, b = (((info.team_rgb >> sh) & 255) // 2 + 128 for sh in (16, 8, 0))  # lighten for legibility
        lines = [
            (f"{info.name}  (id {info.pid})", (r, g_, b)),
            (f"{info.team_name}  |  {info.weapon}  |  {info.tool}  |  kills {info.kills}", (235, 235, 235)),
            (f"demo t={info.t:8.2f}s   clip {_hms(info.t_rel)}", (200, 200, 200)),
        ]
        y = int(10 * s)
        for text, col in lines:
            _shadow_text(d, (int(12 * s), y), text, self.font, col)
            y += int(23 * s)
        if info.reveal:
            _shadow_text(d, (int(12 * s), y + int(23 * s)), "REVIEW MODE: players shown through walls (red = enemy, cyan = team)",
                         self.small, (255, 200, 120))
        if info.firing:
            _shadow_text(d, (cx + int(16 * s), cy + int(14 * s)), "FIRE", self.small, (255, 90, 60))
        if info.stalled:
            _shadow_text(d, (int(12 * s), y), "NETWORK STALL (no updates)", self.font, (255, 200, 60))

        # kill feed (top-right) and chat (bottom-left)
        kills = [t for k, t in info.feed if k == "kill"][-5:]
        y = int(10 * s)
        for text in kills:
            tw = d.textlength(text, font=self.small)
            _shadow_text(d, (self.w - int(12 * s) - tw, y), text, self.small, (255, 235, 235))
            y += int(20 * s)
        chats = [t for k, t in info.feed if k == "chat"][-6:]
        y = self.h - int(14 * s) - len(chats) * int(20 * s)
        for text in chats:
            _shadow_text(d, (int(12 * s), y), text[:120], self.small, (230, 230, 255))
            y += int(20 * s)

        if info.hp is not None:
            self._draw_status(d, info)
        if info.damage:
            self._draw_damage(d, info.damage)

        if info.status:
            msg = info.status
            tw = d.textlength(msg, font=self.big)
            col = (255, 70, 70) if msg == "DEAD" else (240, 240, 240)
            _shadow_text(d, (cx - tw / 2, cy - int(60 * s)), msg, self.big, col)
            if info.respawn_in > 0:
                sub = f"respawn in {info.respawn_in:0.0f}s"
                tw = d.textlength(sub, font=self.font)
                _shadow_text(d, (cx - tw / 2, cy), sub, self.font, (240, 240, 240))
        return np.asarray(im)


def _dashed_rect(d, x0, y0, x1, y1, fill, width, dash=6) -> None:
    for (ax, ay, bx, by) in ((x0, y0, x1, y0), (x1, y0, x1, y1), (x1, y1, x0, y1), (x0, y1, x0, y0)):
        length = max(abs(bx - ax), abs(by - ay))
        n = max(1, int(length // (2 * dash)))
        for i in range(n + 1):
            t0 = min(1.0, (2 * i * dash) / max(length, 1))
            t1 = min(1.0, ((2 * i + 1) * dash) / max(length, 1))
            if t0 >= 1.0:
                break
            d.line((ax + (bx - ax) * t0, ay + (by - ay) * t0, ax + (bx - ax) * t1, ay + (by - ay) * t1),
                   fill=fill, width=width)


def _font(ImageFont, px: int):
    for name in ("consola.ttf", "DejaVuSansMono.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    return ImageFont.load_default(px)


def _shadow_text(d, xy, text, font, fill) -> None:
    x, y = xy
    d.text((x + 1, y + 1), text, font=font, fill=(0, 0, 0, 220))
    d.text((x, y), text, font=font, fill=fill)


def _hms(t: float) -> str:
    t = max(0.0, t)
    m, s = divmod(t, 60)
    h, m = divmod(int(m), 60)
    return f"{h:d}:{m:02d}:{s:05.2f}"
