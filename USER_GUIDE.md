# pintool — User Guide

**Tool:** `pintool.py`  
**Version:** 2.0  
**License:** BSD-3-Clause-Clear

---

## Table of Contents

1. [Introduction](#1-introduction)
2. [Prerequisites and Installation](#2-prerequisites-and-installation)
3. [Section A — Configuring Pins on Supported Boards](#section-a--configuring-pins-on-supported-boards)
   - [A.1 Supported Boards](#a1-supported-boards)
   - [A.2 Two Operating Modes](#a2-two-operating-modes)
   - [A.3 Identifying a Pin](#a3-identifying-a-pin)
   - [A.4 Viewing Pin Information](#a4-viewing-pin-information)
   - [A.5 Live (Runtime) Configuration](#a5-live-runtime-configuration)
   - [A.6 Persistent Configuration (survives reboot)](#a6-persistent-configuration-survives-reboot)
   - [A.7 Renaming a GPIO Line](#a7-renaming-a-gpio-line)
   - [A.8 Activating a Pinctrl State on Boot](#a8-activating-a-pinctrl-state-on-boot)
   - [A.9 Rolling Back a Change](#a9-rolling-back-a-change)
   - [A.10 Interactive Menu Mode](#a10-interactive-menu-mode)
   - [A.11 Offline (Host PC) Mode](#a11-offline-host-pc-mode)
   - [A.12 GRUB Devicetree Setup](#a12-grub-devicetree-setup)
   - [A.13 eGPIO / LPASS LPI Pads (SA8775P / SA8255P)](#a13-egpio--lpass-lpi-pads-sa8775p--sa8255p)
   - [A.14 Known Limitations](#a14-known-limitations)
4. [Section B — Adding Support for a New Board](#section-b--adding-support-for-a-new-board)
   - [B.1 How the Tool Discovers Board Identity](#b1-how-the-tool-discovers-board-identity)
   - [B.2 What "Support" Means in Practice](#b2-what-support-means-in-practice)
   - [B.3 Prerequisite: gpio-line-names in the DTB](#b3-prerequisite-gpio-line-names-in-the-dtb)
   - [B.4 Generating a hw_db Entry for a New Chip](#b4-generating-a-hw_db-entry-for-a-new-chip)
   - [B.5 Preparing a Named DTB for a New Board](#b5-preparing-a-named-dtb-for-a-new-board)
   - [B.6 Verifying Board Discovery on the Device](#b6-verifying-board-discovery-on-the-device)
   - [B.7 Testing in Offline Mode First](#b7-testing-in-offline-mode-first)
   - [B.8 Submitting a Board to the Repository](#b8-submitting-a-board-to-the-repository)

---

## 1. Introduction

`pintool` is a Python-based GPIO and pin-configuration management tool for Qualcomm Linux devices. It bridges two kernel information sources that are otherwise disjoint:

- **Linux GPIO subsystem** (`/sys/class/gpio`, `gpioinfo`): reports which GPIO lines are claimed by user-space or kernel drivers, and allows runtime direction/value control.
- **Pinctrl subsystem** (`/sys/kernel/debug/pinctrl`): reports the hardware mux function, pull resistor, and drive strength of every TLMM pin.

The tool also makes pin configuration **persistent across reboots** by patching the GRUB-loaded Device Tree Binary (DTB) file on the `/boot` partition, with automatic backup and rollback.

The tool operates in two mutually exclusive modes:

| Mode | When activated | Root required |
|---|---|---|
| **Live (on-device)** | No `--dtb` flag | Yes, for configure/rollback |
| **Offline (host PC)** | `--dtb <path>` flag | No |

---

## 2. Prerequisites and Installation

### 2.1 Device-Side Dependencies

Install these on the **target Ubuntu device** before using the tool:

```bash
sudo apt-get install python3 gpiod device-tree-compiler libfdt-dev
```

| Package | Provides | Required for |
|---|---|---|
| `python3` (3.7+) | Python runtime | Running the tool |
| `gpiod` | `gpioinfo`, `gpioget` | Viewing GPIO state |
| `device-tree-compiler` | `dtc`, `fdtget`, `fdtput` | Persistent changes, rollback |
| `libfdt-dev` | `fdtget` (may already ship with dtc) | Reading reserved ranges |

Verify debugfs is mounted for pinctrl data (function/pull/drive-strength):

```bash
ls /sys/kernel/debug/pinctrl/
# If empty: sudo mount -t debugfs none /sys/kernel/debug
# To persist across reboots, add to /etc/fstab:
# debugfs /sys/kernel/debug debugfs defaults 0 0
```

### 2.2 Host PC Dependencies (Offline Mode Only)

If running on a WSL2 or Linux host rather than on-device:

```bash
sudo apt-get install python3 device-tree-compiler libfdt-dev
```

### 2.3 Installation

The tool is a single Python script with no external Python dependencies (uses only the standard library). Copy it to the target device or run it in place:

```bash
# On device — copy and make executable
scp pintool.py user@device:/usr/local/bin/pintool.py
ssh user@device "chmod +x /usr/local/bin/pintool.py"

# Or run directly
python3 pintool.py --help
```

---

## Section A — Configuring Pins on Supported Boards

This section is for users who want to **view and modify GPIO pin settings** on a board that is already supported by the tool.

### A.1 Supported Boards

The following boards have bundled hardware function databases (`hw_db/`) that enable function validation and eGPIO detection:

| Board / SoC | Compatible String | hw_db File |
|---|---|---|
| Qualcomm IQ-8275 EVK (QCS8275/QCS8300) | `qcom,qcs8300-tlmm` | `hw_db/qcom,qcs8300-tlmm.json` |
| SA8775P platforms | `qcom,sa8775p-tlmm` | `hw_db/qcom,sa8775p-tlmm.json` |
| SA8255P platforms | `qcom,sa8255p-tlmm` | `hw_db/qcom,sa8255p-tlmm.json` |

For boards not in this list, the tool still operates fully in live mode — it discovers all board-specific constants automatically from the running kernel. The only feature that depends on the `hw_db` is **function validation** (rejecting invalid mux functions before writing the DTB). See [Section B](#section-b--adding-support-for-a-new-board) for adding a new board.

### A.2 Two Operating Modes

**Live mode** (run directly on the device):

```bash
python3 pintool.py view
python3 pintool.py view gpio52
sudo python3 pintool.py configure gpio52 --pull up --save
```

**Offline mode** (run on a host PC with a DTB file from the device):

```bash
# Copy the DTB from the device
scp user@device:/boot/pintool-named-qcs8275-evk.dtb ./board.dtb

# Inspect and modify without touching the live device
python3 pintool.py --dtb board.dtb view
python3 pintool.py --dtb board.dtb configure 52 --function qup1_se5 --save

# Transfer the modified DTB back and reboot
scp board.dtb user@device:/boot/pintool-named-qcs8275-evk.dtb
ssh user@device "sudo reboot"
```

### A.3 Identifying a Pin

A pin can be specified in four equivalent ways:

| Form | Example | Description |
|---|---|---|
| Plain integer | `5` | GPIO offset within the TLMM chip (0-based) |
| GPIO prefix | `gpio5` or `GPIO5` | Case-insensitive `gpio` prefix followed by digits |
| Exact line name | `PCIe0-WAKE` | Exact `gpio-line-name` from the DTB (case-insensitive) |
| Fuzzy line name | `pcie0_wake` or `pcie0 wake` or `PCIEOWAKE` | `-`, `_`, space, and case are treated as equivalent |

> **Note on name-based lookup:** Exact and fuzzy name forms both rely on the `gpio-line-names` property being present in the DTB's TLMM pinctrl node. This property is added by board designers and is **not present in many Qualcomm board DTB files**. When it is absent, only the numeric forms (`5` / `gpio5`) work. If you do not know the GPIO number for a board-level signal, consult the board schematics to map the connector or net name to a GPIO number, then use that number directly.

If a pin specifier cannot be resolved, the tool prints an error listing accepted forms and exits with a non-zero status.

### A.4 Viewing Pin Information

#### View all noteworthy GPIOs

```bash
python3 pintool.py view
```

Prints a compact table of all GPIOs that meet at least one criterion:
- Have a non-empty `gpio-line-name` in the DTB
- Are currently in use by a consumer
- Are marked as kernel-reserved via `gpio-reserved-ranges`

Unnamed, unused, non-reserved GPIOs are omitted. The table footer shows chip name, label, total GPIO count, and kernel GPIO base.

Example output:
```
  GPIO  Name                        Dir   Function          MUX owner             Reserved
  ────  ──────────────────────────  ────  ────────────────  ────────────────────  ────────
     2  UFS-RESET                   out   gpio              -
     5  PCIe0-WAKE                  inp   gpio              -
    52  EMAC0-MDC                   inp   qup1_se5          sound
   133  UFS-RESET2                  out   gpio              -                     RESERVED

  Chip: gpiochip2  label: f100000.pinctrl  total lines: 133  base: 536
```

#### View a specific pin in detail

```bash
python3 pintool.py view gpio52
python3 pintool.py view PCIe0-WAKE
python3 pintool.py view 5
```

Prints a four-section detail block:

1. **GPIO subsystem** — direction, logical value, consumer name, in-use status, reserved flag, active polarity
2. **Live kernel state** (from debugfs `pinmux-pins`) — MUX owner, GPIO line owner, active function, active group
3. **eGPIO / LPASS LPI status** — only shown for eGPIO-capable pads (SA8775P/SA8255P)
4. **Hardware capabilities** — all mux functions supported by this pad in silicon, plus DTB configuration from the named DTB

> **Note:** Sections 2 and 4 (live kernel state and hardware capabilities) require debugfs to be mounted and the tool to be run with `sudo`. Without debugfs they show `unknown`.

#### Enabling debugfs for full pin detail

```bash
sudo mount -t debugfs none /sys/kernel/debug
sudo python3 pintool.py view gpio52
```

### A.5 Live (Runtime) Configuration

Live configuration changes take effect immediately by writing to the Linux sysfs GPIO interface. Changes are **not** persistent — they last until the next reboot or manual unexport.

**Root privileges are required.**

#### Set direction

```bash
sudo python3 pintool.py configure gpio5 --direction output
sudo python3 pintool.py configure gpio5 --direction input
```

#### Set output value

```bash
sudo python3 pintool.py configure gpio5 --direction output --value 1
sudo python3 pintool.py configure gpio5 --value 0
```

> **Note:** `--value` on a pin whose direction is `input` prints a NOTE but does not fail.

#### How it works

The tool exports the GPIO via `/sys/class/gpio/export` (using the kernel GPIO number = chip base + offset), then writes to the `direction` and `value` sysfs files. The GPIO remains exported (held) after the tool exits, so the configuration persists until the next reboot or until you manually unexport:

```bash
# To release the GPIO after live configuration:
echo <kernel_gpio_number> > /sys/class/gpio/unexport
# Example: gpio5 on a chip with base 536 → kernel number 541
echo 541 > /sys/class/gpio/unexport
```

#### Reserved GPIO warning

If the target GPIO is flagged as kernel-reserved in the DTB, the tool prints a `WARNING` and prompts for confirmation before proceeding:

```
WARNING: GPIO 3 (SOME-SIGNAL) is kernel-reserved.
  Configure anyway? [y/N]
```

Answer `y` to proceed; any other input (or just Enter) aborts cleanly.

### A.6 Persistent Configuration (survives reboot)

Persistent changes modify the GRUB-loaded DTB file at `/boot/pintool-named-<board>.dtb`. They take effect after the next reboot.

**Root privileges are required.** The `--save` flag must be explicitly provided to write the DTB.

#### Set pull resistor

Valid values: `up`, `down`, `none`

```bash
sudo python3 pintool.py configure gpio5 --pull up --save
sudo python3 pintool.py configure gpio5 --pull down --save
sudo python3 pintool.py configure gpio5 --pull none --save
```

#### Set drive strength

Valid values (mA): `2`, `4`, `6`, `8`, `10`, `12`, `14`, `16`

```bash
sudo python3 pintool.py configure gpio5 --drive-strength 8 --save
```

#### Set mux function

```bash
sudo python3 pintool.py configure gpio5 --function gpio --save
sudo python3 pintool.py configure gpio52 --function qup1_se5 --save
```

The tool validates the requested function against the silicon hardware table (from `hw_db/`). If the function is not supported by the GPIO in hardware, it prints an error listing valid alternatives and **does not modify the DTB**:

```
ERROR: Function 'qup1_se2' is not supported by GPIO 52 in silicon.
  Supported functions for gpio52: gpio, qup1_se5, atest_char2, ...
  Choose one of: gpio, qup1_se5, atest_char2, ...
```

#### Combine multiple settings in one command

All persistent flags can be combined. The DTB is written only once:

```bash
sudo python3 pintool.py configure gpio52 \
    --pull up \
    --drive-strength 8 \
    --function qup1_se5 \
    --save
```

#### Preview without writing (queue without `--save`)

Omitting `--save` prints what would be queued without touching the DTB:

```bash
sudo python3 pintool.py configure gpio5 --pull up
```

Output:
```
  Persistent changes queued (not saved — add --save to write DTB):
    {'type': 'pinctrl', 'gpio': 5, 'pull': 'up', 'drive_strength': None, 'function': None}
```

#### Make direction/value persistent (gpio-hog)

Adding `--save` to a live `--direction`/`--value` command also inserts a `gpio-hog` node into the DTB so the GPIO controller configures the pin at registration time (before user-space is available):

```bash
sudo python3 pintool.py configure gpio5 --direction output --value 1 --save
```

> **Limitation (L-3):** A gpio-hog requests the GPIO at controller registration time. If a kernel driver claims the same GPIO later (e.g. during `deferred_probe`), the driver takes ownership and the hog state may be overridden.

#### What happens when you save

1. A timestamped backup is created: `/boot/pintool-backups/named-YYYYMMDD-HHMMSS.dtb`
2. The named DTB (`/boot/pintool-named-<board>.dtb`) is decompiled to DTS text
3. The requested pinctrl sub-node or gpio-hog node is inserted into the DTS
4. The DTS is recompiled with `dtc` and verified (exit code 0)
5. The compiled DTB overwrites the named DTB
6. GRUB is configured automatically if not already set up (see [A.12](#a12-grub-devicetree-setup))
7. The tool prints: `Reboot to activate persistent changes.`

If the `dtc` compile step fails, the backup remains intact and the live DTB is unchanged — no data is lost.

### A.7 Renaming a GPIO Line

The `--name` flag updates the `gpio-line-names` property in the DTB for the specified GPIO offset. This is always a persistent change (requires `--save` or interactive save prompt).

```bash
# Rename gpio52 to MY-SIGNAL
sudo python3 pintool.py configure gpio52 --name MY-SIGNAL --save

# Clear the name (set to empty string)
sudo python3 pintool.py configure gpio52 --name "" --save
```

After reboot, `pintool.py view` and `gpioinfo` will show the new name.

### A.8 Activating a Pinctrl State on Boot

If the DTB already contains a named pinctrl state (e.g., from a vendor BSP), you can instruct the kernel to activate it on boot:

```bash
sudo python3 pintool.py configure gpio52 --pinctrl-state default --save
sudo python3 pintool.py configure gpio52 --pinctrl-state sleep --save
```

> **Limitation (L-4):** `--pinctrl-state` can only activate a state that is already defined in the DTB (i.e., referenced by an existing `pinctrl-names`/`pinctrl-0` pair). It cannot create new pin group or function mappings from scratch.

### A.9 Rolling Back a Change

The rollback command restores the most recent timestamped backup from `/boot/pintool-backups/`:

```bash
sudo python3 pintool.py rollback
```

Before overwriting the live DTB, the tool saves a new backup of the current live DTB, so no state is ever silently lost. After a successful rollback the tool prints `Reboot to activate.`

If no backup files exist, the tool prints a clear message and returns without error.

Verify available backups at any time:

```bash
ls /boot/pintool-backups/
```

> **Limitation (L-2):** After a full OS reflash (e.g., via the Qualcomm provisioning tool), the `/boot` partition is wiped and both the named DTB and all backups are lost. You must run `pintool.py configure ... --save` once to recreate the named DTB and re-install the GRUB directive.

### A.10 Interactive Menu Mode

Running the tool with no arguments launches the interactive text-based menu:

```bash
python3 pintool.py
```

```
╔══════════════════════════════════════╗
║       Qualcomm GPIO Pin Tool         ║
╠══════════════════════════════════════╣
║  1. View all pins                    ║
║  2. View a specific pin              ║
║  3. Configure a pin  (live)          ║
║  4. Configure a pin  (persistent)    ║
║  5. Rollback DTB to previous backup  ║
║  6. Exit                             ║
╚══════════════════════════════════════╝
```

| Option | Action |
|---|---|
| 1 | View all noteworthy GPIOs (same as `pintool.py view`) |
| 2 | View a specific pin — prompts for GPIO number or name |
| 3 | Live configuration — prompts for pin, direction, value |
| 4 | Persistent configuration — prompts for pin, name, pull, drive-strength, function, state |
| 5 | Rollback DTB to previous backup |
| 6 | Exit — if persistent changes are queued, prompts to save |

**Pending changes indicator:** When one or more persistent changes have been queued via option 4 but not yet saved, the menu header shows:

```
  *** 2 persistent change(s) queued — saved on exit ***
```

**Save prompt on exit:** Selecting option 6 with pending changes prompts:

```
  Save to DTB before exit? [Y/n]
```

Answering `Y` (or just Enter) writes the DTB. Answering `n` discards pending changes and exits cleanly.

> **Note:** Interactive mode is not supported in offline mode (`--dtb`). Use CLI subcommands instead.

### A.11 Offline (Host PC) Mode

Offline mode lets you inspect and modify a DTB file on your development workstation without needing the target device to be powered on. All features except live direction/value configuration are available.

```bash
# View all pins from a DTB file
python3 pintool.py --dtb /path/to/board.dtb view

# View a specific pin
python3 pintool.py --dtb /path/to/board.dtb view 52

# Persistent configure (saves back to the same DTB file)
python3 pintool.py --dtb /path/to/board.dtb configure 52 --function qup1_se5 --save

# Rollback offline DTB
python3 pintool.py --dtb /path/to/board.dtb rollback
```

**What is available offline:**
- View GPIO names, reserved status, DTB pinctrl configuration
- Persistent configuration: `--pull`, `--drive-strength`, `--function`, `--name`, `--pinctrl-state`, `--save`
- Rollback (backups stored next to the DTB in a `pintool-backups/` subdirectory)
- eGPIO / LPASS LPI detection (if hw_db is available)

**What is NOT available offline:**
- Live direction/value changes (no `/sys/class/gpio` present)
- Real-time GPIO values, consumer names, MUX ownership
- GRUB setup (`grub-setup` subcommand)
- Interactive menu

**Offline with an explicit hardware function database:**

If the board's chip is not in the bundled `hw_db/`, pass the kernel pinctrl C source file directly:

```bash
python3 pintool.py --dtb board.dtb --chip-db pinctrl-myboard.c view 52
```

Or a pre-generated JSON:

```bash
python3 pintool.py --dtb board.dtb --chip-db hw_db/qcom,myboard-tlmm.json view 52
```

### A.12 GRUB Devicetree Setup

For persistent changes to survive reboot, GRUB must load the named DTB instead of the UEFI-provided one. The tool handles this automatically the first time you run a `--save` command.

**What happens automatically on first `--save`:**

1. `grub.cfg` is inspected for an existing `devicetree` directive referencing the named DTB.
2. If absent, the tool:
   - Creates a timestamped backup of `grub.cfg`
   - Inserts `devicetree /boot/pintool-named-<board>.dtb` after every `initrd /boot/...` line
   - Installs `/etc/grub.d/09-pintool-dtb` so the directive survives future `update-grub` runs
3. Prints a summary of what was done.

**Run GRUB setup explicitly (e.g., after a reflash):**

```bash
sudo python3 pintool.py grub-setup
```

**Manual fallback:** If `grub.cfg` cannot be found or is not writable, the tool prints the directive to add manually:

```
  Add the following line manually after each 'initrd' line in /boot/grub/grub.cfg:
    devicetree /boot/pintool-named-qcs8275-evk.dtb
```

### A.13 eGPIO / LPASS LPI Pads (SA8775P / SA8255P)

On SA8775P and SA8255P platforms, some GPIO pads are physically shared between the TLMM (Top-Level Mode Multiplexer) and the LPASS LPI (Low-Power Audio Subsystem) pin controller. These are called **eGPIO** pads.

When viewing an eGPIO-capable pin, the tool shows an additional section:

```
  [eGPIO / LPASS LPI status]
  eGPIO-capable pad:           yes
  DTB claim:                   LPASS LPI subnode 'qua-mi2s-sclk-state'
                               WARNING: TLMM configuration of this pad has no
                               effect while LPASS LPI owns it.
```

**Rules for eGPIO pads:**

| Operation | LPASS-claimed pad | Unclaimed eGPIO pad |
|---|---|---|
| `--function gpio` | **Blocked** — use `--function egpio` instead | Allowed |
| `--function egpio` | Allowed (with warning) | Allowed |
| `--direction`/`--value --save` (gpio-hog) | **Blocked** | Allowed |
| `--pull`, `--drive-strength` | Allowed (with warning that settings may be ignored) | Allowed |
| View | Full information shown | Full information shown |

To make a LPASS-claimed pad available via TLMM, remove the LPASS LPI subnode from the DTB first (outside the scope of this tool), then set `--function gpio`.

### A.14 Known Limitations

| ID | Limitation |
|---|---|
| L-1 | DTS brace counting: `_node_close_pos()` uses `{`/`}` counting. String properties containing literal braces (unusual in TLMM nodes) could confuse it. |
| L-2 | GRUB directive is lost after a full OS reflash. Run `sudo pintool.py grub-setup` to restore it. |
| L-3 | gpio-hog direction/value may be overridden if a kernel driver claims the GPIO during `deferred_probe`. |
| L-4 | `--pinctrl-state` requires a pre-existing `pinctrl-names` node in the DTB; it cannot create new state nodes. |
| L-5 | There is no `--undo` for live (sysfs) changes. Unexport manually or reboot. |
| L-6 | UEFI DTB partitions (`dtb_a`/`dtb_b`) are not modified; changes survive only within the GRUB-loaded `/boot` DTB. |
| L-7 | Only the single TLMM gpiochip is managed. I/O expanders and other GPIO controllers are not enumerated. |

---

## Section B — Adding Support for a New Board

This section is for developers who want to use `pintool` on a Qualcomm board that is **not yet in the bundled `hw_db/`**, or whose DTB does not yet have `gpio-line-names` populated.

### B.1 How the Tool Discovers Board Identity

`pintool` does **not** use hardcoded board names. All board-specific constants are auto-discovered at startup:

| Constant | How it is discovered |
|---|---|
| `PINCTRL_FDT_NODE` | Reads `/sys/class/gpio/gpiochip*/label` to find the TLMM chip label (e.g. `f100000.pinctrl`), extracts the MMIO address, then probes common DTS path patterns against the running FDT via `fdtget` |
| `NAMED_DTB_PATH` | Reads the `/model` property from the running FDT via `fdtget`, slugifies it, and constructs `/boot/pintool-named-<slug>.dtb` |

This means the tool works on any new board in **live mode** without code changes, as long as the standard Qualcomm TLMM sysfs paths are present.

The only thing that is board-specific and must be provided externally is the **hardware function database** (`hw_db/`) used for mux-function validation.

### B.2 What "Support" Means in Practice

| Feature | Requires | No code change needed? |
|---|---|---|
| View GPIO state | Running kernel + `gpioinfo` | Yes — fully auto-discovered |
| Live configure (direction/value) | Root + sysfs | Yes |
| Persistent configure (pull/ds) | `dtc`, named DTB | Yes — DTB filename auto-derived |
| Mux function validation | `hw_db/<compat>.json` | No — must generate JSON (Section B.4) |
| eGPIO / LPASS LPI detection | `hw_db/<compat>.json` | No — same JSON generation |
| Named pin lookup | `gpio-line-names` in DTB | No — must add to DTB (Section B.3) |

### B.3 Prerequisite: gpio-line-names in the DTB

For the tool to resolve pins by name (e.g., `pintool.py view PCIe0-WAKE`) and to display meaningful names in the view table, the DTB must include a `gpio-line-names` property in the TLMM pinctrl node.

**Check if your DTB already has line names:**

```bash
# On device
fdtget /sys/firmware/fdt /soc@0/pinctrl@f100000 gpio-line-names | head -c 200

# Or check the named DTB
fdtget /boot/pintool-named-myboard.dtb /soc@0/pinctrl@f100000 gpio-line-names | head -c 200
```

**If gpio-line-names is missing**, you need to add it to the DTB. This is a one-time operation outside the scope of pintool itself:

1. Obtain a DTS source for your board from the kernel tree or BSP.
2. Add a `gpio-line-names` property to the TLMM node listing every GPIO signal name in offset order. Use empty strings (`""`) for unnamed GPIOs:

```dts
&tlmm {
    gpio-line-names =
        "GPIO_0",          /* gpio0 */
        "",                /* gpio1 — unnamed */
        "UFS-RESET",       /* gpio2 */
        ...
        "PCIe0-WAKE";      /* gpio5 */
};
```

3. Compile with `dtc` and place the result at `/boot/pintool-named-<board>.dtb`.
4. Configure GRUB: `sudo python3 pintool.py grub-setup`

> **Note:** The tool never generates or modifies `gpio-line-names` as part of its normal operation. That property is assumed to have been populated as a prerequisite (per requirements §2 scope).

### B.4 Generating a hw_db Entry for a New Chip

The `hw_db/` directory holds one JSON file per chip compatible string. These files enable:

- **Mux function validation** — rejects invalid `--function` values before writing the DTB
- **eGPIO detection** — identifies which pads are shared with LPASS LPI

#### Step 1: Obtain the kernel pinctrl C driver

The source file is in the Linux kernel tree under `drivers/pinctrl/qcom/`:

```
drivers/pinctrl/qcom/pinctrl-sa8775p.c
drivers/pinctrl/qcom/pinctrl-qcs8300.c
drivers/pinctrl/qcom/pinctrl-sc7280.c
...
```

For the Qualcomm Ubuntu kernel, check:  
`https://github.com/qualcomm-linux/linux` (branch: `ubuntu-qcom`)

#### Step 2: Run gen_hw_db.py

```bash
# Single chip
python3 scripts/gen_hw_db.py pinctrl-mynewchip.c

# All chips in a kernel directory at once
python3 scripts/gen_hw_db.py --all-from-dir ~/kernel/drivers/pinctrl/qcom/

# Dry run first to preview output
python3 scripts/gen_hw_db.py pinctrl-mynewchip.c --dry-run

# Verbose — shows per-GPIO functions during parse
python3 scripts/gen_hw_db.py pinctrl-mynewchip.c --verbose
```

The script automatically extracts the compatible string from the C source (e.g., `.compatible = "qcom,mynewchip-tlmm"`) and writes `hw_db/qcom,mynewchip-tlmm.json`.

#### Step 3: Verify the output

```bash
cat hw_db/qcom,mynewchip-tlmm.json | python3 -m json.tool | head -20
```

Expected structure:

```json
{
  "compatible": "qcom,mynewchip-tlmm",
  "source_file": "pinctrl-mynewchip.c",
  "ngpios": 149,
  "functions": {
    "0": ["gpio"],
    "1": ["gpio", "pcie0_clkreq"],
    "52": ["gpio", "qup1_se5", "atest_char2", "jitter_bist"]
  }
}
```

Keys are GPIO offset numbers (as strings). Every pin has at least `["gpio"]`.

#### Step 4: Test function validation

```bash
# Should succeed (gpio is always valid)
python3 pintool.py --dtb board.dtb configure 52 --function gpio --save

# Should fail with a helpful error listing valid functions
python3 pintool.py --dtb board.dtb configure 52 --function invalid_func --save
```

#### Using hw_db without committing it

For one-off use, pass the JSON (or the raw C source) via `--chip-db`:

```bash
# Use pre-generated JSON
python3 pintool.py --dtb board.dtb --chip-db hw_db/qcom,mynewchip-tlmm.json view 52

# Use C source directly (parsed on the fly)
python3 pintool.py --dtb board.dtb --chip-db pinctrl-mynewchip.c view 52
```

The `--chip-db` flag also works in live mode:

```bash
sudo python3 pintool.py --chip-db pinctrl-mynewchip.c configure gpio52 --function qup1_se5 --save
```

### B.5 Preparing a Named DTB for a New Board

When you first run a `--save` command on a device that has never been configured with `pintool`, the tool follows this sequence:

1. Check if `/boot/pintool-named-<board>.dtb` exists.
2. If not, use `/sys/firmware/fdt` (the currently running kernel FDT) as the source for the first persistent change. This preserves all existing hardware configuration.
3. Write the modified DTB to `/boot/pintool-named-<board>.dtb`.
4. Configure GRUB automatically.

This means no manual DTB preparation is required for a first-time use. However, for a new board you may want to pre-populate the named DTB with `gpio-line-names` before first use:

```bash
# Step 1: Copy the running FDT as a base
sudo cp /sys/firmware/fdt /boot/pintool-named-myboard.dtb

# Step 2: Add gpio-line-names using fdtput (if not already present)
# (This requires knowing the TLMM node path — discover it with:)
fdtget -l /sys/firmware/fdt /soc@0 | grep -i pinctrl

# Step 3: Configure GRUB
sudo python3 pintool.py grub-setup

# Step 4: Verify
python3 pintool.py view
```

### B.6 Verifying Board Discovery on the Device

After connecting a new board, verify that the tool correctly auto-discovers its chip:

```bash
# Check which chip is found
python3 pintool.py view 2>&1 | tail -3
# Expected footer:
#   Chip: gpiochip2  label: f100000.pinctrl  total lines: 149  base: 536

# Check the named DTB path
python3 pintool.py --debug view gpio0 2>&1 | grep "DTB configuration"
# Expected:
#   [DTB configuration  (/boot/pintool-named-qcs8275-evk.dtb)]
```

If the chip is not found (e.g., label does not contain `tlmm` or `pinctrl`), the tool falls back to the chip with the largest GPIO count. You can verify which chip was selected:

```bash
ls /sys/class/gpio/
cat /sys/class/gpio/gpiochip*/label
```

The TLMM chip label typically looks like `f100000.pinctrl` on Qualcomm platforms.

### B.7 Testing in Offline Mode First

Before applying changes to a live device, test your new board support in offline mode:

```bash
# 1. Copy the running FDT from the device
scp user@newdevice:/sys/firmware/fdt ./newboard.dtb

# 2. Test view (no hw_db yet — functions will show as unknown)
python3 pintool.py --dtb newboard.dtb view

# 3. Add the hw_db and test view again
python3 scripts/gen_hw_db.py pinctrl-mynewchip.c
python3 pintool.py --dtb newboard.dtb view gpio52

# 4. Test persistent configure (creates newboard.dtb modified in-place)
python3 pintool.py --dtb newboard.dtb configure 52 --pull up --save

# 5. Verify backup was created
ls pintool-backups/

# 6. Verify the change is in the DTB
python3 pintool.py --dtb newboard.dtb view gpio52
# [DTB configuration] section should show bias-pull-up

# 7. Test rollback
python3 pintool.py --dtb newboard.dtb rollback
python3 pintool.py --dtb newboard.dtb view gpio52
# Should show original (no pull setting)
```

If everything looks correct, transfer the modified DTB to the device:

```bash
scp newboard.dtb user@newdevice:/boot/pintool-named-newboard.dtb
ssh user@newdevice "sudo python3 pintool.py grub-setup && sudo reboot"
```

### B.8 Submitting a Board to the Repository

To add permanent hw_db support for a new chip to the repository:

1. **Generate the JSON** using `scripts/gen_hw_db.py` as described in Section B.4.
2. **Place the JSON** in `hw_db/` with the filename `<compatible-string>.json` (e.g., `qcom,mynewchip-tlmm.json`).
3. **Verify** that the JSON file is well-formed:
   ```bash
   python3 -c "import json; d=json.load(open('hw_db/qcom,mynewchip-tlmm.json')); print(d['compatible'], d['ngpios'], 'GPIOs')"
   ```
4. **Test** offline view on a real DTB for that chip:
   ```bash
   python3 pintool.py --dtb myboard.dtb view
   ```
5. **Open a pull request** against the `main` branch following the [CONTRIBUTING.md](CONTRIBUTING.md) guidelines.

The `hw_db/` directory is cumulative — running `gen_hw_db.py` overwrites only that chip's file and leaves all others untouched, so bulk generation from a full kernel tree is safe.

---

*For bug reports and feature requests, see [GitHub Issues](../../issues).*
