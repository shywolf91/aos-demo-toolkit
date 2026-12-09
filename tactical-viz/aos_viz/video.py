"""Frame sinks: stream RGB frames to ffmpeg (MP4/WebM/GIF), or write a GIF with Pillow."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import numpy as np


def even(size: tuple[int, int]) -> tuple[int, int]:
    return size[0] + size[0] % 2, size[1] + size[1] % 2


class FrameSink:
    """``with FrameSink(path, (w, h), fps) as s: s.write(rgb_frame)``.

    ``.gif`` -> palette-optimised GIF; ``.webm`` -> VP9; anything else -> H.264 MP4.
    Without ffmpeg only ``.gif`` is possible (Pillow, frames held in memory).
    """

    def __init__(self, out: str | Path, size: tuple[int, int], fps: float, crf: int = 20) -> None:
        self.out = Path(out)
        self.size = size
        self.fps = fps
        self.frames = 0
        suffix = self.out.suffix.lower()
        exe = shutil.which("ffmpeg")
        self._pil: list = []
        self.proc: subprocess.Popen | None = None
        if exe is None:
            if suffix != ".gif":
                raise RuntimeError("ffmpeg not found on PATH (needed for non-GIF output)")
            return
        w, h = size
        cmd = [exe, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", f"{w}x{h}", "-r", f"{fps:g}", "-i", "-"]
        if suffix == ".gif":
            cmd += ["-vf", "split[a][b];[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=4",
                    "-loop", "0"]
        elif suffix == ".webm":
            cmd += ["-c:v", "libvpx-vp9", "-crf", str(min(63, crf + 11)), "-b:v", "0", "-pix_fmt", "yuv420p"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p",
                    "-movflags", "+faststart"]
        cmd.append(str(self.out))
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, env={**os.environ})

    def write(self, rgb: np.ndarray) -> None:
        a = np.ascontiguousarray(rgb, dtype=np.uint8)
        if a.shape[1::-1] != tuple(self.size):
            raise ValueError(f"frame is {a.shape[1]}x{a.shape[0]}, sink expects {self.size[0]}x{self.size[1]}")
        if self.proc is not None:
            assert self.proc.stdin is not None
            self.proc.stdin.write(a.tobytes())
        else:
            from PIL import Image
            self._pil.append(Image.fromarray(a).quantize(colors=128, dither=Image.Dither.NONE))
        self.frames += 1

    def close(self) -> int:
        if self.proc is not None:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
            return self.proc.wait()
        if self._pil:
            self._pil[0].save(self.out, save_all=True, append_images=self._pil[1:],
                              duration=int(1000 / self.fps), loop=0, optimize=False)
        return 0

    def __enter__(self) -> FrameSink:
        return self

    def __exit__(self, *exc) -> None:
        rc = self.close()
        if rc != 0 and exc[0] is None:
            raise RuntimeError(f"ffmpeg exited with code {rc}")
