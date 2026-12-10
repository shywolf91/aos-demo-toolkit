"""Make the topic-folder packages importable when running pytest without `pip install -e .`."""
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
for _d in ("core", "demo-to-mp4", "zhang-research", "tactical-viz", "live-recorder"):
    _p = str(_ROOT / _d)
    if _p not in sys.path:
        sys.path.insert(0, _p)
