"""Pipe raw RGB frames into ffmpeg.

Codecs: software H.264 (libx264), hardware H.264 (NVENC / Quick Sync / AMF),
VP9 (libvpx-vp9) and AV1 (libsvtav1). ``codec="auto"`` uses the first
hardware H.264 encoder that actually opens on this machine and falls back
to libx264.
"""
from __future__ import annotations

import functools
import os
import shutil
import subprocess
from pathlib import Path

import numpy as np

CODECS = ("auto", "x264", "nvenc", "qsv", "amf", "vp9", "av1")
_HW_ORDER = ("nvenc", "qsv", "amf")
_ENCODER = {"x264": "libx264", "nvenc": "h264_nvenc", "qsv": "h264_qsv",
            "amf": "h264_amf", "vp9": "libvpx-vp9", "av1": "libsvtav1"}


def default_extension(codec: str) -> str:
    """Container suffix for a codec name (WebM for VP9/AV1, else MP4)."""
    return ".webm" if codec in ("vp9", "av1") else ".mp4"


def _quality_args(codec: str, crf: int, preset: str) -> list[str]:
    """Encoder flags; ``crf`` is on the x264 scale and mapped to each encoder."""
    if codec == "x264":
        return ["-preset", preset, "-crf", str(crf)]
    if codec == "nvenc":
        return ["-preset", "p5", "-rc", "vbr", "-cq", str(crf), "-b:v", "0"]
    if codec == "qsv":
        return ["-global_quality", str(crf)]
    if codec == "amf":
        return ["-rc", "cqp", "-qp_i", str(crf), "-qp_p", str(crf)]
    if codec == "vp9":  # x264 crf 20 ~ vp9 crf 31
        return ["-crf", str(min(63, crf + 11)), "-b:v", "0", "-row-mt", "1",
                "-deadline", "good", "-cpu-used", "4"]
    if codec == "av1":  # x264 crf 20 ~ svt-av1 crf 32
        return ["-crf", str(min(63, crf + 12)), "-preset", "8"]
    raise ValueError(f"unknown codec {codec!r}; expected one of {CODECS}")


@functools.cache
def encoder_works(exe: str, codec: str) -> bool:
    """True if ffmpeg can open this encoder here (driver and GPU present)."""
    try:
        r = subprocess.run(
            [exe, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
             "-i", "color=c=black:s=256x256:r=30:d=0.1",
             "-c:v", _ENCODER[codec], "-pix_fmt", "yuv420p", "-f", "null", "-"],
            capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def resolve_codec(codec: str, ffmpeg: str | None = None) -> str:
    """Turn ``auto`` into a concrete codec name; validate the others."""
    if codec not in CODECS:
        raise ValueError(f"unknown codec {codec!r}; expected one of {CODECS}")
    if codec != "auto":
        return codec
    exe = ffmpeg or shutil.which("ffmpeg")
    if exe:
        for hw in _HW_ORDER:
            if encoder_works(exe, hw):
                return hw
    return "x264"


class FFmpegWriter:
    def __init__(self, out: str | Path, size: tuple[int, int], fps: int,
                 crf: int = 20, preset: str = "veryfast", ffmpeg: str | None = None,
                 codec: str = "auto", threads: int | None = None) -> None:
        exe = ffmpeg or shutil.which("ffmpeg")
        if not exe:
            raise RuntimeError("ffmpeg not found on PATH")
        w, h = size
        self.size = size
        self.codec = resolve_codec(codec, exe)
        mux = ["-movflags", "+faststart"] if Path(out).suffix.lower() in (".mp4", ".mov") else []
        self.proc = subprocess.Popen(
            [exe, "-y", "-loglevel", "error",
             *(["-filter_threads", "1"] if threads else []),
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
             "-c:v", _ENCODER[self.codec], *_quality_args(self.codec, crf, preset),
             *(["-threads", str(threads)] if threads else []),
             "-pix_fmt", "yuv420p", *mux, str(out)],
            stdin=subprocess.PIPE,
            env={**os.environ, "SVT_LOG": "1"},  # SVT-AV1 banner -> errors only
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
            raise RuntimeError(f"ffmpeg ({_ENCODER[self.codec]}) exited with code {rc}")
