"""Render a player's POV from an Ace of Spades .demo to .mp4.

Usage:  python demo-to-mp4/demo2mp4.py <file.demo> <player name or id> [-o out.mp4]
        python demo-to-mp4/demo2mp4.py <file.demo> --list

After `pip install -e .[render]` the same CLI is available as `demo2mp4`.
"""
import sys
from pathlib import Path

try:
    import aos_demo  # noqa: F401  (installed with pip install -e .)
except ImportError:  # running straight from a checkout
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))

from aos_render.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
