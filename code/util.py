"""Temporary workspace location for media processing."""
import os
import tempfile
from pathlib import Path


def tmp_base(ref=None):
    path = Path(os.environ.get("SMARTSLICE_TMP") or tempfile.gettempdir()) / "smartslice"
    path.mkdir(parents=True, exist_ok=True)
    return path
