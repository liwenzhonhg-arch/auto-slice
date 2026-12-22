"""Stable source fingerprints across LF and CRLF checkouts."""
import hashlib
from pathlib import Path

HERE = Path(__file__).resolve().parent


def source_digest(path):
    data = Path(path).read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def file_snapshot(path):
    stat = Path(path).stat()
    return {"device": stat.st_dev, "inode": stat.st_ino, "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns, "ctime_ns": stat.st_ctime_ns}


def check_snapshot(path, expected):
    if not isinstance(expected, dict) or file_snapshot(path) != expected:
        raise ValueError("Source file changed during processing")


def normalize_recorded(name, recorded):
    """Normalize a recorded hash only when the local source proves equivalence."""
    if not isinstance(name, str) or Path(name).name != name:
        return recorded
    path = HERE / name
    if not path.is_file():
        return recorded
    raw = path.read_bytes()
    lf = raw.replace(b"\r\n", b"\n")
    canonical = hashlib.sha256(lf).hexdigest()
    variants = {canonical, hashlib.sha256(raw).hexdigest(),
                hashlib.sha256(lf.replace(b"\n", b"\r\n")).hexdigest()}
    return canonical if recorded in variants else recorded


def normalize_sources(sources):
    return {name: normalize_recorded(name, value) for name, value in sources.items()}
