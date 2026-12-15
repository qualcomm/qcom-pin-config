<!--
Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
SPDX-License-Identifier: BSD-3-Clause-Clear
-->

---
name: pintool-gpio
description: >-
  Query and configure GPIO / pinctrl settings on a Qualcomm Linux device via
  SSH using pintool.py, or on a host machine in offline mode using a DTB file.
  Covers live pin state (MUX ownership, hardware capabilities, DTB config),
  renaming GPIO labels, setting pull/drive-strength/mux-function, eGPIO safety
  guards for LPASS-shared pads, offline DTB editing without a physical device,
  and rolling back DTB changes. All board-specific constants are discovered at
  runtime — no hardware-specific knowledge is required.

id: hardware.qualcomm.gpio.pintool
version: "2.0"
status: approved

tech_area: GPIO / Pinctrl / DTB
skill_category: configuration

confidence_level: advisory
output_type: procedure

depends_on:
related_skills:

applicable_products:
  - Qualcomm Linux devices with TLMM pinctrl (live mode)
  - Any Linux host with device-tree-compiler (offline mode)
applicable_releases:
  - Qualcomm Linux (kernel 6.6+)
region: global

required_inputs:
  - device_host (live mode) OR dtb_path (offline mode)
  - gpio_spec

document_references:
  - id: gpio-pinctrl-query-guide
    title: GPIO / Pinctrl Query Guide
    path: gpio-pinctrl-query-guide.md
    relationship: companion
  - id: pintool-offline-mode-design
    title: Pintool Offline Mode Design
    path: pintool-offline-mode-design.md
    relationship: design
  - id: pintool-test-plan
    title: Pintool Regression Test Plan
    path: pintool-test-plan.md
    relationship: test-plan

known_gaps:
  - Does not cover PMIC GPIO controllers (secondary pinctrl entries in debugfs)
  - DTB changes require a reboot to take effect
  - Pintool cannot add pinctrl states to existing driver nodes; it only adds new independent nodes
  - Interactive menu is not supported in offline mode
  - grub-setup subcommand is not applicable in offline mode
  - eGPIO tests EG-03 to EG-08 require an SA8775P device (currently pending)
---

# pintool-gpio

## Purpose & Scope

Use this skill whenever you need to inspect or change GPIO / pinctrl configuration
either on a live Qualcomm Linux device (via SSH) or on a host machine using an
extracted DTB file (offline mode).

The tool discovers all board-specific values automatically:
- **Live mode:** chip label, FDT node path, GPIO count, named DTB path — all from sysfs/FDT
- **Offline mode:** TLMM node, compatible string, GPIO count — all from the user-supplied DTB

No hardcoded SoC names, chip addresses, GPIO counts, or board-specific paths.

**In scope:**
- Viewing live pin state: MUX ownership, GPIO consumer, active function, DTB config
- Checking silicon hardware capabilities (which alternate functions a GPIO supports)
- Renaming GPIO labels (`gpio-line-names` in the named DTB)
- Persistent pinctrl changes: pull resistor, drive-strength, mux function
- Adding new pinctrl group nodes to the named or user-supplied DTB
- Rolling back the named DTB to the previous backup
- Detecting eGPIO / LPASS LPI pad conflicts before writing the DTB
- Offline DTB editing on a host without a physical device (`--dtb`)
- Detecting inconsistencies between DTB config and silicon capabilities

**Out of scope:**
- PMIC GPIOs (secondary pinctrl controllers in debugfs)
- GPIO changes that require kernel driver modifications


## Pintool Location

Pintool can be installed at any path. Set `PINTOOL_DIR` to your installation
directory once and use it throughout all commands in this skill.

```bash
# Set to wherever you cloned or downloaded pintool
PINTOOL_DIR="$HOME/qcom-pin-config"        # adjust to your actual install path
PT_LOCAL="python3 $PINTOOL_DIR/pintool.py"

# Set to your device's SSH address and pintool path on the device
DEVICE_HOST="ubuntu@<device-ip>"
DEVICE_PINTOOL_PATH="/home/ubuntu/pintool.py"   # adjust if deployed elsewhere
```

| File | Location |
|---|---|
| `pintool.py` | `$PINTOOL_DIR/pintool.py` |
| `hw_db/` JSONs | `$PINTOOL_DIR/hw_db/` |
| `gen_hw_db.py` | `$PINTOOL_DIR/scripts/gen_hw_db.py` |
| On device | `$DEVICE_PINTOOL_PATH` (default: `/home/ubuntu/pintool.py`) |


## Modes of Operation

### Live mode (device required)

All pintool commands run over SSH. Use `sudo` for any command that reads
debugfs or modifies the DTB.

```bash
ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH <args>"
```

### Offline mode (no device required)

Pass `--dtb <path>` to operate on a DTB file on the local machine. No SSH,
no root, and no physical device are needed.

```bash
$PT_LOCAL --dtb /path/to/board.dtb view [pin]
$PT_LOCAL --dtb /path/to/board.dtb configure <pin> [opts] --save
$PT_LOCAL --dtb /path/to/board.dtb rollback
```

Offline mode limitations:
- `--direction` / `--value` without `--save` are blocked (no live kernel to apply them to)
- Interactive menu is not available
- `grub-setup` subcommand is not applicable
- DTB backups are written to a `pintool-backups/` subdirectory next to the input DTB

Prerequisite tools (install once):
```bash
sudo apt-get install device-tree-compiler   # provides dtc, fdtget, fdtput
```


## hw_db — Hardware Function Database

Pintool ships with pre-generated JSON files for supported chips. These power
the `[Hardware capabilities]` section and eGPIO detection in both live and
offline mode.

| File | Chip | Device |
|---|---|---|
| `hw_db/qcom,sa8775p-tlmm.json` | SA8775P | IQ-9075 |
| `hw_db/qcom,sa8255p-tlmm.json` | SA8255P | — |
| `hw_db/qcom,qcs8300-tlmm.json` | QCS8300 / QCS8275 | IQ-8275, Arduino Ventuno Q |

To use a chip not in the bundled database, pass `--chip-db`:
```bash
# From a pre-generated JSON:
$PT_LOCAL --dtb board.dtb --chip-db path/to/pinctrl-chip.json view 52

# From a kernel C source directly (parsed on-the-fly):
$PT_LOCAL --dtb board.dtb --chip-db drivers/pinctrl/qcom/pinctrl-chip.c view 52
```

To generate a new JSON from a kernel pinctrl C source (Tier 2 / maintainer use):
```bash
python3 $PINTOOL_DIR/scripts/gen_hw_db.py pinctrl-sa8775p.c
# Output: hw_db/qcom,sa8775p-tlmm.json  (149 GPIOs, 23 egpio-capable)
```


## What the Tool Discovers Automatically

### Live mode

| Constant | Discovered from |
|---|---|
| Main TLMM chip | Largest `gpiochip*` with label containing `tlmm` or `pinctrl` |
| Pinctrl FDT node | Chip's MMIO address probed against common DTS path patterns |
| GPIO count | Chip's `ngpio` sysfs attribute |
| Named DTB path | Board `/model` string from running FDT, slugified |
| Debugfs dir | Chip label matched in `/sys/kernel/debug/pinctrl/` |
| eGPIO / LPASS LPI pads | hw_db + live FDT LPASS LPI subnode scan |

### Offline mode

| Constant | Discovered from |
|---|---|
| TLMM node path | fdtget scan of `/soc@0` children for `-tlmm` or `-pinctrl` compatible |
| Compatible string | fdtget on the discovered TLMM node |
| GPIO count | gpio-ranges[3] cell in TLMM node (preferred) or ngpios property |
| gpio-line-names | fdtget on TLMM node |
| Reserved offsets | gpio-reserved-ranges in TLMM node |
| eGPIO / LPASS LPI pads | hw_db + DTB LPASS LPI subnode scan |


## Pintool Command Reference

### View a single GPIO

```bash
ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH view <gpio>"
```

Output has five sections:
1. **GPIO subsystem** — direction, value, consumer, reserved *(offline: shows banners)*
2. **Live kernel state** — MUX owner, GPIO line owner, active function/group *(offline: banner)*
3. **eGPIO / LPASS LPI status** — only shown for eGPIO-capable pads (see below)
4. **Hardware capabilities** — silicon-supported functions from hw_db or debugfs
5. **DTB configuration** — pinctrl subnodes in the named/user DTB for this GPIO
6. **Consistency warnings** — if DTB requests a function the silicon doesn't support

`<gpio>` can be: `gpio95`, `GPIO95`, `95`, or a gpio-line-name like `PCIe0-WAKE`.

### View all noteworthy GPIOs

```bash
ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH view"
```

Prints a compact table of all named, in-use, or reserved GPIOs with their
function and MUX owner.

### Rename a GPIO label

```bash
ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH configure <gpio> --name 'NewLabel' --save"
```

To clear a label:
```bash
ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH configure <gpio> --name '' --save"
```

### Set pull resistor and/or drive-strength

```bash
ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH configure <gpio> \
    --pull up|down|none \
    --drive-strength <mA> \
    --save"
```

Valid drive-strength values: 2, 4, 6, 8, 10, 12, 14, 16 (mA).

### Configure mux function

```bash
ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH configure <gpio> \
    --function <function_name> \
    --pull up|down|none \
    --drive-strength <mA> \
    --save"
```

Pintool validates the requested function against the silicon hardware table
**before** modifying the DTB. If the function is not supported, it prints
the available functions and exits with an error.

### Rollback DTB to last backup

```bash
# Live mode — restores from /boot/pintool-backups/
ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH rollback"

# Offline mode — restores from pintool-backups/ next to the user DTB
$PT_LOCAL --dtb /path/to/board.dtb rollback
```

### Interactive menu (live mode only)

```bash
ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH"
```


## eGPIO / LPASS LPI Safety Guards

Some Qualcomm chips share GPIO pads between the TLMM controller and the LPASS
LPI audio controller. Configuring these pads via TLMM while the LPASS LPI
subnode owns them has no effect and can corrupt audio configuration on reboot.

| Chip | eGPIO-capable range | Count |
|---|---|---|
| SA8775P (IQ-9075) | gpio126–148 | 23 |
| QCS8300 / QCS8275 (IQ-8275, Arduino Ventuno Q) | gpio110–132 | 23 |

Pintool enforces these rules automatically in both live and offline mode:

| Action | Result |
|---|---|
| `--function gpio` on a LPASS-claimed pad | **Blocked** — error names the LPI subnode |
| `--function egpio` on a LPASS-claimed pad | Allowed with a warning |
| `--direction/--value --save` (gpio-hog) on a LPASS-claimed pad | **Blocked** |
| `--pull` / `--drive-strength` on a LPASS-claimed pad | Allowed with a warning |

The `[eGPIO / LPASS LPI status]` section in `view` output shows whether a pad
is eGPIO-capable and whether the DTB currently claims it for LPASS LPI.


## Workflow: Querying a GPIO

1. **View the GPIO** to understand current state:
   ```bash
   ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH view gpio<N>"
   # or offline:
   $PT_LOCAL --dtb board.dtb view <N>
   ```

2. **Read the output sections** in order:
   - **Section 2 (Live kernel state):** who owns the MUX right now?
   - **Section 3 (eGPIO / LPASS LPI):** is this a shared pad? Is it claimed?
   - **Section 4 (Hardware capabilities):** what functions does silicon support?
     If only `gpio` is listed, no alternate function path exists in silicon — no
     DTB change can enable I2C/SPI/UART on this GPIO.
   - **Section 5 (DTB config):** what has been configured persistently?

3. **Cross-reference with debugfs directly** if you need raw data:
   ```bash
   ssh $DEVICE_HOST "sudo grep 'pin <N> ' /sys/kernel/debug/pinctrl/*/pinmux-pins"
   ```


## Workflow: Configuring a GPIO

1. **Check hardware capabilities first** (Section 4 of `pintool view`).
   If the requested function is not in the silicon table, it cannot be used.

2. **Check eGPIO status** (Section 3). If the pad is LPASS-claimed, using
   `--function gpio` will be blocked.

3. **Check MUX ownership** (Section 2, live only). If a kernel driver owns the MUX,
   your pinctrl change will be overridden when that driver activates its state.

4. **Apply the change** with `--save`. The tool:
   - Validates the function against silicon
   - Checks eGPIO / LPASS LPI ownership
   - Backs up the current DTB
   - Patches the DTB with a new pinctrl subnode
   - In live mode: configures GRUB to load the named DTB on next boot

5. **Reboot** to activate (live mode): `ssh $DEVICE_HOST "sudo reboot"`

6. **Verify** after reboot: `pintool view <gpio>` — Section 2 should show
   the new active function; Section 5 should show the new subnode.


## Workflow: Offline DTB Editing

Use offline mode to prepare or inspect DTB changes on a host machine before
deploying to a device.

```bash
# 1. Extract the DTB from the device
ssh $DEVICE_HOST "sudo cp /sys/firmware/fdt /tmp/board.dtb"
scp $DEVICE_HOST:/tmp/board.dtb ./board.dtb

# 2. Inspect and edit on the host
$PT_LOCAL --dtb board.dtb view 52
$PT_LOCAL --dtb board.dtb configure 52 --function qup1_se5 --pull up --save

# 3. Deploy to device
scp board.dtb $DEVICE_HOST:/boot/pintool-named-<board-slug>.dtb
ssh $DEVICE_HOST "sudo reboot"
```


## Reading the view Output

### Hardware capabilities section

```
[Hardware capabilities  (silicon — pinmux-functions)]
Supported functions:         gpio, qup1_se6, qup1_se7
```

This comes from the kernel driver's static silicon function table (via debugfs
in live mode, or hw_db JSON in offline mode). It is the definitive list of what
the hardware supports.

If the output says `gpio-only — no QUP/serial engine path in silicon`, the GPIO
has no path to any serial engine. This is a hardware constraint, not a software
configuration issue.

In offline mode without a matching hw_db entry, this section will note that
function validation is unavailable; use `--chip-db` to supply a function table.

### eGPIO / LPASS LPI status section

```
[eGPIO / LPASS LPI status]
  eGPIO-capable pad:           yes
  DTB claim:                   LPASS LPI subnode 'qua-mi2s-sclk-state'
                               WARNING: TLMM configuration of this pad has no
                               effect while LPASS LPI owns it.
```

Only shown for pads identified as eGPIO-capable in the hw_db. If the DTB
shows "none — safe to configure via TLMM", the pad can be configured normally.

### Live kernel state section

```
[Live kernel state  (debugfs pinmux-pins)]
MUX owner:                   sound
GPIO line owner:             (unclaimed)
Active function:             gpio
```

`MUX owner: sound` with `Active function: gpio` = the driver owns the pin but
it is in its **sleep/idle pinctrl state**. The driver will override any value you
set once it activates the active state. Do not use this GPIO as a free GPIO.

In offline mode this section shows `(offline — not available)` banners.

### Consistency warnings

```
WARNING: DTB node 'my-node' requests function 'qup1_se6' but silicon only supports: gpio
```

This means the DTB configuration will not work — the silicon cannot support the
requested function on this GPIO. Use a different GPIO that has the required function
in its hardware capability list.


## Reading pinmux-pins Output

Format:
```
pin <N> (<SYM>): <MUX_OWNER> <GPIO_OWNER> function <FUNC> group <GROUP>
```

| Output | Meaning |
|---|---|
| `(MUX UNCLAIMED) (GPIO UNCLAIMED)` | Pin is completely free |
| `sound (GPIO UNCLAIMED) function gpio` | Driver owns mux, pin in sleep/idle state |
| `sound (GPIO UNCLAIMED) function hs0_mi2s` | Driver actively driving alternate function |
| `87c4000.sdhci f100000.pinctrl:NNN` | Driver owns both mux and GPIO line |


## Error Messages and Remedies

| Error | Cause | Remedy |
|---|---|---|
| `Function 'X' is not supported by GPIO N in silicon` | Hardware limitation | Use a GPIO that lists this function in Section 4 |
| `gpio<N> is an eGPIO pad currently owned by LPASS LPI subnode '...'` | LPASS conflict | Use `--function egpio` to keep LPASS ownership, or remove the LPI subnode first |
| `Cannot add a gpio-hog on gpio<N> while it is claimed by LPASS LPI` | LPASS conflict | Remove the LPASS LPI subnode for this pad first |
| `ERROR: Offline mode requires: dtc, fdtget, fdtput` | Missing tools | `sudo apt-get install device-tree-compiler` |
| `ERROR: Cannot find TLMM gpiochip` | GPIO subsystem not loaded | Run as root; check `dmesg` for pinctrl driver errors |
| `ERROR: dtc decompile failed` | Corrupt DTB or dtc not installed | `sudo apt install device-tree-compiler`; use `pintool rollback` |
| `ERROR: Cannot export GPIO N` | Pin owned by a kernel driver | Check MUX owner in Section 2 |
| `(debugfs not available — run with sudo)` | Missing root permissions | Run pintool with `sudo` |
| `NOTE: pintool-named-*.dtb not found` | First run, no named DTB yet | The tool will create it on first `--save` operation |
| `--direction/--value without --save is not supported in offline mode` | Offline limitation | Add `--save` to write the change to the DTB |


## Named DTB and Migration

The named DTB path is derived from the board's model string. On first use,
it does not exist — `pintool view` works fine (reads live data), but DTB
changes with `--save` create it. If you previously used an older version of
pintool that wrote a differently-named DTB (e.g. `qcs8275-evk-named.dtb`),
copy it to the new discovered name shown in Section 5 of `pintool view`:

```bash
ssh $DEVICE_HOST "sudo cp /boot/<old-name>.dtb /boot/pintool-named-<board-slug>.dtb"
```


## Deploying Pintool to a Device

Copy `pintool.py` and the `hw_db/` JSON files from your local installation to
the device. The `hw_db/` directory must be a sibling of `pintool.py` on the
device for the bundled JSON lookup to work.

```bash
# Deploy pintool
scp $PINTOOL_DIR/pintool.py $DEVICE_HOST:$DEVICE_PINTOOL_PATH

# Deploy hw_db JSON files (needed for Hardware capabilities and eGPIO detection)
scp $PINTOOL_DIR/hw_db/*.json $DEVICE_HOST:$(dirname $DEVICE_PINTOOL_PATH)/hw_db/
```

If placing `hw_db/` elsewhere, use `--chip-db` to specify the path explicitly:

```bash
ssh $DEVICE_HOST "sudo python3 $DEVICE_PINTOOL_PATH --chip-db /path/to/hw_db/qcom,sa8775p-tlmm.json view 52"
```


## Contributing

Improvements to this skill — new workflows, additional chip support, corrected
command examples, or expanded error guidance — are welcome via pull request:

**https://github.com/qualcomm/qcom-pin-config**

Please read [CONTRIBUTING.md](CONTRIBUTING.md) before submitting. Contributions
must include the standard Qualcomm copyright header and SPDX identifier on any
new or modified source files.
