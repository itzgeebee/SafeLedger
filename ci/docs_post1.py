"""Build the three documentation post-releases from verified 0.5.0 distributions."""

import hashlib
import os
import subprocess
import sys
import tarfile
import tempfile
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile

# sha256 of the published source and wheel, respectively
BASE = {
    "client": (
        "sdk/python",
        "b08c3a2313eb6f30352e7d32e9a414394a583cfb3f93d7be8890399eb56041b5",
        "ea3fcb7114fb5346123a8202cee9e4b78e8a206bffdef9faab516d4800775e1f",
    ),
    "engine": (
        "engine",
        "cb5cb5e4fd7803b6222a1a35ee629cb5811871010dd55ee0ccba9c2146651ff8",
        "04e6bada5a984ed83d3be493bb0b7c4088dfbf10328c9235b3f65718cd9cfc0a",
    ),
    "postgres": (
        "postgres",
        "1656c4acf4dea86e30feafb12c1ccd781525106a5e27b48c0e0bb800d9435023",
        "a73afbe37aece94b738df9921288b12821027b8a350ca4c97b9ae8695a023463",
    ),
}


def runtime(wheel):
    with ZipFile(wheel) as archive:
        return {
            name: archive.read(name)
            for name in archive.namelist()
            if ".dist-info/" not in name
        }


def build(name, originals, out):
    folder, source_sha, wheel_sha = BASE[name]
    stem = f"safeledger_{name}-0.5.0"
    suffix = "-py3-none-any.whl"
    source = originals / (stem + ".tar.gz")
    wheel = originals / (stem + suffix)
    for path, expected in [(source, source_sha), (wheel, wheel_sha)]:
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"Unexpected original distribution {path}")
    readme = Path(folder, "README.md").read_text()
    with tempfile.TemporaryDirectory() as temp:
        with tarfile.open(source) as archive:
            archive.extractall(temp, filter="data")
        root = Path(temp, stem)
        (root / "README.md").write_text(readme)
        project = root / "pyproject.toml"
        config = project.read_text().replace(
            'version = "0.5.0"', 'version = "0.5.0.post1"'
        )
        config = config.replace('==0.5.0"', '==0.5.0.post1"')
        if "[project.urls]" not in config:
            config += '\n[project.urls]\nHomepage = "https://safeledger.pages.dev/"\n'
            config += 'Issues = "https://github.com/itzgeebee/SafeLedger/issues"\n'
        else:
            config = config.replace(
                'Documentation = "https://github.com/itzgeebee/SafeLedger/blob/v0.5.0/docs/INTEGRATIONS.md"\n',
                "",
            )
            config = config.replace(
                "[project.urls]",
                f'[project.urls]\nDocumentation = "https://safeledger.pages.dev/{name}"',
            )
        if "Documentation =" not in config:
            config += f'Documentation = "https://safeledger.pages.dev/{name}"\n'
        project.write_text(config)
        subprocess.run(
            [sys.executable, "-m", "build", "--no-isolation", "--outdir", out, root],
            check=True,
        )
    result = out / (stem + ".post1" + suffix)
    if runtime(result) != runtime(wheel):
        raise ValueError("Runtime differs from the v0.5.0 wheel")
    with ZipFile(result) as archive:
        meta = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        info = BytesParser().parsebytes(archive.read(meta))
        if info.get_payload(decode=True).decode().strip() != readme.strip():
            raise ValueError("Package documentation mismatch")
    print("Verified", result.name)


if __name__ == "__main__":
    os.environ.update(SOURCE_DATE_EPOCH="1767225600", TZ="UTC", PYTHONHASHSEED="0")
    build(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]).resolve())
