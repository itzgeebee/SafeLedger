"""Fail before building or rehearsing a mixed-version distribution set."""

import json
import re
import tomllib
from pathlib import Path


def verify_versions(root: Path) -> str:
    def project(directory: str) -> dict:
        return tomllib.loads((root / directory / "pyproject.toml").read_text())[
            "project"
        ]

    version = project(".")["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:\.dev[0-9]+|rc[0-9]+)?", version):
        raise ValueError(f"Unsupported release version {version}")
    engine = project("engine")
    postgres = project("postgres")
    for package in (engine, postgres, project("sdk/python")):
        if package["version"] != version:
            raise ValueError(f"Version mismatch for {package['name']}")
    if f"safeledger-engine=={version}" not in postgres["dependencies"]:
        raise ValueError("PostgreSQL adapter must pin the matching engine")
    if (
        f"safeledger-postgres=={version}"
        not in engine["optional-dependencies"]["postgres"]
    ):
        raise ValueError("Engine extra must pin the matching adapter")

    node = root / "sdk/typescript"
    expected = version.replace(".dev", "-dev.").replace("rc", "-rc.")
    package = json.loads((node / "package.json").read_text())
    lock = json.loads((node / "package-lock.json").read_text())
    for entry in (package, lock, lock["packages"][""]):
        if entry.get("version") != expected:
            raise ValueError(f"Expected TypeScript package and lock version {expected}")
    return version


if __name__ == "__main__":
    print(verify_versions(Path(".")))
