#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""pintool - GPIO/Pin management tool for Qualcomm Linux devices.

Usage:
  pintool.py                          # interactive menu
  pintool.py view                     # list all noteworthy GPIOs
  pintool.py view <pin>               # detailed info for one GPIO
  pintool.py configure <pin> [opts]   # configure a GPIO
  pintool.py rollback                 # restore latest DTB backup

  # Offline / host mode (no device needed):
  pintool.py --dtb <path.dtb> view [pin]
  pintool.py --dtb <path.dtb> configure <pin> --function qup1_se5 --save
  pintool.py --dtb <path.dtb> --chip-db pinctrl-sa8775p.c view

Pin can be: GPIO number (5 / gpio5 / GPIO5), gpio-line-name (PCIe0-WAKE),
or a fuzzy name (case-insensitive, -/_/space treated as equivalent separators).

Board-specific constants (NAMED_DTB_PATH, PINCTRL_FDT_NODE) are auto-discovered
at startup from the running FDT and sysfs — no hardcoded board names.
In offline mode they are discovered from the user-supplied DTB file.
"""

import os
import re
import sys
import glob
import shutil
import argparse
import subprocess
import tempfile
from datetime import datetime
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Tuple

VERSION = "2.0"
DEBUG   = False   # set to True via --debug; controls extra diagnostic fields

# ── Static paths (do not encode board/chip identity) ───────────────────────────
BACKUP_DIR        = "/boot/pintool-backups"
RUNNING_FDT       = "/sys/firmware/fdt"

# ── Offline mode — set by main() when --dtb is given ──────────────────────────
# Design §1.3 (No new globals): this is the single mode flag for offline operation.
# None in live mode; absolute path to user-supplied DTB in offline mode.
# Checked in _active_dtb_path(), backup_dtb(), apply_persistent(), do_rollback(),
# view_pin(), and cli_configure() to gate offline-specific behaviour.
# All downstream logic (cli_view, cli_configure, apply_persistent, etc.) is otherwise
# identical between live and offline modes — see Design §1.1 (dual-path, single-output).
OFFLINE_DTB_PATH: Optional[str] = None
GPIO_CLASS_DIR    = "/sys/class/gpio"
PINCTRL_DEBUG_DIR = "/sys/kernel/debug/pinctrl"
GRUB_CFG_PATHS    = ["/boot/grub/grub.cfg", "/boot/grub2/grub.cfg"]
GRUB_D_SCRIPT     = "/etc/grub.d/09-pintool-dtb"

# ── Board-specific constants — discovered at startup by build_db() ─────────────
# These start as sensible fallbacks and are overwritten once the chip is found.
NAMED_DTB_PATH   = "/boot/pintool-named.dtb"   # updated by _discover_named_dtb()
PINCTRL_FDT_NODE = "/soc@0/pinctrl@0"          # updated by _discover_pinctrl_node()


# ── Data structures ────────────────────────────────────────────────────────────

@dataclass
class GpioLine:
    offset: int
    name: str          # "" if unnamed
    direction: str     # "input" or "output"
    active_low: bool
    consumer: str      # "" if unused
    used: bool
    kernel_held: bool  # consumer is "kernel"
    reserved: bool = False


@dataclass
class PinctrlInfo:
    function: str = "unknown"
    pull: str = "unknown"          # "pull-up" | "pull-down" | "none" | "unknown"
    drive_strength: str = "unknown"


@dataclass
class LiveMuxState:
    """Full pinmux ownership state read from debugfs pinmux-pins."""
    mux_owner: str    # "sound", "(MUX UNCLAIMED)", etc.
    mux_claimed: bool
    gpio_owner: str   # "(GPIO UNCLAIMED)", "87c4000.sdhci:631", etc.
    gpio_claimed: bool
    function: str     # "gpio", "hs0_mi2s", "qup1_se6", etc.
    group: str        # "gpio106", etc.


@dataclass
class ChipInfo:
    chip_name: str   # "gpiochip2"
    dev_path: str    # "/dev/gpiochip2"
    base: int        # kernel GPIO base
    ngpio: int
    label: str


@dataclass
class PintoolDB:
    chip: ChipInfo
    lines: List[GpioLine]
    pinctrl_info: Dict[int, PinctrlInfo]
    reserved_offsets: List[int]
    live_mux: Dict[int, LiveMuxState] = field(default_factory=dict)
    hw_functions: Dict[int, List[str]] = field(default_factory=dict)
    # Plan §13 / Design §3.1: two new fields for eGPIO safety in both live and offline modes.
    # egpio_pins: offset → 'egpio_only' | 'egpio_plus'; populated by _find_egpio_pins().
    #   Empty when hw_functions is empty (hw_db absent) — egpio detection requires function table.
    # lpass_claimed_pins: offset → LPI subnode name; populated by _find_lpass_claimed_pins().
    #   Empty on chips with no LPASS LPI node or when LPASS LPI has no TLMM sub-nodes.
    # Both default to {} so all egpio code paths are no-ops on chips without eGPIO.
    egpio_pins: Dict[int, str]        = field(default_factory=dict)
    lpass_claimed_pins: Dict[int, str] = field(default_factory=dict)
    _by_offset: Dict[int, GpioLine] = field(default_factory=dict)
    _name_index: Dict[str, int] = field(default_factory=dict)

    def __post_init__(self):
        for line in self.lines:
            self._by_offset[line.offset] = line
            if line.name:
                self._name_index[_normalize_name(line.name)] = line.offset

    def get_by_offset(self, offset: int) -> Optional[GpioLine]:
        return self._by_offset.get(offset)

    def resolve_pin(self, spec: str) -> Optional[int]:
        """Resolve pin spec (number / line-name / fuzzy) to GPIO offset."""
        spec = spec.strip()
        # gpio5 / GPIO5 style
        m = re.match(r'^[Gg][Pp][Ii][Oo](\d+)$', spec)
        if m:
            return int(m.group(1))
        # plain integer
        if spec.isdigit():
            return int(spec)
        # exact name (case-insensitive)
        for line in self.lines:
            if line.name and line.name.lower() == spec.lower():
                return line.offset
        # fuzzy: normalize separators and case
        norm = _normalize_name(spec)
        if norm in self._name_index:
            return self._name_index[norm]
        return None


# ── Utilities ──────────────────────────────────────────────────────────────────

def _normalize_name(name: str) -> str:
    """Lowercase and strip all -, _, space separators for fuzzy matching."""
    return re.sub(r'[-_ ]', '', name).lower()


def _run(cmd: List[str], input_data: str = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, input=input_data, capture_output=True, text=True)


def _require_root():
    if os.geteuid() != 0:
        print("ERROR: This operation requires root privileges. Run with sudo.")
        sys.exit(1)


def _check_dtc():
    if shutil.which("dtc") is None:
        print("ERROR: 'dtc' is not installed.")
        print("  Install with:  sudo apt-get install device-tree-compiler")
        sys.exit(1)


def _check_offline_tools() -> None:
    """Verify that dtc, fdtget, and fdtput are available; exit if any are missing.

    Design §4.1: replaces the existing _check_dtc() with a combined check so the
    user gets one install command rather than three sequential errors.  Called once
    at the start of offline mode, before any file I/O.

    Tests (pintool-test-plan.md):
      OF-08 — PATH without dtc/fdtget/fdtput: exit 1 before any DTB reads,
               all three missing tool names printed in one error message.
    """
    missing = [t for t in ("dtc", "fdtget", "fdtput") if shutil.which(t) is None]
    if missing:
        print(f"ERROR: Offline mode requires: {', '.join(missing)}")
        print("  Install with:  sudo apt-get install device-tree-compiler")
        sys.exit(1)


def _debugfs_ok() -> bool:
    if not os.path.isdir(PINCTRL_DEBUG_DIR):
        return False
    try:
        return len(os.listdir(PINCTRL_DEBUG_DIR)) > 0
    except PermissionError:
        return False


# ── Board/chip discovery ───────────────────────────────────────────────────────

def _discover_pinctrl_node(chip_label: str) -> str:
    """Find the FDT node path for the main GPIO pinctrl from the chip's sysfs label.

    chip_label is like 'f100000.pinctrl'. We extract the MMIO address and probe
    common DTS path patterns against the running FDT until one responds.
    """
    addr = chip_label.split('.')[0]  # "f100000.pinctrl" → "f100000"
    if not re.match(r'^[0-9a-fA-F]+$', addr):
        return f"/soc@0/pinctrl@{addr}"  # addr doesn't look like a hex address; best-effort

    candidates = [
        f"/soc@0/pinctrl@{addr}",
        f"/soc/pinctrl@{addr}",
        f"/soc@0/tlmm@{addr}",
        f"/soc/tlmm@{addr}",
        f"/pinctrl@{addr}",
    ]
    for path in candidates:
        r = _run(["fdtget", RUNNING_FDT, path, "compatible"])
        if r.returncode == 0:
            return path
    return candidates[0]  # fall back to most common pattern


def _discover_named_dtb() -> str:
    """Derive a board-specific named DTB filename from the running FDT /model string.

    Example: "Qualcomm Technologies, Inc. QCS8275 EVK" → /boot/pintool-named-qcs8275-evk.dtb
    Falls back to /boot/pintool-named.dtb if the model property is unreadable.
    """
    r = _run(["fdtget", RUNNING_FDT, "/", "model"])
    if r.returncode == 0 and r.stdout.strip():
        raw = r.stdout.strip()
        slug = re.sub(r'[^a-zA-Z0-9]+', '-', raw.lower()).strip('-')
        # Keep only the last few tokens — the most board-specific part
        parts = [p for p in slug.split('-') if p]
        slug = '-'.join(parts[-4:]) if len(parts) > 4 else slug
        return f"/boot/pintool-named-{slug}.dtb"
    return "/boot/pintool-named.dtb"


def _pinctrl_node_name() -> str:
    """Return just the node name portion of PINCTRL_FDT_NODE (e.g. 'pinctrl@f100000')."""
    return PINCTRL_FDT_NODE.rsplit('/', 1)[-1]


# ── Offline DTB helpers ───────────────────────────────────────────────────────
# Design §4.2–4.4, §4.9: these four functions are called only by _build_db_offline().
# They replace the live-mode sysfs/debugfs reads with equivalent DTB fdtget queries.
# Design §1.2 (maximise code reuse): get_reserved_offsets(), _fdtget_gpio_line_names(),
# get_dtb_pinctrl_groups(), _find_egpio_pins(), and _find_lpass_claimed_pins() are
# shared between both modes — only the dtb_path argument differs.

def _is_main_tlmm(compat: str) -> bool:
    """Return True if compat string identifies the main Qualcomm TLMM pinctrl controller.

    Design §4.2: accepts both naming conventions in Qualcomm kernels:
      '-tlmm'    — newer chips (SA8775P, QCS8300, SA8797P, …)
      '-pinctrl' — SC7280-era chips (sc7280-pinctrl, qcm2290-pinctrl, …)
    Explicitly excludes 'lpass-lpi' (audio controller) which shares the same
    soc sub-tree and would otherwise match the '-pinctrl' suffix check.

    Tests (pintool-test-plan.md):
      D-01 — TLMM chip selected correctly: live-mode _discover_pinctrl_node() uses
              this predicate to skip non-TLMM nodes (e.g. lpass-lpi pinctrl).
      OF-07 — Offline view table: _discover_tlmm_node_from_dtb() uses this predicate
              to find the right node in the DTB, enabling a correct GPIO count and
              gpio-line-names read.
    """
    if 'lpass-lpi' in compat:
        return False
    return compat.endswith('-tlmm') or compat.endswith('-pinctrl')


def _discover_tlmm_node_from_dtb(dtb_path: str) -> str:
    """Find the main TLMM pinctrl node path in a DTB file.

    Design §4.3: offline counterpart to _discover_pinctrl_node(), which reads
    the live FDT via /sys/firmware/fdt.  Uses fdtget -l to enumerate soc children
    rather than relying on a known MMIO address, making it board-agnostic.

    The result is stored in the global PINCTRL_FDT_NODE by _build_db_offline()
    so that _fdtget_gpio_line_names(), get_reserved_offsets(), and
    get_dtb_pinctrl_groups() — which reference that global — work correctly without
    any other changes.

    Returns a node path like '/soc@0/pinctrl@f000000'.
    Falls back to '/soc@0/pinctrl@0' with a warning on failure.

    Tests (pintool-test-plan.md):
      OF-01 to OF-07 — every offline test depends on this function finding the
                        correct TLMM node so that gpio-line-names, reserved offsets,
                        GPIO count, and hw_db compatible string are all correct.
    """
    for soc_path in ["/soc@0", "/soc"]:
        r = _run(["fdtget", "-l", dtb_path, soc_path])
        if r.returncode != 0:
            continue
        for child in r.stdout.split():
            node = f"{soc_path}/{child}"
            cr = _run(["fdtget", dtb_path, node, "compatible"])
            if cr.returncode == 0 and _is_main_tlmm(cr.stdout.strip()):
                return node
    print("WARNING: Cannot find main TLMM node in DTB — falling back to /soc@0/pinctrl@0")
    return "/soc@0/pinctrl@0"


def _ngpios_from_dtb(dtb_path: str, node: str) -> int:
    """Read the GPIO count for a pinctrl node from a DTB file.

    Design §4.4: three-level priority (see table in design doc).
    gpio-ranges is preferred because it matches what the kernel uses to register
    the GPIO chip — it reflects the number of pads the kernel actually exposes,
    excluding SDC/QDSD pads that have dedicated PINGROUP entries but are not
    registered as GPIOs.  On SA8775P, gpio-ranges gives 149 (correct); ngpios
    is absent; gpio-line-names length is unreliable on fresh DTBs.

    Priority order:
      1. gpio-ranges 4th cell (phandle gpio_base pin_base count) — authoritative
      2. ngpios property — direct declaration
      3. 256 with warning — last resort

    Tests (pintool-test-plan.md):
      OF-07 — Offline view table must list GPIO rows up to the correct count (149 for
              SA8775P); an incorrect count here would truncate or over-extend the table.
    """
    gr = _run(["fdtget", dtb_path, node, "gpio-ranges"])
    if gr.returncode == 0 and gr.stdout.strip():
        try:
            vals = list(map(int, gr.stdout.split()))
            if len(vals) >= 4:
                return vals[3]
        except ValueError:
            pass

    ng = _run(["fdtget", dtb_path, node, "ngpios"])
    if ng.returncode == 0 and ng.stdout.strip():
        try:
            return int(ng.stdout.strip())
        except ValueError:
            pass

    print(f"WARNING: Cannot determine GPIO count from DTB — defaulting to 256")
    return 256


# ── Discovery ──────────────────────────────────────────────────────────────────

def _sysfs_chip_to_dev(chip_dir: str) -> str:
    """
    Map /sys/class/gpio/gpiochipN → /dev/gpiochipM.

    The sysfs name gpiochipN uses N = GPIO base number, which can be large
    (e.g. 536) on systems with dynamic GPIO numbering.  The /dev/gpiochipM
    device files are numbered 0, 1, 2... in registration order and are what
    gpioinfo actually accepts.  We find the match via the major:minor device
    number stored in the sysfs 'dev' attribute.
    """
    try:
        major_minor = open(os.path.join(chip_dir, "dev")).read().strip()
        major, minor = map(int, major_minor.split(":"))
        for dev in sorted(glob.glob("/dev/gpiochip*")):
            try:
                st = os.stat(dev)
                if os.major(st.st_rdev) == major and os.minor(st.st_rdev) == minor:
                    return dev
            except OSError:
                pass
    except (OSError, ValueError):
        pass
    # Fallback: assume sysfs number == dev number (true on simpler systems)
    n = re.search(r'gpiochip(\d+)', os.path.basename(chip_dir))
    return f"/dev/gpiochip{n.group(1)}" if n else ""


def find_tlmm_chip() -> Optional[ChipInfo]:
    """Find the Qualcomm TLMM gpiochip (label contains 'tlmm' or 'pinctrl')."""
    chips = []
    for chip_dir in sorted(glob.glob(os.path.join(GPIO_CLASS_DIR, "gpiochip*"))):
        chip_name = os.path.basename(chip_dir)
        try:
            label    = open(os.path.join(chip_dir, "label")).read().strip()
            base     = int(open(os.path.join(chip_dir, "base")).read().strip())
            ngpio    = int(open(os.path.join(chip_dir, "ngpio")).read().strip())
            dev_path = _sysfs_chip_to_dev(chip_dir)
            chips.append(ChipInfo(chip_name, dev_path, base, ngpio, label))
        except (OSError, ValueError):
            continue

    if not chips:
        return None
    for c in chips:
        if 'tlmm' in c.label.lower() or 'pinctrl' in c.label.lower():
            return c
    return max(chips, key=lambda c: c.ngpio)


def parse_gpioinfo(chip: ChipInfo) -> List[GpioLine]:
    """Parse gpioinfo output into GpioLine objects."""
    # Try candidates in order: /dev path (most reliable), sysfs name, chip label.
    # The sysfs name (e.g. gpiochip536) uses the GPIO base number which does NOT
    # match the /dev/ device number, so the /dev path must be tried first.
    result = None
    for arg in [chip.dev_path, chip.chip_name, chip.label]:
        if not arg:
            continue
        try:
            r = _run(["gpioinfo", arg])
        except FileNotFoundError:
            print("ERROR: 'gpioinfo' not found. Install with: sudo apt-get install gpiod")
            return []
        if r.returncode == 0 and r.stdout.strip():
            result = r
            break
    if result is None:
        print(f"WARNING: gpioinfo failed for {chip.chip_name} (tried dev_path={chip.dev_path}, "
              f"chip_name={chip.chip_name}, label={chip.label})")
        return []

    # line   N: "name"|unnamed  "consumer"|unused|kernel  input|output  active-high|low  [flags]
    pat = re.compile(
        r'^\s*line\s+(\d+):\s+'
        r'(?:"([^"]*)"|(unnamed))\s+'
        r'(?:"([^"]*)"|(unused)|(kernel))\s+'
        r'(input|output)\s+'
        r'active-(high|low)'
        r'(.*)',
        re.IGNORECASE
    )
    lines = []
    for raw in result.stdout.splitlines():
        m = pat.match(raw)
        if not m:
            continue
        offset      = int(m.group(1))
        name        = m.group(2) if m.group(2) is not None else ""
        cons_quoted = m.group(4)
        cons_bare   = m.group(5) or m.group(6)  # "unused" or "kernel"
        if cons_quoted is not None:
            consumer, used = cons_quoted, True
        elif cons_bare == "kernel":
            consumer, used = "kernel", True
        else:
            consumer, used = "", False
        direction   = m.group(7).lower()
        active_low  = (m.group(8).lower() == "low")
        flags       = m.group(9)
        kernel_held = consumer == "kernel"
        used        = used or "[used]" in flags
        lines.append(GpioLine(offset, name, direction, active_low,
                               consumer, used, kernel_held))
    return lines


def get_reserved_offsets(dtb_path: str = None) -> List[int]:
    """Return list of GPIO offsets from DTB gpio-reserved-ranges.

    Design §5.4: adds the optional dtb_path parameter so the same function is
    shared between live mode (dtb_path=None → reads RUNNING_FDT) and offline
    mode (dtb_path=user_dtb).  All existing call sites pass no argument and are
    therefore unaffected.

    Tests (pintool-test-plan.md):
      OF-07 — Offline view table: reserved GPIO offsets must be marked correctly from
              the user-supplied DTB; this function is called by _build_db_offline()
              with dtb_path=user_dtb to populate GpioLine.reserved.
    """
    fdt = dtb_path if dtb_path else RUNNING_FDT
    try:
        r = _run(["fdtget", fdt, PINCTRL_FDT_NODE, "gpio-reserved-ranges"])
        if r.returncode != 0:
            return []
        nums = list(map(int, r.stdout.split()))
        out = []
        for i in range(0, len(nums) - 1, 2):
            out.extend(range(nums[i], nums[i] + nums[i + 1]))
        return out
    except Exception:
        return []


def _find_egpio_pins(hw_functions: Dict[int, List[str]]) -> Dict[int, str]:
    """Classify eGPIO-capable pins from the hardware function table.

    Plan §13 / Design §4.7: pure function; no I/O.  Called by both build_db()
    (live mode) and _build_db_offline() (offline mode) after hw_functions is
    populated.  The result is stored in PintoolDB.egpio_pins.

    On SA8775P/QCS8300 the kernel pinctrl driver lists 'egpio' as an alternate
    function for pads that are physically shared between TLMM and LPASS LPI.
    The 'egpio' mux bit selects which controller owns the pad.  Detecting these
    pads here (rather than at display/validate time) avoids rescanning hw_functions
    on every call to view_pin() or _validate_hw_function().

    Returns {offset: 'egpio_only' | 'egpio_plus'}.
    'egpio_only': only 'gpio' and 'egpio' in function list (shared pad, no TLMM alt-fn).
    'egpio_plus': 'egpio' present but also has other TLMM alternate functions.
    Returns {} when hw_functions is empty (eGPIO detection requires a function table).

    Tests (pintool-test-plan.md):
      EG-01 — Non-eGPIO device (IQ-8275 / QCS8300): view gpio95 must show no
              '[eGPIO / LPASS LPI status]' section (empty result for non-egpio pins).
      EG-03 — SA8775P: view gpio126 must show the eGPIO section (gpio126 is
              'egpio_only' — only 'gpio' and 'egpio' in its SA8775P function list).
      OF-01 — Offline view gpio126: same classification derived from hw_db JSON rather
              than live debugfs; validates the offline hw_db code path.
      OF-06 — Offline view gpio52: must show no eGPIO section (gpio0–125 on SA8775P
              have no 'egpio' entry in hw_db, so this function returns {}).
    """
    result: Dict[int, str] = {}
    for offset, funcs in hw_functions.items():
        if 'egpio' not in funcs:
            continue
        non_gpio = [f for f in funcs if f not in ('gpio', 'egpio')]
        result[offset] = 'egpio_plus' if non_gpio else 'egpio_only'
    return result


def _find_lpass_claimed_pins(dtb_path: str, tlmm_node: str,
                              tlmm_ngpios: int) -> Dict[int, str]:
    """Find TLMM GPIO offsets currently claimed by the LPASS LPI pinctrl node.

    Plan §13 / Design §4.8: companion to _find_egpio_pins().  Called by both
    build_db() (live mode, dtb_path=RUNNING_FDT) and _build_db_offline()
    (offline mode, dtb_path=user DTB).  The result is stored in
    PintoolDB.lpass_claimed_pins and used by _validate_hw_function() and
    view_pin() to block or warn about TLMM operations on LPASS-owned pads.

    Mapping rule: LPASS LPI gpio-N maps to TLMM gpio (tlmm_ngpios - lpi_count + N).
    This holds because the LPI controller's gpio-ranges property always starts
    immediately above the last TLMM-exclusive GPIO.

    Scans the DTB for the LPASS LPI pinctrl node and maps each of its pinctrl
    subnodes' 'pins' entries back to TLMM offsets using the invariant that
    LPASS LPI gpio-N = TLMM gpio (tlmm_ngpios - lpi_count + N).

    dtb_path: path to a DTB file or /sys/firmware/fdt (live FDT).
    tlmm_ngpios: total GPIO count for the main TLMM (passed in to avoid a
                 redundant fdtget call; use chip.ngpio in live mode).

    Returns {tlmm_offset: lpi_subnode_name} or {} on any error / no LPASS node.

    Tests (pintool-test-plan.md):
      EG-01, EG-02 — Non-eGPIO device: QCS8300 / IQ-8275 may have LPASS LPI pads
                     (gpio110–132) but only if the LPASS LPI subnode is present in
                     the DTB; no spurious LPASS warnings must appear if it is absent.
      EG-03, EG-04  — SA8775P: gpio126 must be identified as LPASS-claimed, naming
                      the specific audio subnode (e.g. 'qua-mi2s-sclk-state').
      OF-01 — Offline view gpio126: same mapping from the user-supplied DTB; confirms
              the offline code path works without a live /sys/firmware/fdt.
      OF-02 — Offline view gpio148: must return {} (not claimed) so view shows "safe
              to configure via TLMM".
    """
    result: Dict[int, str] = {}
    try:
        # Locate the LPASS LPI pinctrl node
        lpi_node = None
        for soc_path in ["/soc@0", "/soc"]:
            r = _run(["fdtget", "-l", dtb_path, soc_path])
            if r.returncode != 0:
                continue
            for child in r.stdout.split():
                node = f"{soc_path}/{child}"
                cr = _run(["fdtget", dtb_path, node, "compatible"])
                if cr.returncode == 0 and 'lpass-lpi' in cr.stdout:
                    lpi_node = node
                    break
            if lpi_node:
                break
        if not lpi_node:
            return {}

        # Determine LPI pin count from gpio-ranges (4th cell = count)
        gr = _run(["fdtget", dtb_path, lpi_node, "gpio-ranges"])
        if gr.returncode != 0:
            return {}
        gr_vals = list(map(int, gr.stdout.split()))
        if len(gr_vals) < 4:
            return {}
        lpi_count = gr_vals[3]
        lpi_base  = tlmm_ngpios - lpi_count

        # Walk LPI subnodes and map claimed pins to TLMM offsets
        lr = _run(["fdtget", "-l", dtb_path, lpi_node])
        if lr.returncode != 0:
            return {}
        for subnode_name in lr.stdout.split():
            subnode_path = f"{lpi_node}/{subnode_name}"
            pr = _run(["fdtget", "-t", "s", dtb_path, subnode_path, "pins"])
            if pr.returncode == 0:
                # Flat structure: state node directly carries 'pins' (SA8775P style)
                for token in pr.stdout.split():
                    m = re.match(r'^gpio(\d+)$', token)
                    if m:
                        result[lpi_base + int(m.group(1))] = subnode_name
            else:
                # Nested structure: 'pins' lives in grandchildren of the state node
                # (QCS8300 / Monaco-Monza style used by Arduino Ventuno Q)
                gr2 = _run(["fdtget", "-l", dtb_path, subnode_path])
                if gr2.returncode != 0:
                    continue
                for grandchild in gr2.stdout.split():
                    gpr = _run(["fdtget", "-t", "s", dtb_path,
                                f"{subnode_path}/{grandchild}", "pins"])
                    if gpr.returncode != 0:
                        continue
                    for token in gpr.stdout.split():
                        m = re.match(r'^gpio(\d+)$', token)
                        if m:
                            result[lpi_base + int(m.group(1))] = subnode_name
    except Exception:
        pass
    return result


def _parse_pingroup_c(src: str) -> Dict[int, List[str]]:
    """Parse the PINGROUP macro table from a Qualcomm kernel pinctrl C source.

    Design §4.5: used by _load_hw_db() when --chip-db points at a .c file,
    and duplicated (intentionally) in scripts/gen_hw_db.py for standalone use.

    CRITICAL: In this kernel tree (windowsair/ubuntu-qcom), 'gpio' is the
    implicit default mux mode and is NOT listed explicitly as the first PINGROUP
    argument.  The format is PINGROUP(0, _, _, ...) for gpio-only pins, not
    PINGROUP(0, gpio, ...).  We always prepend 'gpio' if it is absent so that
    every pin returned by this function has 'gpio' as its first entry.

    The PINGROUP macro format is:
      PINGROUP(pin_id, func0, func1, func2, ...)
    where func0 is always 'gpio', subsequent args may be function names or
    '_' placeholders (which are dropped), and numeric register-offset args
    (bare integers) are also dropped.

    Returns {gpio_id: ['gpio', 'func1', ...]} for all pins with PINGROUP entries.

    Tests (pintool-test-plan.md):
      H-03 — parse_hw_functions single-line format: live-mode counterpart; this C
              parser is the offline equivalent producing the same {offset: [funcs]}
              structure from hw_db JSON (pre-generated by gen_hw_db.py via this fn).
      OF-01 — Offline view gpio126: hw_db JSON for SA8775P was generated by this
              parser; 'egpio' in gpio126's function list must be preserved correctly.
      OF-06 — Offline view gpio52: 'egpio' must NOT appear in gpio52's function list
              (gpio0–125 are TLMM-only pads); validates the 'gpio' prepend logic.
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


def _load_hw_db(compatible: str,
                override_path: str = None) -> Optional[Dict[int, List[str]]]:
    """Load hardware function table for a chip; returns {offset: [funcs]} or None.

    Design §4.6: implements the three-tier hw_db lookup model (Design §1.2):
      Tier 1 — maintainer-committed JSON in hw_db/<compat>.json (bundled with tool)
      Tier 2 — advanced user pre-generates JSON via scripts/gen_hw_db.py and
               passes it via --chip-db; also supports raw .c source directly
      Tier 3 — per-invocation --chip-db override (Tier 2 path, ad-hoc use)

    Search order:
      1. override_path (from --chip-db):
           ends with .json  → load JSON directly
           otherwise        → read as C source, call _parse_pingroup_c()
      2. hw_db/<compatible>.json  (sibling directory to pintool.py)
      3. None — caller prints warning and skips validation

    Tests (pintool-test-plan.md):
      OF-01, OF-06 — Offline view: hw_db/<compat>.json must be found and loaded
                     (Tier 1) so that the [Hardware capabilities] section is
                     populated and eGPIO classification is accurate.
      OF-07 — Offline view table: hw_db needed for eGPIO column in the compact table.
      OF-08 — _check_offline_tools fires before _load_hw_db is reached; hw_db itself
              requires no external tools (pure Python JSON reads).

    JSON schema: {"functions": {"0": ["gpio"], "1": ["gpio", "pcie0_clkreq"], ...}}
    Keys are strings (JSON constraint); they are converted to int on load.
    """
    import json

    def _load_json(path: str) -> Optional[Dict[int, List[str]]]:
        try:
            with open(path) as f:
                data = json.load(f)
            funcs = data.get("functions", {})
            return {int(k): v for k, v in funcs.items()}
        except Exception as e:
            print(f"WARNING: Cannot load hw_db {path}: {e}")
            return None

    if override_path:
        if override_path.endswith('.json'):
            return _load_json(override_path)
        try:
            with open(override_path) as f:
                src = f.read()
            return _parse_pingroup_c(src)
        except OSError as e:
            print(f"WARNING: Cannot read chip-db {override_path}: {e}")
            return None

    script_dir = os.path.dirname(os.path.abspath(__file__))
    json_path = os.path.join(script_dir, "hw_db", f"{compatible}.json")
    if os.path.isfile(json_path):
        return _load_json(json_path)

    return None


def find_pinctrl_debug_dir(chip_label: str = '') -> Optional[str]:
    """Find the TLMM debug subdir; prefer the entry matching chip_label.

    Uses the chip's sysfs label (e.g. 'f100000.pinctrl') so we don't
    accidentally read a PMIC or secondary pinctrl controller.
    Falls back to the first directory with pinmux-pins if label not found.
    """
    if not os.path.isdir(PINCTRL_DEBUG_DIR):
        return None
    if chip_label:
        preferred = os.path.join(PINCTRL_DEBUG_DIR, chip_label)
        if os.path.isdir(preferred) and os.path.exists(os.path.join(preferred, "pinmux-pins")):
            return preferred
    try:
        for entry in sorted(os.listdir(PINCTRL_DEBUG_DIR)):
            d = os.path.join(PINCTRL_DEBUG_DIR, entry)
            if os.path.isdir(d) and os.path.exists(os.path.join(d, "pinmux-pins")):
                return d
    except PermissionError:
        pass
    return None


def parse_pinmux(pdir: str) -> Dict[int, str]:
    """Parse pinmux-pins → {offset: function}."""
    out: Dict[int, str] = {}
    try:
        with open(os.path.join(pdir, "pinmux-pins")) as f:
            for line in f:
                m = re.match(r'^pin\s+(\d+)\s+\(gpio\d+\):\s*(.*)', line.strip())
                if not m:
                    continue
                off, rest = int(m.group(1)), m.group(2).strip()
                fm = re.search(r'function\s+(\S+)', rest)
                if fm:
                    out[off] = fm.group(1)
                elif "UNCLAIMED" in rest.upper() or rest == "":
                    out[off] = "gpio"
                else:
                    tokens = rest.split()
                    out[off] = tokens[-1] if tokens else "gpio"
    except (OSError, PermissionError):
        pass
    return out


def parse_pinconf(pdir: str) -> Dict[int, Tuple[str, str]]:
    """Parse pinconf-pins → {offset: (pull, drive_strength_str)}."""
    out: Dict[int, Tuple[str, str]] = {}
    try:
        with open(os.path.join(pdir, "pinconf-pins")) as f:
            for line in f:
                m = re.match(r'^pin\s+(\d+)\s+\(gpio\d+\):\s*(.*)', line.strip())
                if not m:
                    continue
                off, rest = int(m.group(1)), m.group(2)
                dsm = re.search(r'drive-strength=(\d+)', rest)
                ds = f"{dsm.group(1)} mA" if dsm else "unknown"
                if 'bias-pull-up' in rest:
                    pull = "pull-up"
                elif 'bias-pull-down' in rest:
                    pull = "pull-down"
                elif 'bias-disable' in rest or 'bias-high-impedance' in rest:
                    pull = "none"
                else:
                    pull = "unknown"
                out[off] = (pull, ds)
    except (OSError, PermissionError):
        pass
    return out


def parse_pinmux_full(pdir: str) -> Dict[int, LiveMuxState]:
    """Parse pinmux-pins → {offset: LiveMuxState} with full ownership detail.

    Example lines handled:
      pin 95 (GPIO_95): (MUX UNCLAIMED) (GPIO UNCLAIMED)
      pin 106 (GPIO_106): sound (GPIO UNCLAIMED) function gpio group gpio106
      pin 11 (GPIO_11): 87c4000.sdhci f100000.pinctrl:547 function gpio group gpio11
    """
    out: Dict[int, LiveMuxState] = {}
    try:
        with open(os.path.join(pdir, "pinmux-pins")) as f:
            for line in f:
                m = re.match(r'^pin\s+(\d+)\s+\(\w+\):\s*(.*)', line.strip())
                if not m:
                    continue
                off  = int(m.group(1))
                rest = m.group(2).strip()

                # MUX owner
                if rest.startswith('(MUX UNCLAIMED)'):
                    mux_owner   = '(MUX UNCLAIMED)'
                    mux_claimed = False
                    rest = rest[len('(MUX UNCLAIMED)'):].strip()
                else:
                    mux_tok = rest.split()[0] if rest else '?'
                    mux_owner   = mux_tok
                    mux_claimed = True
                    rest = rest[len(mux_tok):].strip()

                # GPIO owner
                if rest.startswith('(GPIO UNCLAIMED)'):
                    gpio_owner   = '(GPIO UNCLAIMED)'
                    gpio_claimed = False
                    rest = rest[len('(GPIO UNCLAIMED)'):].strip()
                else:
                    gpio_tok = rest.split()[0] if rest else '?'
                    gpio_owner   = gpio_tok
                    gpio_claimed = True
                    rest = rest[len(gpio_tok):].strip()

                # function / group
                fm = re.search(r'function\s+(\S+)', rest)
                gm = re.search(r'group\s+(\S+)', rest)
                function = fm.group(1) if fm else ('gpio' if not mux_claimed else 'unknown')
                group    = gm.group(1) if gm else ''

                out[off] = LiveMuxState(mux_owner, mux_claimed,
                                        gpio_owner, gpio_claimed,
                                        function, group)
    except (OSError, PermissionError):
        pass
    return out


def parse_hw_functions(pdir: str) -> Dict[int, List[str]]:
    """Parse pinmux-functions → {gpio_offset: [supported_function, ...]}

    This reads the kernel driver's static silicon-level function table — every
    alternate function the hardware supports for each GPIO, independent of the DTB.

    Format (all on one line):
      function 0: gpio, groups = [ gpio0 gpio1 ... gpio132 ]
      function 1: aoss_cti, groups = [ gpio37 gpio38 ... ]
    """
    out: Dict[int, List[str]] = {}
    try:
        with open(os.path.join(pdir, "pinmux-functions")) as f:
            for line in f:
                # Extract function name from the beginning of the line
                fm = re.match(r'^function\s+\d+:\s+(\S+)', line)
                if not fm:
                    continue
                fn = fm.group(1).rstrip(',')
                # Extract all gpioN group tokens from the same line
                for gm in re.finditer(r'\bgpio(\d+)\b', line):
                    off = int(gm.group(1))
                    out.setdefault(off, [])
                    if fn not in out[off]:
                        out[off].append(fn)
    except (OSError, PermissionError):
        pass
    return out


def _find_enclosing_node_name(text: str, pos: int) -> str:
    """Given position in DTS text, return the name of the innermost enclosing node."""
    depth = 0
    i = pos - 1
    while i >= 0:
        c = text[i]
        if c == '}':
            depth += 1
        elif c == '{':
            if depth == 0:
                j = i - 1
                while j >= 0 and text[j] in ' \t\n\r':
                    j -= 1
                k = j
                while k >= 0 and text[k] not in ' \t\n\r{};':
                    k -= 1
                return text[k + 1:j + 1].strip()
            depth -= 1
        i -= 1
    return 'unknown'


def get_dtb_pinctrl_groups(offset: int, dtb_path: str) -> List[Dict]:
    """Return list of DTB pinctrl subnodes that configure gpio<offset>.

    Each entry: {node, function, pull, drive_strength, phandle}
    Returns [] if none found or DTB cannot be decompiled.
    """
    dts = decompile_dtb(dtb_path)
    if not dts:
        return []

    # Locate the pinctrl node text using the discovered node name
    pc_m = re.search(re.escape(_pinctrl_node_name()) + r'\s*\{', dts)
    if not pc_m:
        return []
    pc_close = _node_close_pos(dts, pc_m.start())
    if pc_close < 0:
        return []
    pinctrl_text = dts[pc_m.start():pc_close + 1]

    results = []
    # Find every occurrence of this GPIO in a pins property
    for pm in re.finditer(r'pins\s*=\s*"([^"]*)"', pinctrl_text):
        raw_pins = pm.group(1)
        # DTS may use \0 to separate multiple pins in one string
        pin_names = [p for p in re.split(r'\\0|\x00', raw_pins) if p]
        if f'gpio{offset}' not in pin_names:
            continue

        node_name = _find_enclosing_node_name(pinctrl_text, pm.start())

        # Find the full body of that node
        node_open = pinctrl_text.rfind('{', 0, pm.start())
        node_close = _node_close_pos(pinctrl_text, node_open) if node_open >= 0 else -1
        body = pinctrl_text[node_open:node_close + 1] if node_close > node_open else ''

        func_m = re.search(r'function\s*=\s*"([^"]*)"', body)
        ds_m   = re.search(r'drive-strength\s*=\s*<(\d+)>', body)
        ph_m   = re.search(r'phandle\s*=\s*<(0x[0-9a-fA-F]+|\d+)>', body)

        pull = None
        if 'bias-pull-up' in body:   pull = 'pull-up'
        elif 'bias-pull-down' in body: pull = 'pull-down'
        elif 'bias-disable' in body:   pull = 'none'

        results.append({
            'node':           node_name,
            'function':       func_m.group(1) if func_m else 'gpio',
            'pull':           pull,
            'drive_strength': f"{ds_m.group(1)} mA" if ds_m else None,
            'phandle':        ph_m.group(1) if ph_m else None,
        })
    return results


def build_db() -> PintoolDB:
    """Query the system and build the full PintoolDB.

    Also discovers board-specific constants (NAMED_DTB_PATH, PINCTRL_FDT_NODE)
    from the running FDT so no board-specific values are hardcoded.

    Design §5.1 / Plan §13: the two lines near the end of this function
      egpio_pins    = _find_egpio_pins(hw_functions)
      lpass_claimed = _find_lpass_claimed_pins(RUNNING_FDT, ...)
    are the live-mode counterpart of the same calls in _build_db_offline().
    Both produce identical PintoolDB.egpio_pins / lpass_claimed_pins fields
    so all downstream code (view_pin, cli_configure, _validate_hw_function)
    is mode-agnostic and needs no live/offline branching of its own.

    Tests (pintool-test-plan.md):
      D-01 — TLMM chip selected correctly (f100000.pinctrl, not 3440000.pinctrl).
      D-04 — Debugfs pinctrl dir matches TLMM chip label; gpio84 MUX owner correct.
      EG-01 — No eGPIO messages on IQ-8275 view (non-egpio GPIO); validates that
              lpass_claimed returns {} when no LPASS LPI node is in the live FDT.
      EG-02 — No eGPIO warning on '--function gpio' on IQ-8275; db.egpio_pins is
              empty so _validate_hw_function takes the normal code path.
    """
    global NAMED_DTB_PATH, PINCTRL_FDT_NODE

    chip = find_tlmm_chip()
    if chip is None:
        print("ERROR: Cannot find TLMM gpiochip. Is the GPIO subsystem loaded?")
        sys.exit(1)

    # Discover board/chip constants from live system data
    PINCTRL_FDT_NODE = _discover_pinctrl_node(chip.label)
    NAMED_DTB_PATH   = _discover_named_dtb()

    lines = parse_gpioinfo(chip)
    if not lines:
        print("ERROR: gpioinfo returned no lines. Ensure gpioinfo (libgpiod-tools) is installed.")
        sys.exit(1)

    reserved = get_reserved_offsets()
    for line in lines:
        if line.offset in reserved:
            line.reserved = True

    pinfo: Dict[int, PinctrlInfo] = {}
    live_mux: Dict[int, LiveMuxState] = {}
    hw_functions: Dict[int, List[str]] = {}

    pdir = find_pinctrl_debug_dir(chip.label)
    if pdir:
        full_mux = parse_pinmux_full(pdir)
        confs    = parse_pinconf(pdir)
        hw_functions = parse_hw_functions(pdir)

        for off in range(chip.ngpio):
            pull, ds = confs.get(off, ("unknown", "unknown"))
            lms = full_mux.get(off)
            func = lms.function if lms else "unknown"
            pinfo[off] = PinctrlInfo(func, pull, ds)

        live_mux = full_mux
    else:
        for off in range(chip.ngpio):
            pinfo[off] = PinctrlInfo()

    egpio_pins    = _find_egpio_pins(hw_functions)
    lpass_claimed = _find_lpass_claimed_pins(RUNNING_FDT, PINCTRL_FDT_NODE,
                                             chip.ngpio)

    return PintoolDB(chip, lines, pinfo, reserved,
                     live_mux=live_mux, hw_functions=hw_functions,
                     egpio_pins=egpio_pins, lpass_claimed_pins=lpass_claimed)


def _build_db_offline(dtb_path: str,
                      chip_db_override: str = None) -> 'PintoolDB':
    """Build PintoolDB from a user-supplied DTB file without any live-system access.

    Offline counterpart to build_db().  Sets the global PINCTRL_FDT_NODE and
    NAMED_DTB_PATH so that all downstream helpers (apply_persistent, etc.) work
    with the user-supplied DTB rather than the live-system paths.

    Returns a PintoolDB with live_mux={} and GpioLine.direction='unknown'.
    All downstream code is mode-agnostic; offline banners are added in view_pin().

    Tests (pintool-test-plan.md):
      OF-01 — Offline view gpio126: eGPIO section shown; LPASS LPI subnode named.
      OF-02 — Offline view gpio148: eGPIO-capable but not LPASS-claimed; "safe" msg.
      OF-03 — Offline configure gpio126 --function gpio: blocked (LPASS-claimed).
      OF-04 — Offline configure gpio126 --function egpio: allowed with warning.
      OF-05 — Offline configure gpio126 --direction output --save: gpio-hog blocked.
      OF-06 — Offline view gpio52: no eGPIO section (non-egpio pin).
      OF-07 — Offline view (no pin): compact table with named GPIOs from DTB.
      OF-08 — _check_offline_tools() called by main() before this function; ensures
              exit 1 if dtc/fdtget/fdtput are missing.
    """
    global PINCTRL_FDT_NODE, NAMED_DTB_PATH

    # Step 1: discover and lock in the TLMM pinctrl node
    tlmm_node = _discover_tlmm_node_from_dtb(dtb_path)
    PINCTRL_FDT_NODE = tlmm_node

    # Step 2: read the compatible string (used as hw_db lookup key)
    cr = _run(["fdtget", dtb_path, tlmm_node, "compatible"])
    tlmm_compat = cr.stdout.strip() if cr.returncode == 0 else "unknown"

    # Step 3: GPIO count
    ngpios = _ngpios_from_dtb(dtb_path, tlmm_node)

    # Step 4: gpio-line-names (reuses existing function; PINCTRL_FDT_NODE is set)
    raw_names = _fdtget_gpio_line_names(dtb_path)
    names: List[str] = raw_names if raw_names else []

    # Step 5: reserved offsets (reuses existing function + dtb_path param)
    reserved = get_reserved_offsets(dtb_path=dtb_path)

    # Step 6: build GpioLine list — direction/value/consumer are unknown offline
    lines: List[GpioLine] = []
    reserved_set = set(reserved)
    for off in range(ngpios):
        name = names[off] if off < len(names) else ''
        lines.append(GpioLine(offset=off, name=name,
                               direction='unknown', active_low=False,
                               consumer='', used=False, kernel_held=False,
                               reserved=(off in reserved_set)))

    # Step 7: DTB pinctrl groups (reuses existing get_dtb_pinctrl_groups via decompile)
    # pinfo is built lazily — view_pin() calls get_dtb_pinctrl_groups() per pin.
    # Build PinctrlInfo from function only (no live pull/ds in offline mode).
    pinfo: Dict[int, PinctrlInfo] = {off: PinctrlInfo() for off in range(ngpios)}

    # Step 8: hardware function table from hw_db or --chip-db
    hw_functions = _load_hw_db(tlmm_compat, chip_db_override)
    if hw_functions is None:
        print(f"NOTE: No hw_db entry for '{tlmm_compat}'.")
        print(f"  Function validation and eGPIO detection are unavailable.")
        print(f"  To enable: run scripts/gen_hw_db.py on pinctrl-<chip>.c,")
        print(f"             or pass --chip-db <path> on each invocation.")
        hw_functions = {}

    # Step 9–10: eGPIO and LPASS LPI detection (reuse Section 13 helpers)
    egpio_pins    = _find_egpio_pins(hw_functions)
    lpass_claimed = _find_lpass_claimed_pins(dtb_path, tlmm_node, ngpios)

    # Step 11: ChipInfo sentinel
    chip = ChipInfo(chip_name='offline', dev_path='',
                    base=0, ngpio=ngpios, label=tlmm_compat)

    # Redirect writes to the user-supplied DTB (apply_persistent uses NAMED_DTB_PATH)
    NAMED_DTB_PATH = dtb_path

    return PintoolDB(chip, lines, pinfo, reserved,
                     live_mux={},
                     hw_functions=hw_functions,
                     egpio_pins=egpio_pins,
                     lpass_claimed_pins=lpass_claimed)


# ── GPIO value ─────────────────────────────────────────────────────────────────

def read_gpio_value(chip: ChipInfo, offset: int) -> Optional[int]:
    """Read current logical value of a GPIO (0 or 1)."""
    global_num = chip.base + offset
    sysfs_val = f"{GPIO_CLASS_DIR}/gpio{global_num}/value"
    if os.path.exists(sysfs_val):
        try:
            return int(open(sysfs_val).read().strip())
        except Exception:
            pass
    r = _run(["gpioget", "--bias=as-is", chip.dev_path, str(offset)])
    if r.returncode == 0:
        try:
            return int(r.stdout.strip())
        except ValueError:
            pass
    return None


# ── View ───────────────────────────────────────────────────────────────────────

def view_all(db: PintoolDB):
    """Print compact table of all noteworthy GPIOs (named, used, or reserved)."""
    print()
    print(f"  {'GPIO':>4}  {'Name':<26}  {'Dir':<4}  {'Function':<16}  {'MUX owner':<20}  Reserved")
    print(f"  {'─'*4}  {'─'*26}  {'─'*4}  {'─'*16}  {'─'*20}  {'─'*8}")
    shown = 0
    for line in db.lines:
        if not line.name and not line.used and not line.reserved:
            continue
        name_s  = line.name if line.name else "(unnamed)"
        dir_s   = "out" if line.direction == "output" else "inp"
        pi      = db.pinctrl_info.get(line.offset, PinctrlInfo())
        func_s  = pi.function if pi.function not in ("unknown", "") else "-"
        lms     = db.live_mux.get(line.offset)
        mux_s   = (lms.mux_owner if lms and lms.mux_claimed else "-")
        res_s   = "RESERVED" if line.reserved else ""
        print(f"  {line.offset:>4}  {name_s:<26}  {dir_s:<4}  {func_s:<16}  {mux_s:<20}  {res_s}")
        shown += 1
    if shown == 0:
        print("  (no named, used, or reserved GPIOs found)")
    print()
    print(f"  Chip: {db.chip.chip_name}  label: {db.chip.label}  "
          f"total lines: {db.chip.ngpio}  base: {db.chip.base}")
    print()


def view_pin(db: PintoolDB, offset: int):
    """Print detailed information for a single GPIO.

    Design §5.5: adds offline-mode banners throughout the output.
    The 'offline' flag gates every section that requires live kernel access:
      • Section 1 (GPIO subsystem): direction/value/consumer/active-polarity lines
        are replaced with "(offline — not available)" banners.
      • Section 2 (Live kernel state): MUX owner replaced with "(offline — not available)".
      • Section 4 (Hardware capabilities): hw_db hint shown instead of debugfs hint.
      • Current pull/drive-strength lines (from live pinconf) are suppressed.
    Section 3 (eGPIO / LPASS LPI status) and the DTB configuration section are
    fully functional in offline mode — they derive from the DTB, not the kernel.

    Tests (pintool-test-plan.md):
      V-02  — Four-section output for gpio52 (live); all sections present and correct.
      V-06  — Live state section not suppressed when debugfs is available.
      V-07  — No duplicate NOTE messages; _active_dtb_path() called once per view.
      EG-01 — No '[eGPIO / LPASS LPI status]' section for gpio95 on IQ-8275.
      EG-03 — Section present and correct for gpio126 on SA8775P (pending device).
      OF-01 — Offline view gpio126: eGPIO section shown; Section 1/2 show banners.
      OF-02 — Offline view gpio148: "safe to configure via TLMM" message shown.
      OF-06 — Offline view gpio52: no eGPIO section; Sections 1/2 show banners.
    """
    line = db.get_by_offset(offset)
    if line is None:
        print(f"ERROR: GPIO {offset} not found (valid range 0–{db.chip.ngpio - 1})")
        return

    pi   = db.pinctrl_info.get(offset, PinctrlInfo())
    lms  = db.live_mux.get(offset)
    hwf  = db.hw_functions.get(offset, [])
    name_part = f" ({line.name})" if line.name else ""
    sep = "─" * 56
    offline = bool(OFFLINE_DTB_PATH)

    print()
    print(f"  GPIO {offset:>4}{name_part}")
    if offline:
        print(f"  [offline mode — {OFFLINE_DTB_PATH}]")
    print(f"  {sep}")

    # ── Section 1: GPIO subsystem ───────────────────────────────────────────────
    print(f"  [GPIO subsystem]")
    if offline:
        print(f"  {'Direction:':<28} (offline — not available)")
        print(f"  {'Value:':<28} (offline — not available)")
        print(f"  {'Consumer:':<28} (offline — not available)")
        print(f"  {'In use:':<28} (offline — not available)")
    else:
        val  = read_gpio_value(db.chip, offset)
        val_s = f"{'high' if val else 'low'} ({val})" if val is not None else "unknown"
        print(f"  {'Direction:':<28} {line.direction}")
        print(f"  {'Value:':<28} {val_s}")
        print(f"  {'Consumer:':<28} {line.consumer if line.consumer else 'unused'}")
        print(f"  {'In use:':<28} {'yes' if line.used else 'no'}")
    print(f"  {'Reserved:':<28} {'YES — kernel-reserved' if line.reserved else 'no'}")
    if not offline:
        print(f"  {'Active polarity:':<28} {'active-low' if line.active_low else 'active-high'}")
    if DEBUG and not offline:
        print(f"  {'Kernel GPIO number:':<28} {db.chip.base + offset}  "
              f"(base {db.chip.base} + offset {offset})")

    # ── Section 2: Live kernel state ────────────────────────────────────────────
    print()
    if offline:
        print(f"  [Live kernel state]")
        print(f"  {'MUX owner:':<28} (offline — not available)")
    else:
        print(f"  [Live kernel state  (debugfs pinmux-pins)]")
        debugfs_ok = bool(db.live_mux)  # non-empty means debugfs was readable
        if not debugfs_ok:
            print(f"  {'MUX owner:':<28} (debugfs not available — run with sudo)")
        elif lms is None:
            print(f"  {'MUX owner:':<28} (pin not found in pinmux-pins)")
        else:
            mux_s  = lms.mux_owner if lms.mux_claimed else "(unclaimed)"
            gpio_s = lms.gpio_owner if lms.gpio_claimed else "(unclaimed)"
            print(f"  {'MUX owner:':<28} {mux_s}")
            print(f"  {'GPIO line owner:':<28} {gpio_s}")
            print(f"  {'Active function:':<28} {lms.function}")
            print(f"  {'Active group:':<28} {lms.group if lms.group else '-'}")

    # ── Section 3: eGPIO / LPASS LPI status ────────────────────────────────────
    if offset in db.egpio_pins:
        print()
        print(f"  [eGPIO / LPASS LPI status]")
        classification = db.egpio_pins[offset]
        extra = " (also has TLMM alternate functions)" if classification == 'egpio_plus' else ""
        print(f"  {'eGPIO-capable pad:':<28} yes{extra}")
        if offset in db.lpass_claimed_pins:
            subnode = db.lpass_claimed_pins[offset]
            print(f"  {'DTB claim:':<28} LPASS LPI subnode '{subnode}'")
            print(f"  {'':28} WARNING: TLMM configuration of this pad has no "
                  f"effect while LPASS LPI owns it.")
        else:
            print(f"  {'DTB claim:':<28} none — safe to configure via TLMM")

    # ── Section 4: Hardware capabilities ───────────────────────────────────────
    print()
    print(f"  [Hardware capabilities  (silicon — pinmux-functions)]")
    if not db.hw_functions:
        if offline:
            print(f"  {'Supported functions:':<28} (hw_db not found — use --chip-db or run gen_hw_db.py)")
        else:
            print(f"  {'Supported functions:':<28} (debugfs not available — run with sudo)")
    elif not hwf:
        print(f"  {'Supported functions:':<28} (GPIO {offset} not in pinmux-functions)")
    else:
        print(f"  {'Supported functions:':<28} {', '.join(hwf)}")
        if len(hwf) == 1 and hwf[0] == 'gpio':
            print(f"  {'':28} NOTE: gpio-only — no QUP/serial engine path in silicon")

    # ── Section 4: DTB configuration ───────────────────────────────────────────
    print()
    dtb_path = _active_dtb_path()
    print(f"  [DTB configuration  ({dtb_path})]")
    dtb_groups = get_dtb_pinctrl_groups(offset, dtb_path)
    if dtb_groups:
        for grp in dtb_groups:
            print(f"  {'Node:':<28} {grp['node']}")
            print(f"  {'  function:':<28} {grp['function']}")
            print(f"  {'  pull:':<28} {grp['pull'] or '(not set)'}")
            print(f"  {'  drive-strength:':<28} {grp['drive_strength'] or '(not set)'}")
            if len(dtb_groups) > 1:
                print()
    else:
        print(f"  No pinctrl subnodes configure gpio{offset}")
    if not offline:
        print(f"  {'Current pull (live hw):':<28} {pi.pull}")
        print(f"  {'Current drive-strength:':<28} {pi.drive_strength}")

    # ── Consistency warnings ────────────────────────────────────────────────────
    warnings: List[str] = []
    for grp in dtb_groups:
        fn = grp['function']
        if fn and fn != 'gpio' and hwf and fn not in hwf:
            warnings.append(
                f"DTB node '{grp['node']}' requests function '{fn}' "
                f"but silicon only supports: {', '.join(hwf)}")
    if lms and lms.mux_claimed and lms.function not in ('gpio', 'unknown') and hwf and lms.function not in hwf:
        warnings.append(
            f"Live kernel function '{lms.function}' is not in silicon "
            f"function table — possible driver/DTB mismatch")

    if warnings:
        print()
        print(f"  [Consistency warnings]")
        for w in warnings:
            print(f"  WARNING: {w}")

    print()


# ── Live configuration ─────────────────────────────────────────────────────────

def configure_live(db: PintoolDB, offset: int,
                   direction: Optional[str], value: Optional[int]):
    """Set GPIO direction/value via sysfs. GPIO stays exported after exit."""
    _require_root()

    if direction is None and value is None:
        print("ERROR: Specify --direction and/or --value for a live change.")
        return

    line = db.get_by_offset(offset)
    if line is None:
        print(f"ERROR: GPIO {offset} not found.")
        return

    if line.reserved:
        print(f"WARNING: GPIO {offset} ({line.name}) is kernel-reserved.")
        if input("  Configure anyway? [y/N] ").strip().lower() != 'y':
            print("  Aborted.")
            return

    global_num = db.chip.base + offset
    export_path = f"{GPIO_CLASS_DIR}/gpio{global_num}"

    if not os.path.exists(export_path):
        try:
            with open(f"{GPIO_CLASS_DIR}/export", 'w') as f:
                f.write(str(global_num))
        except OSError as e:
            print(f"ERROR: Cannot export GPIO {global_num}: {e}")
            print("  The GPIO may be owned by a kernel driver.")
            return

    if direction:
        try:
            with open(f"{export_path}/direction", 'w') as f:
                f.write(direction)
            print(f"  GPIO {offset}: direction → {direction}")
        except OSError as e:
            print(f"ERROR: Cannot set direction: {e}")
            return

    if value is not None:
        cur_dir = open(f"{export_path}/direction").read().strip() if \
                  os.path.exists(f"{export_path}/direction") else direction
        if cur_dir != "out":
            print(f"  NOTE: GPIO {offset} direction is '{cur_dir}'; "
                  "value write may be ignored.")
        try:
            with open(f"{export_path}/value", 'w') as f:
                f.write(str(value))
            print(f"  GPIO {offset}: value → {value}")
        except OSError as e:
            print(f"ERROR: Cannot set value: {e}")
            return

    print(f"  GPIO {global_num} (offset {offset}) is now exported and held.")


# ── DTB / DTS helpers ──────────────────────────────────────────────────────────

def _active_dtb_path() -> str:
    """Return the DTB path to read from.

    In offline mode: returns OFFLINE_DTB_PATH (the user-supplied DTB).
    In live mode: NAMED_DTB_PATH if present, then any pintool-named-*.dtb,
    else RUNNING_FDT.

    Tests (pintool-test-plan.md):
      D-02 — DTB configuration section header shows pintool-named-*.dtb path, not a
             hardcoded filename; this function supplies that path to view_pin().
      V-07 — No duplicate NOTE messages: view_pin() calls this function exactly once
             per invocation (result passed to get_dtb_pinctrl_groups()); a prior
             regression called it twice, producing two NOTE: lines.
    """
    if OFFLINE_DTB_PATH:
        return OFFLINE_DTB_PATH
    if os.path.exists(NAMED_DTB_PATH):
        return NAMED_DTB_PATH
    # Look for any pintool-managed named DTB (e.g. left over from a rename or migration)
    others = sorted(glob.glob("/boot/pintool-named-*.dtb"))
    if others:
        path = others[-1]
        print(f"  NOTE: Using existing named DTB: {path}")
        return path
    print(f"  NOTE: {NAMED_DTB_PATH} not found — using running FDT as base.")
    return RUNNING_FDT


def backup_dtb() -> Optional[str]:
    """Backup current DTB before writing.

    In offline mode: backs up to a 'pintool-backups/' subdirectory next to the
    user-supplied DTB; no root required.
    In live mode: backs up to BACKUP_DIR (/boot/pintool-backups/); requires root.

    Tests (pintool-test-plan.md):
      C-02, C-03 — Live configure + rollback: a backup must be created in
                   /boot/pintool-backups/ before the DTB is written; rollback
                   restores it.
      OF-04 — Offline configure --function egpio --save: backup created next to the
              user-supplied DTB (not in /boot/), without requiring root.
    """
    if not OFFLINE_DTB_PATH:
        _require_root()
    src = _active_dtb_path()
    if OFFLINE_DTB_PATH:
        backup_dir = os.path.join(os.path.dirname(os.path.abspath(src)), "pintool-backups")
    else:
        backup_dir = BACKUP_DIR
    os.makedirs(backup_dir, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = os.path.join(backup_dir, f"named-{ts}.dtb")
    try:
        shutil.copy2(src, dst)
        print(f"  Backup: {dst}")
        return dst
    except OSError as e:
        print(f"ERROR: Cannot create backup: {e}")
        return None


def decompile_dtb(dtb_path: str) -> Optional[str]:
    """Decompile a DTB file to DTS text. Returns text or None on error."""
    _check_dtc()
    r = _run(["dtc", "-I", "dtb", "-O", "dts", "-q", dtb_path])
    if r.returncode != 0:
        print(f"ERROR: dtc decompile failed:\n{r.stderr[:500]}")
        return None
    return r.stdout


def compile_dts(dts: str, out_dtb: str) -> bool:
    """Compile DTS text to out_dtb. Returns True on success."""
    _check_dtc()
    with tempfile.NamedTemporaryFile(suffix=".dts", mode='w', delete=False) as tf:
        tf.write(dts)
        tmp = tf.name
    try:
        r = _run(["dtc", "-I", "dts", "-O", "dtb", "-q", "-o", out_dtb, tmp])
        if r.returncode != 0:
            print(f"ERROR: dtc compile failed:\n{r.stderr[:500]}")
            return False
        return True
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _max_phandle(dts: str) -> int:
    """Return the highest phandle value found in DTS text."""
    vals = [int(v, 16) for v in re.findall(r'phandle\s*=\s*<\s*0x([0-9a-fA-F]+)\s*>', dts)]
    vals += [int(v) for v in re.findall(r'phandle\s*=\s*<\s*(\d+)\s*>', dts)
             if not v.startswith('0')]
    return max(vals) if vals else 0x1000


def _node_close_pos(dts: str, start: int) -> int:
    """Return index of '}' that closes the opening '{' found at or after `start`."""
    depth, i = 0, start
    while i < len(dts):
        if dts[i] == '{':
            depth += 1
        elif dts[i] == '}':
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _pinctrl_close(dts: str) -> int:
    m = re.search(re.escape(_pinctrl_node_name()) + r'\s*\{', dts)
    if not m:
        return -1
    return _node_close_pos(dts, m.start())


def _root_close(dts: str) -> int:
    m = re.search(r'^/\s*\{', dts, re.MULTILINE)
    if not m:
        return -1
    return _node_close_pos(dts, m.start())


def _pull_prop(pull: str) -> str:
    return {"up": "bias-pull-up", "pull-up": "bias-pull-up",
            "down": "bias-pull-down", "pull-down": "bias-pull-down",
            "none": "bias-disable"}.get(pull.lower(), "bias-disable")


# ── DTS patchers ──────────────────────────────────────────────────────────────

def patch_pinctrl_config(dts: str, offset: int,
                          pull: Optional[str],
                          ds: Optional[str],
                          func: Optional[str]) -> str:
    """
    Add a pintool_gpioN_cfg sub-node inside the pinctrl node and
    a simple-mfd root node to apply it at boot.
    """
    ph = _max_phandle(dts) + 1
    node = f"pintool_gpio{offset}_cfg"
    dev  = f"pintool-pinconfig-gpio{offset}"

    props = [f'\t\t\tpins = "gpio{offset}";',
             f'\t\t\tfunction = "{func if func else "gpio"}";']
    if pull:
        props.append(f'\t\t\t{_pull_prop(pull)};')
    if ds:
        m = re.search(r'\d+', str(ds))
        if m:
            props.append(f'\t\t\tdrive-strength = <{m.group()}>;')
    props.append(f'\t\t\tphandle = <0x{ph:04x}>;')

    cfg_block = (f"\n\t\t{node} {{\n" +
                 "\n".join(props) + "\n\t\t};\n")

    dev_block = (f"\n\t{dev} {{\n"
                 f"\t\tcompatible = \"simple-mfd\";\n"
                 f"\t\tstatus = \"okay\";\n"
                 f"\t\tpinctrl-names = \"default\";\n"
                 f"\t\tpinctrl-0 = <0x{ph:04x}>;\n"
                 f"\t}};\n")

    pc = _pinctrl_close(dts)
    if pc < 0:
        print(f"  WARNING: {_pinctrl_node_name()} not found in DTS — skipping config node.")
        return dts
    dts = dts[:pc] + cfg_block + "\t" + dts[pc:]

    rc = _root_close(dts)
    if rc < 0:
        print("  WARNING: root node not found — skipping boot device node.")
        return dts
    return dts[:rc] + dev_block + dts[rc:]


def patch_gpio_hog(dts: str, offset: int, direction: str,
                   value: Optional[int]) -> str:
    """Add a gpio-hog inside the pinctrl node for persistent direction/value."""
    if direction == "output":
        state = "output-high;" if (value is not None and value != 0) else "output-low;"
    else:
        state = "input;"

    node = (f"\n\t\tpintool-gpio{offset}-hog {{\n"
            f"\t\t\tgpio-hog;\n"
            f"\t\t\tgpios = <{offset} 0>;\n"
            f"\t\t\t{state}\n"
            f"\t\t\tline-name = \"pintool-gpio{offset}\";\n"
            f"\t\t}};\n")

    pc = _pinctrl_close(dts)
    if pc < 0:
        print(f"  WARNING: {_pinctrl_node_name()} not found — skipping gpio-hog.")
        return dts
    return dts[:pc] + node + "\t" + dts[pc:]


def patch_pinctrl_state(dts: str, offset: int, state_name: str) -> str:
    """
    Add a root node that activates a named pinctrl state on boot.
    Searches DTS for an existing pinctrl-names entry containing state_name
    to find the associated phandle.
    """
    # Find any pinctrl-names/pinctrl-N pair referencing state_name
    pat = re.compile(
        r'pinctrl-names\s*=\s*"([^"]*)"[^;]*;'
        r'.*?pinctrl-0\s*=\s*<(0x[0-9a-fA-F]+|\d+)>',
        re.DOTALL
    )
    state_phandle = None
    for m in pat.finditer(dts):
        names = [n.strip() for n in m.group(1).split(',')]
        # check if state_name is in the names list (DTS strings may be comma/null-sep)
        if any(state_name in nm for nm in names):
            ph_str = m.group(2)
            state_phandle = int(ph_str, 16) if ph_str.startswith('0x') else int(ph_str)
            break

    if state_phandle is None:
        print(f"  WARNING: No existing pinctrl state '{state_name}' found for GPIO {offset}.")
        print("  Skipping pinctrl-state change.")
        return dts

    ph = _max_phandle(dts) + 1
    node = (f"\n\tpintool-state-gpio{offset} {{\n"
            f"\t\tcompatible = \"simple-mfd\";\n"
            f"\t\tstatus = \"okay\";\n"
            f"\t\tpinctrl-names = \"{state_name}\";\n"
            f"\t\tpinctrl-0 = <0x{state_phandle:04x}>;\n"
            f"\t\tphandle = <0x{ph:04x}>;\n"
            f"\t}};\n")

    rc = _root_close(dts)
    if rc < 0:
        print("  WARNING: root node not found — skipping state node.")
        return dts
    return dts[:rc] + node + dts[rc:]


def _fdtget_gpio_line_names(dtb_path: str) -> Optional[List[str]]:
    """Read gpio-line-names stringlist from a DTB via fdtget.

    Two encoding pitfalls this function must handle:

    1. On this device fdtget without -t outputs the property as space-separated
       decimal byte values (0-255) rather than decoded strings.

    2. After one fdtput -t s write the property changes to a proper FDT
       stringlist; fdtget then outputs space-separated strings.  Using
       output.split() (which splits on any whitespace run) silently drops
       empty entries (consecutive spaces produced by unnamed GPIOs such as
       gpio4, gpio9, gpio15…), shifting all subsequent indices.

    Fix: try 'fdtget -t s' first — it forces string interpretation regardless
    of how the property is stored, and emits one space between each entry so
    empty entries appear as consecutive spaces.  Splitting on a single space
    character preserves those empty tokens.
    """
    # Primary path: -t s works for both raw-byte and proper-stringlist storage.
    # fdtget prints: "str0 str1  str3 ...\n"  (double-space = empty entry)
    # rstrip('\n') avoids stripping a meaningful trailing space that would
    # signal an empty last entry; split(' ') keeps empty tokens intact.
    r = subprocess.run(
        ['fdtget', '-t', 's', dtb_path, PINCTRL_FDT_NODE, 'gpio-line-names'],
        capture_output=True, text=True
    )
    if r.returncode == 0 and r.stdout:
        return r.stdout.rstrip('\n').split(' ')

    # Fallback: no -t flag (original decimal byte-array format)
    r = subprocess.run(
        ['fdtget', dtb_path, PINCTRL_FDT_NODE, 'gpio-line-names'],
        capture_output=True, text=True
    )
    if r.returncode != 0:
        return None
    output = r.stdout.strip()
    if not output:
        return []
    tokens = output.split()
    # Decimal byte-array: every token is an integer 0-255
    if tokens and all(t.isdigit() and int(t) <= 255 for t in tokens):
        nums = list(map(int, tokens))
        strings: List[str] = []
        current: List[int] = []
        for n in nums:
            if n == 0:
                strings.append(bytes(current).decode('utf-8', errors='replace'))
                current = []
            else:
                current.append(n)
        if current:
            strings.append(bytes(current).decode('utf-8', errors='replace'))
        return strings
    # String output without -t: still use split(' ') to preserve empty entries
    return output.rstrip('\n').split(' ')


def _fdtput_gpio_line_names(dtb_path: str, strings: List[str]) -> bool:
    """Write gpio-line-names stringlist to a DTB in-place via fdtput -t s."""
    r = subprocess.run(
        ['fdtput', '-t', 's', dtb_path, PINCTRL_FDT_NODE, 'gpio-line-names'] + strings,
        capture_output=True, text=True
    )
    if r.returncode != 0:
        print(f"  ERROR: fdtput gpio-line-names failed: {r.stderr[:300]}")
        return False
    return True


# ── GRUB devicetree management ─────────────────────────────────────────────────

def _find_grub_cfg() -> Optional[str]:
    for p in GRUB_CFG_PATHS:
        if os.path.exists(p):
            return p
    return None


def _grub_has_devicetree() -> bool:
    """Return True if grub.cfg already references our named DTB via devicetree."""
    cfg = _find_grub_cfg()
    if not cfg:
        return False
    try:
        content = open(cfg).read()
        return "devicetree" in content and os.path.basename(NAMED_DTB_PATH) in content
    except OSError:
        return False


def _patch_grub_cfg() -> bool:
    """
    Replace any existing pintool 'devicetree' lines in grub.cfg with a fresh
    'devicetree <NAMED_DTB_PATH>' line after every initrd line.
    Creates a timestamped backup of grub.cfg first.
    Returns True if grub.cfg was patched (or already had the correct line).
    """
    cfg = _find_grub_cfg()
    if not cfg:
        print("  WARNING: grub.cfg not found — cannot patch GRUB automatically.")
        print(f"  Add the following line manually after each 'initrd' line in {GRUB_CFG_PATHS[0]}:")
        print(f"    devicetree {NAMED_DTB_PATH}")
        return False

    try:
        content = open(cfg).read()
    except OSError as e:
        print(f"  WARNING: Cannot read {cfg}: {e}")
        return False

    dtb_cmd = f"devicetree {NAMED_DTB_PATH}"

    # Remove all pre-existing pintool-managed devicetree lines (any path under /boot/)
    # so we don't accumulate stale lines when the named DTB is renamed.
    cleaned = re.sub(r'[ \t]+devicetree[ \t]+/boot/\S+\n?', '', content)

    if dtb_cmd in cleaned:
        return True  # already up-to-date after strip

    # Backup grub.cfg before editing
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = cfg + f".pintool-{ts}"
    try:
        shutil.copy2(cfg, bak)
    except OSError as e:
        print(f"  WARNING: Cannot backup {cfg}: {e}")
        return False

    # Insert 'devicetree ...' after each 'initrd /boot/...' line, preserving indentation
    def _after_initrd(m: re.Match) -> str:
        return m.group(0) + f"\n{m.group(1)}{dtb_cmd}"

    patched = re.sub(
        r'^([ \t]+)initrd[ \t]+/boot/\S+',
        _after_initrd,
        cleaned,
        flags=re.MULTILINE,
    )

    if patched == cleaned:
        print(f"  WARNING: No 'initrd /boot/...' lines found in {cfg}.")
        print(f"  Add manually:  {dtb_cmd}")
        return False

    try:
        with open(cfg, 'w') as f:
            f.write(patched)
        print(f"  Patched:  {cfg}  (backup: {bak})")
        return True
    except OSError as e:
        print(f"  WARNING: Cannot write {cfg}: {e}")
        return False


def _install_grub_d_script() -> bool:
    """
    Install /etc/grub.d/09-pintool-dtb so that update-grub re-generates grub.cfg
    with the devicetree directive preserved.  The script outputs the command at
    global scope (before menuentry blocks), which GRUB evaluates once on startup.
    Returns True on success.
    """
    script = (
        "#!/bin/sh\n"
        "exec tail -n +3 $0\n"
        "# pintool: load named device tree\n"
        f"if [ -f {NAMED_DTB_PATH} ]; then\n"
        f"  echo 'devicetree {NAMED_DTB_PATH}'\n"
        "fi\n"
    )
    try:
        with open(GRUB_D_SCRIPT, 'w') as f:
            f.write(script)
        os.chmod(GRUB_D_SCRIPT, 0o755)
        print(f"  Installed: {GRUB_D_SCRIPT}")
        return True
    except OSError as e:
        print(f"  WARNING: Cannot install {GRUB_D_SCRIPT}: {e}")
        print(f"  Create it manually and run 'sudo update-grub'.")
        return False


def ensure_grub_devicetree():
    """
    Idempotent: called after writing NAMED_DTB_PATH.
    If grub.cfg does not already reference our DTB:
      1. Patch grub.cfg directly (takes effect on next reboot).
      2. Install /etc/grub.d/09-pintool-dtb (survives future update-grub runs).
    """
    if _grub_has_devicetree():
        return

    print()
    print("  ── GRUB setup ──────────────────────────────────────────────────────")
    print("  grub.cfg does not yet have a 'devicetree' directive for the named DTB.")
    print("  Configuring GRUB now so the modified DTB is loaded on next boot...")
    cfg_ok   = _patch_grub_cfg()
    grub_ok  = _install_grub_d_script()

    print()
    if cfg_ok:
        print("  grub.cfg patched — the named DTB will be loaded on the NEXT reboot.")
    if grub_ok:
        print("  /etc/grub.d/09-pintool-dtb installed — the directive will survive")
        print("  kernel updates (update-grub reads this script automatically).")
    if not cfg_ok and not grub_ok:
        print(f"  ACTION REQUIRED: manually add the following line after each")
        print(f"  'initrd' line in your GRUB menu entry:")
        print(f"      devicetree {NAMED_DTB_PATH}")
    print("  ────────────────────────────────────────────────────────────────────")


# ── Hardware function validation ───────────────────────────────────────────────

def _validate_hw_function(func: str, offset: int,
                           hw_functions: Dict[int, List[str]],
                           egpio_pins: Dict[int, str] = None,
                           lpass_claimed: Dict[int, str] = None) -> bool:
    """Check that func is in the silicon function table for gpio<offset>.

    Plan §13: adds the egpio_pins and lpass_claimed parameters so that
    '--function gpio' on an LPASS-claimed eGPIO pad is blocked explicitly.
    The 'gpio' function passes the normal function-list check (it is always
    present in hw_functions), so a separate LPASS ownership check is needed.

    Also blocks --function gpio on eGPIO pads currently owned by LPASS LPI,
    which the function-list check would otherwise pass (gpio is always valid).

    Prints a clear error and returns False if the function is not supported.
    Returns True (allow) if hw_functions is empty (debugfs unavailable) or func is None.

    Tests (pintool-test-plan.md):
      C-01  — configure gpio52 --function qup1_se2: rejected (not in silicon table);
              error lists valid alternatives; DTB not modified.
      C-02  — configure gpio52 --function gpio: accepted (always valid).
      EG-04 — configure gpio126 --function gpio (SA8775P): blocked because gpio126 is
              LPASS-claimed; error names the owning LPI subnode.
      EG-08 — configure gpio126 --function qup3_se0: rejected by the function-list
              check (not in gpio126's hw_db entry).
      OF-03 — Offline configure gpio126 --function gpio: same LPASS block applies in
              offline mode (db.lpass_claimed_pins populated from user DTB).
    """
    if egpio_pins is None:
        egpio_pins = {}
    if lpass_claimed is None:
        lpass_claimed = {}

    if not func:
        return True
    if func == 'gpio':
        if offset in lpass_claimed:
            subnode = lpass_claimed[offset]
            print(f"ERROR: gpio{offset} is an eGPIO pad currently owned by "
                  f"LPASS LPI subnode '{subnode}'.")
            print(f"  Use --function egpio to keep LPASS LPI ownership, or "
                  f"remove the LPASS LPI subnode from the DTB first.")
            return False
        return True

    hwf = hw_functions.get(offset, [])
    if not hwf:
        return True  # cannot verify — allow but don't block
    if func in hwf:
        return True

    print(f"ERROR: Function '{func}' is not supported by GPIO {offset} in silicon.")
    print(f"  Supported functions for gpio{offset}: {', '.join(hwf)}")
    if len(hwf) == 1 and hwf[0] == 'gpio':
        print(f"  This GPIO has no QUP/serial engine path — only 'gpio' is available.")
    else:
        print(f"  Choose one of: {', '.join(hwf)}")
    return False


# ── Persistent apply ───────────────────────────────────────────────────────────

def apply_persistent(changes: List[Dict],
                      hw_functions: Optional[Dict[int, List[str]]] = None) -> bool:
    """
    Compile a list of DTS changes into NAMED_DTB_PATH.
    Always backs up before modifying. Returns True on success.

    Each change dict: {'type': 'pinctrl'|'hog'|'pinctrl_state'|'rename', 'gpio': N, ...}

    Rename changes are applied directly with fdtput rather than through dtc
    text decompilation, because some dtc versions silently omit gpio-line-names
    from the decompiled DTS.  This also protects gpio-line-names from being lost
    during a dtc decompile/recompile cycle for other change types.
    """
    if not changes:
        print("  No persistent changes to apply.")
        return True

    # Validate all function requests against silicon capabilities before writing
    hwf = hw_functions or {}
    for c in changes:
        if c['type'] == 'pinctrl' and c.get('function'):
            if not _validate_hw_function(c['function'], c['gpio'], hwf):
                return False

    # Design §5.2 / Tests: C-01 rejects bad function before this root check is
    # reached; C-02/C-03 (live) require root; OF-03/OF-04/OF-05 (offline) do not.
    if not OFFLINE_DTB_PATH:
        _require_root()

    src = _active_dtb_path()
    if backup_dtb() is None:
        return False

    rename_changes = [c for c in changes if c['type'] == 'rename']
    dts_changes    = [c for c in changes if c['type'] != 'rename']

    if dts_changes:
        _check_dtc()

        # Snapshot gpio-line-names BEFORE dtc decompile, which may drop the property
        saved_names = _fdtget_gpio_line_names(src)

        dts = decompile_dtb(src)
        if dts is None:
            return False

        for c in dts_changes:
            g = c['gpio']
            if c['type'] == 'pinctrl':
                dts = patch_pinctrl_config(dts, g, c.get('pull'),
                                            c.get('drive_strength'), c.get('function'))
            elif c['type'] == 'hog':
                dts = patch_gpio_hog(dts, g, c.get('direction', 'input'), c.get('value'))
            elif c['type'] == 'pinctrl_state':
                dts = patch_pinctrl_state(dts, g, c.get('state_name', 'default'))

        with tempfile.NamedTemporaryFile(suffix=".dtb", delete=False) as tf:
            tmp_dtb = tf.name
        try:
            if not compile_dts(dts, tmp_dtb):
                print(f"ERROR: Compile failed. Backup is in {BACKUP_DIR}/")
                try:
                    os.unlink(tmp_dtb)
                except OSError:
                    pass
                return False

            # Restore gpio-line-names if dtc dropped them
            if saved_names and _fdtget_gpio_line_names(tmp_dtb) is None:
                if not _fdtput_gpio_line_names(tmp_dtb, saved_names):
                    print("  WARNING: Could not restore gpio-line-names to new DTB.")

            shutil.move(tmp_dtb, NAMED_DTB_PATH)
        except OSError as e:
            print(f"ERROR: Cannot write {NAMED_DTB_PATH}: {e}")
            try:
                os.unlink(tmp_dtb)
            except OSError:
                pass
            return False
    else:
        # No dtc changes — ensure NAMED_DTB_PATH exists before we rename in it
        if not os.path.exists(NAMED_DTB_PATH):
            shutil.copy2(src, NAMED_DTB_PATH)

    # Apply renames: read once → patch all in memory → write once.
    # Reading inside the loop was the root cause of encoding failures: the first
    # fdtput changes the on-disk format from raw-bytes to a proper stringlist,
    # so every subsequent fdtget in the same loop returned data in a different
    # encoding that the old parsing code mis-handled, shifting indices.
    if rename_changes:
        strings = _fdtget_gpio_line_names(NAMED_DTB_PATH)
        if strings is None:
            print("  ERROR: Cannot read gpio-line-names from DTB.")
        else:
            pending: Dict[int, tuple] = {}   # offset → (old_name, new_name)
            for c in rename_changes:
                g        = c['gpio']
                new_name = c.get('new_name', '')
                if g >= len(strings):
                    print(f"  WARNING: gpio-line-names has {len(strings)} entries; "
                          f"gpio{g} out of range.")
                    continue
                pending[g] = (strings[g], new_name)
                strings[g] = new_name

            if pending:
                if _fdtput_gpio_line_names(NAMED_DTB_PATH, strings):
                    for g, (old, new) in pending.items():
                        print(f"  Renamed gpio{g}: '{old}' → '{new}'")
                else:
                    print("  ERROR: fdtput rename failed.")

    # Post-write verification
    if rename_changes:
        verified = _fdtget_gpio_line_names(NAMED_DTB_PATH)
        if verified:
            all_ok = True
            for c in rename_changes:
                g        = c['gpio']
                expected = c.get('new_name', '')
                actual   = verified[g] if g < len(verified) else None
                if actual != expected:
                    print(f"  VERIFY FAIL: gpio{g} expected '{expected}', got '{actual}'")
                    all_ok = False
                else:
                    print(f"  VERIFY OK:   gpio{g} = '{actual}'")
            if not all_ok:
                print("  WARNING: Some renames did not apply correctly.")

    print(f"  Written: {NAMED_DTB_PATH}")
    if not OFFLINE_DTB_PATH:
        ensure_grub_devicetree()
        print("  Reboot to activate persistent changes.")
    else:
        print("  Offline DTB updated. Transfer to target device and reboot to activate.")
    return True


# ── Rollback ───────────────────────────────────────────────────────────────────

def do_rollback():
    """Restore the most recent DTB backup.

    Design §5.6: in offline mode the backup directory is a 'pintool-backups/'
    subdirectory next to the user-supplied DTB (not /boot/pintool-backups/),
    and no root is required.  In live mode the existing BACKUP_DIR and root
    requirement are unchanged.

    Tests (pintool-test-plan.md):
      C-02 — Live configure --function gpio --save followed by rollback: backup
             restored from /boot/pintool-backups/; view after rollback shows no
             new DTB node.
      C-03 — Live configure --function qup1_se5 --save followed by rollback:
             same backup-and-restore flow on a different function.
      OF-04 — Offline configure --function egpio --save followed by rollback:
              backup directory is next to the test DTB, not /boot/; no root needed.
    """
    if OFFLINE_DTB_PATH:
        # Offline: backups live next to the user-supplied DTB; root not needed.
        backup_dir = os.path.join(os.path.dirname(os.path.abspath(OFFLINE_DTB_PATH)),
                                  "pintool-backups")
        target = OFFLINE_DTB_PATH
    else:
        _require_root()
        backup_dir = BACKUP_DIR
        target = NAMED_DTB_PATH

    if not os.path.isdir(backup_dir):
        print(f"No backups found in {backup_dir}.")
        return
    backups = sorted(glob.glob(os.path.join(backup_dir, "named-*.dtb")))
    if not backups:
        print(f"No backup files found in {backup_dir}.")
        return
    latest = backups[-1]
    print(f"  Restoring: {latest}")
    if os.path.exists(target):
        backup_dtb()
    shutil.copy2(latest, target)
    print(f"  Rolled back to {latest}")
    print("  Reboot to activate." if not OFFLINE_DTB_PATH else
          "  Transfer to target device and reboot to activate.")


def do_grub_setup():
    """Ensure GRUB loads the named DTB; migrate an old-style named DTB if needed.

    Safe to run repeatedly — idempotent if GRUB is already configured correctly.
    Also handles migration from an older pintool-managed DTB with a different name.
    """
    _require_root()

    # Migration: if the new named DTB doesn't exist but another pintool-managed
    # DTB does (e.g. from an older version that used a board-specific filename),
    # copy it over so we don't lose previous changes.
    if not os.path.exists(NAMED_DTB_PATH):
        # Check for any file that looks like a pintool-managed named DTB
        candidates = sorted(glob.glob("/boot/pintool-named-*.dtb")) + \
                     sorted(glob.glob("/boot/*-named.dtb"))
        if candidates:
            src = candidates[-1]
            print(f"  Migration: copying existing named DTB to new location")
            print(f"    {src}  →  {NAMED_DTB_PATH}")
            try:
                shutil.copy2(src, NAMED_DTB_PATH)
                print(f"  Copied successfully.")
            except OSError as e:
                print(f"  ERROR: Cannot copy: {e}")
                return
        else:
            # No existing named DTB — copy from running FDT so GRUB has something to load
            print(f"  No named DTB found; creating {NAMED_DTB_PATH} from running FDT.")
            try:
                shutil.copy2(RUNNING_FDT, NAMED_DTB_PATH)
            except OSError as e:
                print(f"  ERROR: Cannot copy running FDT: {e}")
                return

    # Force GRUB reconfiguration regardless of current state
    print()
    print(f"  Named DTB : {NAMED_DTB_PATH}")
    print(f"  FDT node  : {PINCTRL_FDT_NODE}")
    print()
    print("  ── GRUB setup ──────────────────────────────────────────────────────")
    cfg_ok  = _patch_grub_cfg()
    grub_ok = _install_grub_d_script()

    print()
    if cfg_ok:
        print("  grub.cfg patched — the named DTB will be loaded on the NEXT reboot.")
    if grub_ok:
        print("  /etc/grub.d/09-pintool-dtb installed — the directive will survive")
        print("  kernel updates (update-grub reads this script automatically).")
    if not cfg_ok and not grub_ok:
        print(f"  ACTION REQUIRED: manually add the following after each 'initrd' line:")
        print(f"      devicetree {NAMED_DTB_PATH}")
    print("  ────────────────────────────────────────────────────────────────────")

    if cfg_ok or grub_ok:
        print("  Reboot to activate.")


# ── CLI handlers ───────────────────────────────────────────────────────────────

def _resolve_or_exit(db: PintoolDB, spec: str) -> int:
    offset = db.resolve_pin(spec)
    if offset is None:
        print(f"ERROR: Cannot resolve pin '{spec}'.")
        print("  Accepted: GPIO number (5 / gpio5), line-name (PCIe0-WAKE), "
              "or fuzzy name.")
        sys.exit(1)
    return offset


def cli_view(args, db: PintoolDB):
    if args.pin is None:
        view_all(db)
    else:
        view_pin(db, _resolve_or_exit(db, args.pin))


def cli_configure(args, db: PintoolDB):
    """Handle the 'configure' subcommand.

    Plan §13: adds eGPIO safety guards — if the target GPIO is in both
    db.egpio_pins and db.lpass_claimed_pins, additional warnings and blocks
    are applied before any change is written.

    Design §5.3: in offline mode, '--direction/--value without --save' is
    blocked (there is no live kernel to apply it to).  Any change that
    would only take effect immediately is meaningless when there is no
    running system to modify.  Persistent (--save) changes are always
    permitted regardless of mode.

    Tests (pintool-test-plan.md):
      C-01  — Reject --function qup1_se2 on gpio52 (not in silicon table).
      C-02  — Accept --function gpio on gpio52 (always valid); DTB written.
      C-03  — Accept --function qup1_se5 --pull up --drive-strength 4 on gpio52.
      C-04  — Reject invalid --drive-strength 3 mA.
      C-05  — Rename gpio52 via --name, then clear the name.
      EG-02 — No eGPIO warning on '--function gpio' for non-egpio gpio52 (IQ-8275).
      EG-04 — Block --function gpio on LPASS-claimed gpio126 (SA8775P pending).
      EG-05 — Allow --function egpio on LPASS-claimed gpio126 with warning.
      EG-06 — Block --direction output --save (gpio-hog) on LPASS-claimed gpio126.
      EG-07 — Allow --pull none on LPASS-claimed gpio126 with a warning.
      OF-03 — Offline block --function gpio on gpio126 (LPASS-claimed in user DTB).
      OF-04 — Offline allow --function egpio --save on gpio126.
      OF-05 — Offline block --direction output --save (gpio-hog) on gpio126.
    """
    offset = _resolve_or_exit(db, args.pin)
    line = db.get_by_offset(offset)

    if line and line.reserved:
        print(f"WARNING: GPIO {offset} ({line.name}) is kernel-reserved.")
        if input("  Configure anyway? [y/N] ").strip().lower() != 'y':
            sys.exit(0)

    direction = getattr(args, 'direction', None)
    value     = int(args.value) if getattr(args, 'value', None) is not None else None
    new_name  = getattr(args, 'name', None)
    pull      = getattr(args, 'pull', None)
    ds        = getattr(args, 'drive_strength', None)
    func      = getattr(args, 'function', None)
    state     = getattr(args, 'pinctrl_state', None)
    save      = getattr(args, 'save', False)

    has_live       = direction is not None or value is not None
    has_persistent = bool((new_name is not None) or pull or ds or func or state)

    # Validate requested function against silicon capabilities before doing anything
    if func and not _validate_hw_function(func, offset, db.hw_functions,
                                           db.egpio_pins, db.lpass_claimed_pins):
        sys.exit(1)

    # eGPIO safety guards: additional checks for LPASS-claimed pads
    if offset in db.egpio_pins and offset in db.lpass_claimed_pins:
        subnode = db.lpass_claimed_pins[offset]
        if func == 'egpio':
            print(f"WARNING: gpio{offset} is already owned by LPASS LPI subnode "
                  f"'{subnode}'. Adding --function egpio via TLMM may conflict "
                  f"on reboot.")
        if has_live and save:
            print(f"ERROR: Cannot add a gpio-hog on gpio{offset} while it is "
                  f"claimed by LPASS LPI subnode '{subnode}'.")
            sys.exit(1)
        if pull or ds:
            print(f"WARNING: Pull/drive-strength settings on LPASS-claimed "
                  f"gpio{offset} may be ignored by the kernel.")

    # Offline mode: live-only operations (direction/value without --save) not supported
    if OFFLINE_DTB_PATH and has_live and not save:
        print("ERROR: --direction/--value without --save is not supported in offline mode.")
        print("  In offline mode only persistent (--save) changes can be written.")
        sys.exit(1)

    if has_live and not OFFLINE_DTB_PATH:
        configure_live(db, offset, direction, value)

    if has_persistent or (save and has_live):
        changes: List[Dict] = []
        if new_name is not None:
            changes.append({'type': 'rename', 'gpio': offset, 'new_name': new_name})
        if pull or ds or func:
            changes.append({'type': 'pinctrl', 'gpio': offset,
                             'pull': pull, 'drive_strength': ds, 'function': func})
        if state:
            changes.append({'type': 'pinctrl_state', 'gpio': offset, 'state_name': state})
        if save and has_live:
            changes.append({'type': 'hog', 'gpio': offset,
                             'direction': direction or 'input', 'value': value})
        if save:
            apply_persistent(changes, hw_functions=db.hw_functions)
        else:
            print("\n  Persistent changes queued (not saved — add --save to write DTB):")
            for c in changes:
                print(f"    {c}")
            print()

    if not has_live and not has_persistent:
        print("ERROR: No change specified. Use --direction, --value, --pull, "
              "--drive-strength, --function, or --pinctrl-state.")


def cli_rollback(_args, _db):
    do_rollback()


def cli_grub_setup(_args, _db):
    do_grub_setup()


# ── Interactive menu ───────────────────────────────────────────────────────────

def _prompt(prompt_text: str, choices=None) -> str:
    while True:
        val = input(f"  {prompt_text}: ").strip()
        if choices is None or val.lower() in choices:
            return val
        print(f"  Invalid — choose from: {', '.join(choices)}")


def _prompt_pin_interactive(db: PintoolDB) -> Optional[int]:
    spec = input("  Enter GPIO number or name (blank to cancel): ").strip()
    if not spec:
        return None
    off = db.resolve_pin(spec)
    if off is None:
        print(f"  Cannot resolve '{spec}'.")
    return off


def _prompt_opt(label: str) -> Optional[str]:
    v = input(f"  {label} (blank = skip): ").strip()
    return v or None


def _warn_reserved(line: Optional[GpioLine]) -> bool:
    """Returns False if user aborts."""
    if line and line.reserved:
        print(f"  WARNING: GPIO {line.offset} ({line.name}) is kernel-reserved.")
        return input("  Continue anyway? [y/N] ").strip().lower() == 'y'
    return True


def interactive_live(db: PintoolDB):
    off = _prompt_pin_interactive(db)
    if off is None:
        return
    if not _warn_reserved(db.get_by_offset(off)):
        return
    direction = _prompt_opt("Direction [input / output]")
    if direction and direction not in ("input", "output"):
        print("  Invalid direction.")
        return
    value_s = _prompt_opt("Value [0 / 1]")
    value = int(value_s) if value_s in ('0', '1') else None
    if direction or value is not None:
        configure_live(db, off, direction, value)
    else:
        print("  Nothing to do.")


def interactive_persistent(db: PintoolDB) -> Optional[List[Dict]]:
    """Collect persistent-change params interactively. Returns list of change dicts."""
    off = _prompt_pin_interactive(db)
    if off is None:
        return None
    if not _warn_reserved(db.get_by_offset(off)):
        return None

    line = db.get_by_offset(off)
    pi   = db.pinctrl_info.get(off, PinctrlInfo())
    lms  = db.live_mux.get(off)
    hwf  = db.hw_functions.get(off, [])

    print(f"  Current → name: {line.name or '(unnamed)'}  function: {pi.function}  "
          f"pull: {pi.pull}  drive-strength: {pi.drive_strength}")
    if lms:
        mux_s = lms.mux_owner if lms.mux_claimed else "(unclaimed)"
        print(f"  Live    → mux owner: {mux_s}  active function: {lms.function}")
    if hwf:
        print(f"  Silicon → supported functions: {', '.join(hwf)}")
        if len(hwf) == 1 and hwf[0] == 'gpio':
            print(f"  NOTE: This GPIO has no QUP/serial path in silicon — only 'gpio' is available.")
    if off in db.egpio_pins:
        if off in db.lpass_claimed_pins:
            print(f"  eGPIO  → LPASS LPI subnode '{db.lpass_claimed_pins[off]}' owns this pad.")
            print(f"           Only 'egpio' is permitted; 'gpio' will be blocked.")
        else:
            print(f"  eGPIO  → pad is not LPASS-claimed (safe to configure via TLMM).")

    new_name = _prompt_opt("New line name (blank = keep current)")
    pull     = _prompt_opt("Pull [up / down / none]")
    ds       = _prompt_opt("Drive strength in mA [2/4/6/8/10/12/14/16]")

    func = None
    while True:
        func_in = _prompt_opt(f"Mux function [{', '.join(hwf) if hwf else 'e.g. gpio, qup1_se6'}]")
        if func_in is None:
            break
        if _validate_hw_function(func_in, off, db.hw_functions,
                                  db.egpio_pins, db.lpass_claimed_pins):
            func = func_in
            break
        # _validate_hw_function already printed the error; re-prompt

    state    = _prompt_opt("Pinctrl state on boot [default / sleep]")

    changes: List[Dict] = []
    if new_name:
        changes.append({'type': 'rename', 'gpio': off, 'new_name': new_name})
    if pull or ds or func:
        changes.append({'type': 'pinctrl', 'gpio': off,
                         'pull': pull, 'drive_strength': ds, 'function': func})
    if state:
        changes.append({'type': 'pinctrl_state', 'gpio': off, 'state_name': state})
    return changes if changes else None


def interactive_menu(db: PintoolDB):
    """Main interactive menu loop."""
    pending: List[Dict] = []

    while True:
        print()
        print("╔══════════════════════════════════════╗")
        print("║       Qualcomm GPIO Pin Tool         ║")
        print("╠══════════════════════════════════════╣")
        print("║  1. View all pins                    ║")
        print("║  2. View a specific pin              ║")
        print("║  3. Configure a pin  (live)          ║")
        print("║  4. Configure a pin  (persistent)    ║")
        print("║  5. Rollback DTB to previous backup  ║")
        print("║  6. Exit                             ║")
        print("╚══════════════════════════════════════╝")
        if pending:
            print(f"  *** {len(pending)} persistent change(s) queued — saved on exit ***")
        print()

        choice = input("  Select [1-6]: ").strip()

        if choice == '1':
            view_all(db)

        elif choice == '2':
            off = _prompt_pin_interactive(db)
            if off is not None:
                view_pin(db, off)

        elif choice == '3':
            interactive_live(db)

        elif choice == '4':
            result = interactive_persistent(db)
            if result:
                pending.extend(result)
                print(f"  Queued. {len(pending)} persistent change(s) pending.")

        elif choice == '5':
            do_rollback()

        elif choice == '6':
            if pending:
                print(f"\n  You have {len(pending)} pending persistent change(s).")
                ans = input("  Save to DTB before exit? [Y/n] ").strip().lower()
                if ans != 'n':
                    apply_persistent(pending, hw_functions=db.hw_functions)
            print("  Goodbye.")
            break

        else:
            print("  Invalid choice — enter 1 to 6.")


# ── Argument parser ────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    """Build the top-level argument parser.

    Design §5.7: adds two new top-level flags for offline and hw_db support:
      --dtb <PATH>      enables offline mode; sets OFFLINE_DTB_PATH in main()
      --chip-db <PATH>  overrides the bundled hw_db lookup; accepts .json or .c
    Both flags are top-level (before the subcommand) so they apply uniformly
    to all subcommands (view, configure, rollback).

    Tests (pintool-test-plan.md):
      OF-01 to OF-07 — all offline tests use the --dtb flag parsed here.
      OF-08 — --dtb flag parses correctly before _check_offline_tools() fires.
      C-01 to C-05  — --function/--pull/--drive-strength/--name/--save flags.
      EG-04 to EG-07 — same configure flags exercised on egpio pins.
    """
    p = argparse.ArgumentParser(
        prog="pintool",
        description="GPIO/Pin management tool for Qualcomm Linux devices",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  pintool.py view\n"
            "  pintool.py view gpio5\n"
            "  pintool.py view PCIe0-WAKE\n"
            "  pintool.py configure gpio5 --direction output --value 1\n"
            "  pintool.py configure gpio5 --pull up --drive-strength 6 --save\n"
            "  pintool.py configure gpio5 --function uart3 --save\n"
            "  pintool.py configure gpio5 --name MY-SIGNAL --save\n"
            "  pintool.py rollback\n"
            "\nOffline / host mode (no device required):\n"
            "  pintool.py --dtb iq9075_evk.dtb view 52\n"
            "  pintool.py --dtb iq9075_evk.dtb configure 52 --function qup1_se5 --save\n"
            "  pintool.py --dtb iq9075_evk.dtb --chip-db pinctrl-sa8775p.c view 126\n"
        )
    )
    p.add_argument("--version", action="version", version=f"pintool {VERSION}")
    p.add_argument("--debug", action="store_true",
                   help="Show extra diagnostic fields (e.g. kernel GPIO number)")
    p.add_argument("--dtb", metavar="PATH",
                   help="Offline mode: use this DTB file instead of a live device")
    p.add_argument("--chip-db", metavar="PATH", dest="chip_db",
                   help="Hardware function table: pinctrl-*.c source or hw_db/*.json "
                        "(overrides bundled hw_db; usable in live mode too)")

    sub = p.add_subparsers(dest="command")

    # view
    vp = sub.add_parser("view", help="Show GPIO information")
    vp.add_argument("pin", nargs="?",
                    help="GPIO number / line-name / fuzzy-name (omit for all)")

    # configure
    cp = sub.add_parser("configure", help="Configure a GPIO")
    cp.add_argument("pin", help="GPIO number / line-name / fuzzy-name")
    cp.add_argument("--direction", choices=["input", "output"],
                    help="Set direction — takes effect immediately")
    cp.add_argument("--value", choices=["0", "1"],
                    help="Set output value — takes effect immediately")
    cp.add_argument("--name", metavar="NEW_NAME",
                    help="Rename the GPIO line in gpio-line-names — persistent, needs reboot")
    cp.add_argument("--pull", metavar="up|down|none",
                    help="Set pull resistor — persistent, needs reboot")
    cp.add_argument("--drive-strength", dest="drive_strength", metavar="mA",
                    help="Set drive strength in mA — persistent, needs reboot")
    cp.add_argument("--function", metavar="FUNC",
                    help="Set mux function (e.g. gpio, uart3) — persistent, needs reboot")
    cp.add_argument("--pinctrl-state", dest="pinctrl_state",
                    metavar="default|sleep",
                    help="Activate pinctrl state on boot — persistent, needs reboot")
    cp.add_argument("--save", action="store_true",
                    help="Write persistent changes to DTB (requires reboot to activate)")

    # rollback
    sub.add_parser("rollback", help="Restore most recent DTB backup")
    sub.add_parser("grub-setup",
                   help="Configure GRUB to load the named DTB; migrate old-named DTBs")

    return p


# ── Entry point ────────────────────────────────────────────────────────────────

def main():
    """Entry point: parse args, select live or offline mode, dispatch subcommand.

    Design §5.8: the two execution paths are mutually exclusive:
      --dtb present  → offline mode: set OFFLINE_DTB_PATH, call _build_db_offline()
      --dtb absent   → live mode: call build_db() (original path, unchanged)

    After db is built by either path, the same dispatch table
    {"view": cli_view, "configure": cli_configure, ...}
    is used for both modes — no per-command mode branching needed.

    Offline mode limitations enforced here (before build):
      • Interactive menu (args.command is None) is not supported offline.
      • 'grub-setup' subcommand is not applicable offline.

    Tests (pintool-test-plan.md):
      D-01 to D-04 — Discovery tests: live-mode build_db() path; correct chip/DTB
                     discovered at startup without hardcoding.
      OF-01 to OF-07 — Offline mode: _build_db_offline() path triggered by --dtb.
      OF-08 — _check_offline_tools() called here before _build_db_offline(); exit 1
              with one clear error if any of dtc/fdtget/fdtput are missing.
    """
    global DEBUG, OFFLINE_DTB_PATH
    parser = build_parser()
    args = parser.parse_args()
    DEBUG = args.debug
    chip_db = getattr(args, 'chip_db', None)

    if getattr(args, 'dtb', None):
        # ── Offline mode ──────────────────────────────────────────────────────
        OFFLINE_DTB_PATH = os.path.abspath(args.dtb)
        if not os.path.isfile(OFFLINE_DTB_PATH):
            print(f"ERROR: DTB file not found: {OFFLINE_DTB_PATH}")
            sys.exit(1)
        _check_offline_tools()

        if args.command is None:
            print("Offline mode: interactive menu is not supported.")
            print("  Use one of:")
            print("    pintool.py --dtb <path> view [pin]")
            print("    pintool.py --dtb <path> configure <pin> [opts] --save")
            print("    pintool.py --dtb <path> rollback")
            sys.exit(0)

        if args.command in ("grub-setup",):
            print("ERROR: 'grub-setup' is not applicable in offline mode.")
            sys.exit(1)

        db = _build_db_offline(OFFLINE_DTB_PATH, chip_db)

    else:
        # ── Live mode ─────────────────────────────────────────────────────────
        if args.command is None:
            if not _debugfs_ok():
                print("NOTE: /sys/kernel/debug/pinctrl not accessible — pinctrl info "
                      "(function/pull/drive-strength) will show as 'unknown'.")
                print("      Run:  sudo mount -t debugfs none /sys/kernel/debug")
                print()
            if DEBUG:
                print("NOTE: debug mode on — extra diagnostic fields will be shown.")
                print()
            db = build_db()
            interactive_menu(db)
            return

        if args.command == "view" and not _debugfs_ok():
            print("NOTE: pinctrl debugfs not accessible — function/pull/drive-strength "
                  "will show as 'unknown'.")
            print()

        db = build_db()

    {"view": cli_view, "configure": cli_configure,
     "rollback": cli_rollback, "grub-setup": cli_grub_setup}[
        args.command](args, db)


if __name__ == "__main__":
    main()
