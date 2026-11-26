"""Curator — turns a topic into one cited, versioned paper."""
from pathlib import Path

try:
    __version__ = (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip()
except OSError:  # pragma: no cover - source tree only
    __version__ = "0.0.0"
