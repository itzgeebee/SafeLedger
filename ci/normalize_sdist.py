"""Keep sdist contents and modes, removing transient archive metadata."""

import gzip
import io
import os
import sys
import tarfile
from pathlib import Path


def normalize(path: Path):
    epoch = int(os.environ["SOURCE_DATE_EPOCH"])
    buf = io.BytesIO()
    with tarfile.open(path) as source, tarfile.open(fileobj=buf, mode="w") as output:
        for entry in sorted(source.getmembers(), key=lambda e: e.name):
            entry.uid = entry.gid = 0
            entry.uname = entry.gname = ""
            entry.mtime = epoch
            entry.pax_headers = {}
            output.addfile(entry, source.extractfile(entry) if entry.isfile() else None)
    path.write_bytes(gzip.compress(buf.getvalue(), mtime=0))


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        normalize(Path(arg))
