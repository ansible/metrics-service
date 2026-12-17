#!/usr/bin/env python3
"""Validate a final metrics-service Segment payload.

Usage:
    uv run python tools/validate_segment_contract.py path/to/payload.json
"""

import argparse
import json
import sys
from pathlib import Path

from pydantic import ValidationError

from apps.tasks.segment_types import segment_payload_adapter


def main() -> None:
    """Validate the JSON payload supplied on the command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("payload", type=Path)
    json_path = parser.parse_args().payload
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        sys.exit(f"Cannot read {json_path}: {error}")

    try:
        segment_payload_adapter().validate_python(data, strict=True)
    except ValidationError as error:
        sys.stderr.write(f"Data: {json_path}\n\n")
        sys.stderr.write(f"ISSUES: {error.error_count()}\n")
        for item in error.errors():
            location = ".".join(str(part) for part in item["loc"])
            sys.stderr.write(f"  {location}: {item['msg']}\n")
        sys.exit(1)

    sys.stdout.write(f"Data: {json_path}\n")
    sys.stdout.write(f"Keys: {sorted(data.keys())}\n\n")
    sys.stdout.write("ALL CHECKS PASSED\n")


if __name__ == "__main__":
    main()
