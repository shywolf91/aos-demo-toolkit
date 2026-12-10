"""OpenGL context selection (GPU or CPU-only) and CPU-usage limits.

CPU mode runs the *same* GLSL shader on Mesa's llvmpipe software rasterizer,
so the video is identical to a GPU render, just slower. Three knobs keep it
from hogging a shared server:

* ``threads``      llvmpipe rasterizer threads (``LP_NUM_THREADS``) and ffmpeg
                   encoder threads: a hard cap on parallelism.
* low priority     idle/nice-19 scheduling for this process and ffmpeg, so a
                   game server on the same box always gets the CPU first.
* ``max_cpu``      average-CPU ceiling (percent of the whole machine) enforced
                   by measuring this process's CPU time and sleeping.

Linux:   needs Mesa (``apt install libegl1 libgl1-mesa-dri``); no X server.
Windows: needs a Mesa ``opengl32.dll`` (e.g. mesa-dist-win), passed with
         ``--mesa`` or ``AOS_MESA_DLL``.
"""
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

BACKENDS = ("auto", "gpu", "cpu")

_SOFTWARE_MARKERS = ("llvmpipe", "softpipe", "swrast", "software", "lavapipe", "gdi generic")


class BackendError(RuntimeError):
    pass


@dataclass(slots=True)
class ContextInfo:
    backend: str        # "gpu" or "cpu" (what we actually got)
    renderer: str       # GL_RENDERER string
    threads: int | None


def is_software(renderer: str) -> bool:
    r = renderer.lower()
    return any(m in r for m in _SOFTWARE_MARKERS)


def default_threads() -> int:
    """CPU-mode default: half the cores, at least 1, at most 8."""
    return max(1, min(8, (os.cpu_count() or 2) // 2))


def find_mesa_dll(explicit: str | None = None) -> Path | None:
    cands = [explicit, os.environ.get("AOS_MESA_DLL")]
    here = Path(__file__).resolve().parent
    cands += [str(here / "mesa" / "opengl32.dll"),
              str(Path(os.environ.get("LOCALAPPDATA", "")) / "aos-demo-toolkit" / "mesa" / "opengl32.dll")]
    for c in cands:
        if c and Path(c).is_file():
            return Path(c)
    return None


def create_context(backend: str = "auto", threads: int | None = None, mesa_dll: str | None = None):
    """Return ``(moderngl.Context, ContextInfo)``.

    ``auto`` = GPU if one is usable, else the CPU rasterizer.
    """
    import moderngl  # lazy heavy dep

    if backend not in BACKENDS:
        raise BackendError(f"unknown backend {backend!r}; choose from {BACKENDS}")
    if backend in ("auto", "gpu"):
        try:
            ctx = _gpu_context(moderngl)
            renderer = ctx.info.get("GL_RENDERER", "?")
            if not is_software(renderer):
                return ctx, ContextInfo("gpu", renderer, None)
            ctx.release()
            if backend == "gpu":
                raise BackendError(f"no GPU OpenGL driver (got software renderer {renderer!r})")
        except BackendError:
            raise
        except Exception as e:  # noqa: BLE001 - any driver failure means "no GPU here"
            if backend == "gpu":
                raise BackendError(f"could not create a GPU OpenGL context: {e}") from e
    return _cpu_context(moderngl, threads or default_threads(), mesa_dll)


def _gpu_context(moderngl):
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        return moderngl.create_standalone_context(backend="egl")
    return moderngl.create_standalone_context()


def _cpu_context(moderngl, threads: int, mesa_dll: str | None):
    # Mesa reads these when the driver loads, i.e. at the first context.
    os.environ["LP_NUM_THREADS"] = str(threads)
    os.environ["GALLIUM_DRIVER"] = "llvmpipe"
    os.environ["LIBGL_ALWAYS_SOFTWARE"] = "1"
    try:
        if sys.platform == "win32":
            dll = find_mesa_dll(mesa_dll)
            if dll is None:
                raise BackendError(
                    "CPU rendering on Windows needs Mesa's opengl32.dll (llvmpipe). Download "
                    "mesa-dist-win, then pass --mesa <path\\to\\x64\\opengl32.dll> or set AOS_MESA_DLL.")
            os.add_dll_directory(str(dll.parent))  # Mesa's companion DLLs live next to it
            ctx = moderngl.create_standalone_context(libgl=str(dll))
        elif sys.platform.startswith("linux"):
            os.environ.setdefault("EGL_PLATFORM", "surfaceless")
            ctx = moderngl.create_standalone_context(backend="egl")
        else:
            ctx = moderngl.create_standalone_context()
    except BackendError:
        raise
    except Exception as e:  # noqa: BLE001
        hint = ("install Mesa: apt install libegl1 libgl1-mesa-dri (Debian/Ubuntu) or "
                "dnf install mesa-libEGL mesa-dri-drivers (Fedora/RHEL)"
                if sys.platform.startswith("linux") else "check the --mesa DLL")
        raise BackendError(f"could not create a CPU (llvmpipe) OpenGL context: {e}; {hint}") from e
    renderer = ctx.info.get("GL_RENDERER", "?")
    if not is_software(renderer):
        print(f"warning: asked for CPU rendering but the driver is {renderer!r}", file=sys.stderr)
    return ctx, ContextInfo("cpu", renderer, threads)


# --------------------------------------------------------------- CPU limits
def lower_priority() -> None:
    """Idle priority for this process; children (ffmpeg) inherit it."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            IDLE_PRIORITY_CLASS = 0x40
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE      # 64-bit pseudo-handle
            k32.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            k32.SetPriorityClass.restype = wintypes.BOOL
            if not k32.SetPriorityClass(k32.GetCurrentProcess(), IDLE_PRIORITY_CLASS):
                raise OSError(ctypes.get_last_error(), "SetPriorityClass failed")
        else:
            os.nice(19 - os.nice(0))
    except Exception as e:  # noqa: BLE001 - best effort
        print(f"warning: could not lower process priority: {e}", file=sys.stderr)


class CpuLimiter:
    """Keeps this process's average CPU use at or below ``cores`` cores.

    Call ``tick()`` once per frame. It compares process CPU time (all threads,
    including llvmpipe's) with wall time over a sliding window and sleeps off
    any excess. ffmpeg runs in its own process and is capped by its thread
    count and priority instead.
    """

    def __init__(self, cores: float, window: float = 2.0) -> None:
        self.cores = max(0.05, cores)
        self.window = window
        self._w0 = time.perf_counter()
        self._c0 = time.process_time()
        self.slept = 0.0

    @classmethod
    def from_percent(cls, percent: float) -> CpuLimiter:
        return cls((os.cpu_count() or 1) * percent / 100.0)

    def tick(self) -> None:
        wall = time.perf_counter() - self._w0
        cpu = time.process_time() - self._c0
        need = cpu / self.cores - wall      # wall time we must add to hit the target
        if need > 0:
            time.sleep(need)
            self.slept += need
            wall += need
        if wall > self.window:
            self._w0 = time.perf_counter()
            self._c0 = time.process_time()
