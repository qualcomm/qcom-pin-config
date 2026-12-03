#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""gen_hw_db.py — Generate pintool hw_db JSON files from Qualcomm pinctrl C drivers.

Usage:
  Single file:    python3 gen_hw_db.py <pinctrl-driver.c> [--out-dir hw_db/]
  All files:      python3 gen_hw_db.py --all-from-dir <kernel-pinctrl-dir> [--out-dir hw_db/]

Options:
  <pinctrl-driver.c>     Path to a single Qualcomm pinctrl C driver file.
  --all-from-dir <dir>   Process every pinctrl-*.c file in <dir> in one run.
  --out-dir <dir>        Output directory for JSON files.
                         Default: hw_db/ sibling to this script's parent directory.
  --dry-run              Parse and report without writing any files.
  --verbose              Print per-GPIO detail during parsing.

Each output JSON file is named after the chip's compatible string, e.g.:
  qcom,sa8775p-tlmm.json
  qcom,qcs8300-tlmm.json
  qcom,sc7280-pinctrl.json

The hw_db/ directory holds one JSON file per compatible string.  Running
gen_hw_db.py again on the same chip overwrites that chip's file; all other
files in hw_db/ are left untouched.  This is intentional — per-file storage
makes the database naturally cumulative without a merge step.

JSON schema:
  {
    "compatible": "qcom,sa8775p-tlmm",
    "source_file": "pinctrl-sa8775p.c",
    "ngpios": 149,
    "functions": {
      "0":   ["gpio"],
      "1":   ["gpio", "pcie0_clkreq"],
      "126": ["gpio", "egpio"],
      "144": ["gpio", "egpio", "dbg_out"]
    }
  }
"""

import os
import re
import sys
import glob
import json
import argparse
from typing import Dict, List, Optional, Tuple


# ── Core parser (duplicated from pintool.py for standalone use) ────────────────

def _parse_pingroup_c(src: str) -> Dict[int, List[str]]:
    """Parse the PINGROUP macro table from a Qualcomm kernel pinctrl C source.

    The PINGROUP macro format is:
      PINGROUP(pin_id, func0, func1, func2, ...)
    where func0 is always 'gpio', subsequent args may be function names or
    '_' placeholders (which are dropped), and numeric register-offset args
    (bare integers) are also dropped.

    Returns {gpio_id: ['gpio', 'func1', ...]} for all pins with PINGROUP entries.
    """
    result: Dict[int, List[str]] = {}
    for m in re.finditer(r'\bPINGROUP\s*\(\s*(\d+)\s*,\s*([^)]+)\)', src):
        pin_id = int(m.group(1))
        raw_args = [a.strip() for a in m.group(2).split(',')]
        funcs: List[str] = []
        for arg in raw_args:
            if arg == '_' or not arg:
                continue
            if re.match(r'^\d+$', arg):
                continue
            funcs.append(arg)
        # 'gpio' is the implicit default mux mode for every Qualcomm TLMM pin.
        # Some driver versions list it explicitly; others omit it.  Always ensure
        # it is present and first.
        if 'gpio' not in funcs:
            funcs = ['gpio'] + funcs
        result[pin_id] = funcs
    return result


def _extract_compatibles(src: str) -> List[str]:
    """Extract .compatible = "qcom,..." string values from a C source file."""
    return re.findall(r'\.compatible\s*=\s*"(qcom,[^"]+)"', src)


def _process_file(c_path: str,
                  out_dir: str,
                  dry_run: bool = False,
                  verbose: bool = False) -> List[str]:
    """Parse one pinctrl C file and write JSON files to out_dir.

    Returns a list of output file paths written (or that would be written in dry-run).
    Returns [] if the file has no PINGROUP table.
    """
    try:
        with open(c_path) as f:
            src = f.read()
    except OSError as e:
        print(f"  ERROR: Cannot read {c_path}: {e}")
        return []

    if 'PINGROUP(' not in src:
        return []

    pin_functions = _parse_pingroup_c(src)
    if not pin_functions:
        print(f"  WARNING: {os.path.basename(c_path)}: PINGROUP found but no pins parsed")
        return []

    compatibles = _extract_compatibles(src)
    if not compatibles:
        print(f"  WARNING: {os.path.basename(c_path)}: no .compatible strings found — skipping")
        return []

    ngpios = max(pin_functions.keys()) + 1
    egpio_count = sum(1 for funcs in pin_functions.values() if 'egpio' in funcs)
    written: List[str] = []

    for compat in compatibles:
        out_path = os.path.join(out_dir, f"{compat}.json")
        data = {
            "compatible": compat,
            "source_file": os.path.basename(c_path),
            "ngpios": ngpios,
            "functions": {str(k): v for k, v in sorted(pin_functions.items())},
        }

        if verbose:
            for pin_id, funcs in sorted(pin_functions.items()):
                if len(funcs) > 1:
                    print(f"    gpio{pin_id}: {', '.join(funcs)}")

        if not dry_run:
            os.makedirs(out_dir, exist_ok=True)
            with open(out_path, 'w') as f:
                json.dump(data, f, indent=2)
                f.write('\n')

        egpio_note = f", {egpio_count} egpio-capable" if egpio_count else ""
        print(f"  {compat}.json  ({ngpios} GPIOs{egpio_note})"
              + ("  [dry-run]" if dry_run else ""))
        written.append(out_path)

    return written


def main() -> None:
    p = argparse.ArgumentParser(
        description="Generate pintool hw_db JSON files from Qualcomm pinctrl C drivers",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python3 gen_hw_db.py pinctrl-sa8775p.c\n"
            "  python3 gen_hw_db.py pinctrl-sa8775p.c --out-dir /tmp/hw_db/\n"
            "  python3 gen_hw_db.py --all-from-dir ~/kernel/drivers/pinctrl/qcom/\n"
            "  python3 gen_hw_db.py --all-from-dir ~/kernel/drivers/pinctrl/qcom/ --dry-run\n"
        )
    )
    p.add_argument("source", nargs="?",
                   help="Path to a single Qualcomm pinctrl C driver file")
    p.add_argument("--all-from-dir", metavar="DIR",
                   help="Process every pinctrl-*.c file in DIR")
    p.add_argument("--out-dir", metavar="DIR",
                   help="Output directory for JSON files (default: hw_db/ next to pintool.py)")
    p.add_argument("--dry-run", action="store_true",
                   help="Parse and report without writing any files")
    p.add_argument("--verbose", action="store_true",
                   help="Print per-GPIO function detail during parsing")

    args = p.parse_args()

    if not args.source and not args.all_from_dir:
        p.print_help()
        sys.exit(1)
    if args.source and args.all_from_dir:
        print("ERROR: Specify either a source file or --all-from-dir, not both.")
        sys.exit(1)

    # Default out-dir: hw_db/ sibling to pintool.py (parent of scripts/)
    if args.out_dir:
        out_dir = os.path.abspath(args.out_dir)
    else:
        script_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out_dir = os.path.join(script_parent, "hw_db")

    total_written = 0
    total_skipped = 0

    if args.source:
        c_path = os.path.abspath(args.source)
        if not os.path.isfile(c_path):
            print(f"ERROR: File not found: {c_path}")
            sys.exit(1)
        print(f"{os.path.basename(c_path)} →")
        written = _process_file(c_path, out_dir, args.dry_run, args.verbose)
        if written:
            total_written += len(written)
        else:
            print(f"  skipped (no PINGROUP table)")
            total_skipped += 1
    else:
        c_files = sorted(glob.glob(os.path.join(args.all_from_dir, "pinctrl-*.c")))
        if not c_files:
            print(f"No pinctrl-*.c files found in {args.all_from_dir}")
            sys.exit(1)
        for c_path in c_files:
            basename = os.path.basename(c_path)
            written = _process_file(c_path, out_dir, args.dry_run, args.verbose)
            if written:
                print(f"{basename} → {len(written)} file(s)")
                total_written += len(written)
            else:
                total_skipped += 1

    action = "would write" if args.dry_run else "written"
    print()
    print(f"Total: {total_written} JSON file(s) {action}, {total_skipped} skipped "
          f"(no PINGROUP table)")
    if not args.dry_run and total_written:
        print(f"Output: {out_dir}")


if __name__ == "__main__":
    main()
