#!/usr/bin/env python3
"""Write a hash-checking requirements file for the locked parquet-poc extra.

Reads a uv.lock file and emits one requirement per locked Parquet dependency,
with every distribution hash recorded in the lock:

    duckdb==1.5.6 --hash=sha256:... --hash=sha256:...

Usage: poc_locked_parquet_requirements.py <uv.lock> <output-file>
"""

import sys
import tomllib
from pathlib import Path

PACKAGES = ("duckdb", "pyarrow")


def requirement_lines(lock: dict) -> list[str]:
    requirements: dict[str, str] = {}
    for package in lock.get("package", []):
        name = package.get("name")
        if name not in PACKAGES:
            continue
        hashes = {wheel["hash"] for wheel in package.get("wheels", [])}
        if "sdist" in package:
            hashes.add(package["sdist"]["hash"])
        if not hashes:
            sys.exit(f"no distribution hashes recorded in the lock for {name}")
        joined = " ".join(f"--hash={h}" for h in sorted(hashes))
        requirements[name] = f"{name}=={package['version']} {joined}"
    missing = [name for name in PACKAGES if name not in requirements]
    if missing:
        sys.exit(f"locked packages not found in the lock: {', '.join(missing)}")
    return [requirements[name] for name in PACKAGES]


def main() -> int:
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    with open(sys.argv[1], "rb") as handle:
        lock = tomllib.load(handle)
    Path(sys.argv[2]).write_text("\n".join(requirement_lines(lock)) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
