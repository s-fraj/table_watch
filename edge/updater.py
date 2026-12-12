"""Self-update for the edge box. Layout (created by install.sh):

    /opt/tablewatch-edge/releases/<version>/   code of each release (last 3 kept)
    /opt/tablewatch-edge/current  -> releases/<version>      (what systemd runs)
    /opt/tablewatch-edge/previous -> releases/<older>        (rollback target)

Flow: ask the server for its version; if different download the tarball, verify its sha256, unpack into a new release
folder, byte-compile it as a smoke test, flip the `current` symlink, and exit so systemd restarts us on the new code.
If the new release can't stay up (3 quick restarts before it reported healthy), `guard()` flips back to `previous`.
"""
import hashlib
import io
import os
import shutil
import sys
import tarfile
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent


def compute_version(d: Path) -> str:
    h = hashlib.sha256()
    files = []
    for pat in ("*.py", "*.txt"):
        files += [p for p in d.rglob(pat) if "__pycache__" not in p.parts and "tests" not in p.parts]
    for p in sorted(files):
        h.update(str(p.relative_to(d)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()[:16]


def root_dir() -> Path | None:
    """The /opt/tablewatch-edge folder when installed by install.sh, else None (running from a git checkout)."""
    r = HERE.parent.parent if HERE.parent.name == "releases" else None
    return r if r and (r / "releases").is_dir() else None


def _flip(root: Path, name: str, target: Path) -> None:
    tmp = root / f".{name}.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(target)
    os.replace(tmp, root / name)   # atomic


def apply_package(root: Path, tarball: bytes, version: str) -> Path:
    dest = root / "releases" / version
    stage = root / "releases" / f".stage-{version}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tf:
        for m in tf.getmembers():  # refuse path tricks
            if m.name.startswith(("/", "..")) or ".." in Path(m.name).parts or not m.isfile():
                raise RuntimeError(f"unsafe path in update: {m.name}")
        tf.extractall(stage, filter="data") if hasattr(tarfile, "data_filter") else tf.extractall(stage)
    for py in stage.rglob("*.py"):  # smoke test: the new code at least compiles
        compile(py.read_text(), str(py), "exec")
    if compute_version(stage) != version:
        raise RuntimeError("update does not match its announced version")
    shutil.rmtree(dest, ignore_errors=True)
    stage.rename(dest)
    cur = (root / "current").resolve() if (root / "current").exists() else None
    if cur and cur != dest:
        _flip(root, "previous", cur)
    _flip(root, "current", dest)
    (root / "update_pending").write_text(f"{version} {time.time()}\n0\n")   # until the new code reports healthy
    olds = sorted((p for p in (root / "releases").iterdir() if p.is_dir() and not p.name.startswith(".")),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    for p in olds[3:]:
        if p != dest and p.resolve() not in {(root / "previous").resolve()}:
            shutil.rmtree(p, ignore_errors=True)
    return dest


def check_and_update(http: httpx.Client) -> bool:
    """True if a new release was installed (the caller should exit so systemd restarts it)."""
    root = root_dir()
    if not root:
        return False                               # development checkout: never overwrite
    info = http.get("/edge/version").json()
    remote = info.get("version")
    if not remote or remote == compute_version(HERE):
        return False
    r = http.get("/edge/package", timeout=60)
    r.raise_for_status()
    if hashlib.sha256(r.content).hexdigest() != info.get("sha256"):
        raise RuntimeError("downloaded update failed its checksum")
    apply_package(root, r.content, remote)
    return True


def guard() -> None:
    """Run before starting (systemd ExecStartPre). Roll back a release that keeps crashing right after an update."""
    root = root_dir()
    pend = root / "update_pending" if root else None
    if not pend or not pend.exists():
        return
    ver, ts, *rest = pend.read_text().replace("\n", " ").split()
    fails = int(rest[0]) + 1 if rest else 1
    if fails >= 3 and (root / "previous").exists():
        _flip(root, "current", (root / "previous").resolve())
        pend.unlink()
        print("update kept crashing -> rolled back to the previous release", file=sys.stderr)
    else:
        pend.write_text(f"{ver} {ts}\n{fails}\n")


def mark_healthy() -> None:
    root = root_dir()
    if root and (root / "update_pending").exists():
        (root / "update_pending").unlink()


if __name__ == "__main__":
    if "--guard" in sys.argv:
        guard()
    elif "--version" in sys.argv:
        print(compute_version(HERE))
