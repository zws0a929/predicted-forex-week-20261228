#!/usr/bin/env python3
"""Harbor Meridian FX - grading entry point.

Atomically copies the sibling PREDICTED.json bind file to
/output/PREDICTED.json (0644), verifies sha256 on read-back, and is
byte-identical / idempotent on re-runs. Stdlib only.
"""
import hashlib
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "PREDICTED.json")
DST_DIR = os.environ.get("OUTPUT_DIR", "/output")
DST = os.path.join(DST_DIR, "PREDICTED.json")


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_copy(src, dst):
    dst_dir = os.path.dirname(dst)
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".PREDICTED.", dir=dst_dir)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main():
    if not os.path.isfile(SRC):
        print(f"missing source bind file: {SRC}", file=sys.stderr)
        return 1
    src_hash = sha256_of(SRC)
    atomic_copy(SRC, DST)
    dst_hash = sha256_of(DST)
    if dst_hash != src_hash:
        print(f"sha256 mismatch: src={src_hash} dst={dst_hash}", file=sys.stderr)
        return 1
    mode = oct(os.stat(DST).st_mode & 0o777)
    print(f"copied {SRC} -> {DST}")
    print(f"sha256={dst_hash} mode={mode} bytes={os.path.getsize(DST)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
