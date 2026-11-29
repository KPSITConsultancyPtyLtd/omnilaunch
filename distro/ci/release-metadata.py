#!/usr/bin/python3
"""Record and validate matrix outputs before any update channel is promoted."""
import argparse
import json
from pathlib import Path
import re
import sys

ARCHES = ("x86_64", "aarch64")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")


def validate(directory, revision, repository, run):
    images = []
    for arch in ARCHES:
        with (Path(directory) / (arch + ".json")).open(encoding="utf-8") as stream:
            item = json.load(stream)
        if (item.get("schemaVersion") != 1 or item.get("architecture") != arch
                or item.get("revision") != revision or item.get("repository") != repository
                or item.get("run") != run or not DIGEST.fullmatch(item.get("digest", ""))):
            raise ValueError("Invalid release metadata for " + arch)
        images.append(repository + "@" + item["digest"])
    if len(set(images)) != len(ARCHES):
        raise ValueError("Architectures unexpectedly share the same manifest")
    return images


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    parser.add_argument("--revision", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run", required=True)
    args = parser.parse_args()
    try:
        print("\n".join(validate(args.directory, args.revision, args.repository, args.run)))
    except (OSError, ValueError, TypeError) as exc:
        print("Release metadata refused: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
