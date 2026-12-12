"""Serves the edge-box code to the boxes themselves (self-update). Version = hash of the source files."""
import hashlib
import io
import tarfile
from pathlib import Path

from .config import ROOT

EDGE_DIR = ROOT / "edge"
INCLUDE = ("*.py", "*.txt")


def files(d: Path = EDGE_DIR) -> list[Path]:
    out = []
    for pat in INCLUDE:
        out += [p for p in d.rglob(pat) if "__pycache__" not in p.parts and "tests" not in p.parts]
    return sorted(out)


def compute_version(d: Path = EDGE_DIR) -> str:
    """Must stay identical to edge/updater.py:compute_version (a test checks it)."""
    h = hashlib.sha256()
    for p in files(d):
        h.update(str(p.relative_to(d)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()[:16]


def build_tarball(d: Path = EDGE_DIR) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for p in files(d):
            tf.add(p, arcname=str(p.relative_to(d)))
    return buf.getvalue()
