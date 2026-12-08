"""Pipe raw RGB frames into ffmpeg -> H.264 .mp4."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import numpy as np


class FFmpegWriter:
    def __init__(self, out: str | Path, size: tuple[int, int], fps: int,
                 crf: int = 20, preset: str = "veryfast", ffmpeg: str | None = None) -> None:
        exe = ffmpeg or shutil.which("ffmpeg")
        if not exe:
            raise RuntimeError("ffmpeg not found on PATH")
        w, h = size
        self.size = size
        self.proc = subprocess.Popen(
            [exe, "-y", "-loglevel", "error",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
             "-c:v", "libx264", "-preset", preset, "-crf", str(crf),
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)],
            stdin=subprocess.PIPE,
        )
        self.frames = 0

    def write(self, rgb: np.ndarray) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(np.ascontiguousarray(rgb, dtype=np.uint8).tobytes())
        self.frames += 1

    def close(self) -> int:
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        return self.proc.wait()

    def __enter__(self) -> FFmpegWriter:
        return self

    def __exit__(self, *exc) -> None:
        rc = self.close()
        if rc != 0 and exc[0] is None:
            raise RuntimeError(f"ffmpeg exited with code {rc}")
