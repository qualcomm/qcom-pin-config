#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear
"""Update AssetHash in skills.json from the SHA-256 of pintool's versioned assets.

Hashed assets (repo-relative, sorted for determinism):
  pintool.py
  scripts/gen_hw_db.py
  hw_db/*.json

Each file contributes its repo-relative path + its contents to the hash, so
renaming or modifying any asset changes the hash.

Usage:
  python3 scripts/update_asset_hash.py            # compute and update skills.json
  python3 scripts/update_asset_hash.py --print    # print hash only, do not write
"""

import argparse
import glob
import hashlib
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ASSET_GLOBS = [
    "pintool.py",
    "scripts/gen_hw_db.py",
    "hw_db/*.json",
]

SKILLS_JSON = os.path.join(REPO_ROOT, "skills.json")


def collect_assets() -> list:
    """Return sorted list of repo-relative asset paths."""
    paths = []
    for pattern in ASSET_GLOBS:
        paths.extend(glob.glob(os.path.join(REPO_ROOT, pattern)))
    rel = sorted({os.path.relpath(p, REPO_ROOT).replace(os.sep, "/") for p in paths})
    return rel


def compute_hash(rel_paths: list) -> str:
    """SHA-256 over sorted (path, content) pairs; path is included so renames change the hash."""
    h = hashlib.sha256()
    for relpath in rel_paths:
        h.update(relpath.encode("utf-8"))
        h.update(b"\0")
        with open(os.path.join(REPO_ROOT, relpath), "rb") as f:
            h.update(f.read())
    return h.hexdigest()


def insert_after_version(version_dict: dict, digest: str) -> dict:
    """Return a copy of version_dict with AssetHash placed immediately after 'version'."""
    result = {}
    for k, v in version_dict.items():
        if k == "AssetHash":
            continue  # drop any existing value; re-insert below
        result[k] = v
        if k == "version":
            result["AssetHash"] = digest
    if "AssetHash" not in result:
        result["AssetHash"] = digest
    return result


def update_skills_json(digest: str) -> None:
    with open(SKILLS_JSON, encoding="utf-8") as f:
        data = json.load(f)

    for skill in data.get("skills", []):
        skill["versions"] = [
            insert_after_version(v, digest) for v in skill.get("versions", [])
        ]

    with open(SKILLS_JSON, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="Print hash and asset list only; do not modify skills.json",
    )
    args = parser.parse_args()

    assets = collect_assets()
    if not assets:
        print("ERROR: no asset files found under REPO_ROOT", file=sys.stderr)
        sys.exit(1)

    digest = compute_hash(assets)

    print(f"SHA-256  : {digest}")
    print(f"Assets ({len(assets)}):")
    for p in assets:
        print(f"  {p}")

    if args.print_only:
        return

    update_skills_json(digest)
    print(f"\nUpdated  : skills.json")


if __name__ == "__main__":
    main()
