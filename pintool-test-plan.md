# pintool.py — Regression Test Plan

Tool version tested: **1.8**
Device under test: Qualcomm IQ-8275 EVK (`ubuntu@10.73.94.19`)
Pintool location on device: `/home/ubuntu/pintool.py`

All commands are run from the host over SSH unless noted otherwise.

---

## How to run

```bash
DEVICE=ubuntu@10.73.94.19
PT="sudo python3 /home/ubuntu/pintool.py"
ssh $DEVICE "$PT <args>"
```

A test **passes** when the actual output matches the expected output column.
A test **fails** when exit code, output, or behaviour differs from expected.

---

## Test Groups

| ID | Group | Description |
|----|-------|-------------|
| D-* | Discovery | Runtime hardware discovery at startup |
| V-* | View | `view` command — single pin and table modes |
| H-* | Hardware caps | Silicon function table parsing and display |
| C-* | Configure | `configure` command validation and write |
| E-* | Error handling | Graceful failures and error messages |
| G-* | GRUB setup | `grub-setup` command |
| EG-* | eGPIO safety | Live-mode safety guards for LPASS-claimed egpio pins |
| OF-* | Offline mode | Offline mode (--dtb) egpio view and configure guards |

**Device requirements by group:**
- D-*, V-*, H-*, C-*, E-*, G-*: IQ-8275 EVK (`ubuntu@10.73.94.19`) — existing device
- EG-01 to EG-02: IQ-8275 EVK — verifies no spurious egpio messages on a non-egpio device
- EG-03 to EG-07: **SA8775P / IQ-9075 device required** — not currently available; mark as pending
- OF-*: Laptop only — uses `/tmp/iq9075_evk.dtb` (already extracted)

```bash
# Laptop-only setup for OF tests
PT_LOCAL="python3 /home/ashokb/rebase/qualcomm-ide/packages/shared-tools/pinctl/pintool.py"
DTB="/tmp/iq9075_evk.dtb"
```

---

## D — Discovery Tests

### D-01 — TLMM chip is the largest pinctrl chip

**Command:**
```bash
ssh $DEVICE "$PT view 0" 2>&1 | grep -i 'chip\|tlmm\|f100000'
```

**Expected:** The tool selects `f100000.pinctrl` (main TLMM) as the chip, not any secondary controller (e.g., `3440000.pinctrl` which is the PMIC pinctrl). The view output for GPIO 0 should show TLMM data, not an error.

**Pass criteria:** Exit 0; GPIO 0 view output is non-empty and consistent with TLMM pin data.

**Background:** A prior regression selected `3440000.pinctrl` (sorted first alphabetically) instead of `f100000.pinctrl` (the TLMM). The fix prefers the chip whose label matches the discovered TLMM chip label from sysfs.

---

### D-02 — Pinctrl FDT node discovered without hardcoding

**Command:**
```bash
ssh $DEVICE "$PT view 52" 2>&1 | grep -i 'dtb\|/boot'
```

**Expected:** The DTB configuration section header shows a path like `/boot/pintool-named-<board-slug>.dtb`, derived from the board `/model` string — not a hardcoded path like `/boot/qcs8275-evk-named.dtb`.

**Pass criteria:** Path contains `pintool-named-` followed by a slug; no hardcoded SoC model string in the path.

---

### D-03 — Named DTB filename derived from board model

**Command:**
```bash
ssh $DEVICE "sudo fdtget /sys/firmware/fdt / model"
ssh $DEVICE "ls /boot/pintool-named-*.dtb 2>/dev/null"
```

**Expected:** The DTB filename is a slugified version of the `/model` string (lowercase, non-alphanumeric chars replaced with `-`, truncated to last 4 segments if longer). For IQ-8275 EVK this is typically `pintool-named-8275-pro-sku-evk.dtb` or similar.

**Pass criteria:** At least one `/boot/pintool-named-*.dtb` exists; the slug is derived from the model, not hardcoded.

---

### D-04 — Debugfs pinctrl directory matches TLMM chip label

**Command:**
```bash
ssh $DEVICE "$PT view 84" 2>&1 | grep 'Live kernel state' -A5
```

**Expected:** The Live kernel state section shows `a88000.spi` as MUX owner for GPIO 84 (which is on `qup1_se2`, owned by the SPI-TPM driver). If the wrong pinctrl directory were selected, the live state would be absent or incorrect.

**Pass criteria:** MUX owner for GPIO 84 shows `a88000.spi`, function `qup1_se2`.

---

## V — View Tests

### V-01 — `view` with no arguments prints compact table

**Command:**
```bash
ssh $DEVICE "$PT view"
```

**Expected:** A multi-line table listing all named, in-use, or reserved GPIOs with columns for GPIO number, name, direction/value, MUX owner, and active function. The table must include at minimum gpio41 (labeled `JLS1-25`) and gpio42 (labeled `JLS1-27`).

**Pass criteria:** Exit 0; output contains `JLS1-25` and `JLS1-27` entries; output has a consistent columnar format.

---

### V-02 — `view` by numeric offset

**Command:**
```bash
ssh $DEVICE "$PT view 52"
```

**Expected:** Four-section output for GPIO 52:
- Section 1 (GPIO subsystem): direction `input`, consumer `unused`
- Section 2 (Live kernel state): MUX owner `(unclaimed)`, GPIO line owner `(unclaimed)`
- Section 3 (Hardware capabilities): lists `qup1_se5` and `gpio` among supported functions
- Section 4 (DTB configuration): shows `qup-spi13-cs-state` and `qup-uart13-rx-state` nodes with function `qup1_se5`

**Pass criteria:** Exit 0; all four sections present; no "debugfs not available" if running with sudo.

---

### V-03 — `view` by `gpio<N>` prefix notation

**Command:**
```bash
ssh $DEVICE "$PT view gpio52"
```

**Expected:** Identical output to V-02.

**Pass criteria:** Exit 0; output matches V-02.

---

### V-04 — `view` by DTB gpio-line-name label

**Command:**
```bash
ssh $DEVICE "$PT view JLS1-25"
```

**Expected:** Four-section output for GPIO 41, which is labeled `JLS1-25` in the DTB `gpio-line-names`. The GPIO subsystem section should show the `JLS1-25` label; MUX owner and function should reflect the current kernel state of gpio41.

**Pass criteria:** Exit 0; output header shows `GPIO  41`; label `JLS1-25` appears in the output.

---

### V-05 — `view` by unlabeled connector pin name fails gracefully

**Command:**
```bash
ssh $DEVICE "$PT view JLS1-3"
```

**Expected:** Exit non-zero with a clear error that `JLS1-3` is not found in the gpio-line-names, and no partial output or traceback.

**Pass criteria:** Exit 1; error message mentions the name was not found; no Python traceback.

**Background:** JLS1 Pin 3 maps to GPIO 52 by the hardware connector table, but it has no `gpio-line-names` entry in the DTB. Users must refer to connector documentation or use the numeric GPIO offset directly.

---

### V-06 — `view` output: live state section not suppressed when debugfs is available

**Command:**
```bash
ssh $DEVICE "$PT view 52" 2>&1 | grep -A6 'Live kernel state'
```

**Expected:** Live kernel state section shows real data (`(unclaimed)` for GPIO 52), not `debugfs not available`.

**Pass criteria:** Section is present and contains MUX owner / GPIO line owner / Active function fields with real values.

**Background:** A prior regression showed "debugfs not available" for a pin that was simply absent from `pinmux-pins` (unclaimed pins may be omitted). The fix distinguishes "debugfs unavailable" from "pin not in pinmux-pins output".

---

### V-07 — `view` does not print duplicate NOTE messages

**Command:**
```bash
ssh $DEVICE "$PT view 52" 2>&1 | grep -c 'NOTE:'
```

**Expected:** At most 1 `NOTE:` line. Zero if the named DTB exists.

**Pass criteria:** `grep -c` output is `0` or `1`, never `2` or more.

**Background:** A prior regression called `_active_dtb_path()` twice (once for the section header, once for `get_dtb_pinctrl_groups()`), producing two `NOTE:` lines. The fix caches the result.

---

## H — Hardware Capabilities Tests

### H-01 — Hardware capabilities section populated from correct pinctrl dir

**Command:**
```bash
ssh $DEVICE "$PT view 84" 2>&1 | grep -A3 'Hardware capabilities'
```

**Expected:** `Supported functions` for GPIO 84 includes `qup1_se2` (the SPI function that the TPM driver uses on this GPIO).

**Pass criteria:** `qup1_se2` appears in the supported functions list for GPIO 84.

---

### H-02 — GPIO with no alternate function shows gpio-only message

**Command:**
```bash
ssh $DEVICE "$PT view 95" 2>&1 | grep -A3 'Hardware capabilities'
```

**Expected:** Supported functions shows only `gpio`, and the section notes that no QUP/serial engine path exists in silicon.

**Pass criteria:** `gpio` is listed; no `qup` function listed for GPIO 95.

---

### H-03 — `parse_hw_functions` reads single-line format correctly

**Command:**
```bash
ssh $DEVICE "$PT view 52" 2>&1 | grep -A2 'Hardware capabilities'
```

**Expected:** Supported functions lists multiple entries (`gpio`, `hs2_mi2s`, `qup1_se5`, etc.) — not an empty or single-entry list.

**Pass criteria:** At least 3 functions listed for GPIO 52.

**Background:** A prior regression had a `continue` statement after matching the function name token on a line, which skipped the GPIO group tokens on the same line. The fix removes the `continue` so the same line is scanned for group membership. The pinmux-functions format is single-line: `function N: name, groups = [ gpio0 gpio1 ... ]`.

---

## C — Configure Tests

### C-01 — Configure rejects function not in silicon table

**Command:**
```bash
ssh $DEVICE "$PT configure 52 --function qup1_se2 --save"
```

**Expected output:**
```
ERROR: Function 'qup1_se2' is not supported by GPIO 52 in silicon.
  Supported functions for gpio52: gpio, ddr_pxi2, hs2_mi2s, mdp_vsync, qdss_cti, qup1_se5
  Choose one of: gpio, ddr_pxi2, hs2_mi2s, mdp_vsync, qdss_cti, qup1_se5
```
Exit code: 1. DTB **not** modified.

**Pass criteria:** Exit 1; error names the rejected function; lists valid alternatives; DTB timestamp unchanged after the command.

**Test rationale:** This is the "SPI0_MISO on JLS1 Pin 3" use case. GPIO 52 is on `qup1_se5`; SPI0 uses `qup1_se2` (gpio84-87). These are different silicon serial engines — the routing is fixed in hardware. The tool must catch this before writing the DTB.

---

### C-02 — Configure accepts `gpio` function (always valid)

**Command:**
```bash
ssh $DEVICE "$PT configure 52 --function gpio --pull none --save" && \
ssh $DEVICE "$PT rollback"
```

**Expected:** Exit 0 on configure; DTB is written; rollback restores the previous DTB.

**Pass criteria:** Exit 0; view after configure shows new DTB node with `function: gpio`; rollback succeeds.

---

### C-03 — Configure accepts a silicon-supported function

**Command:**
```bash
ssh $DEVICE "$PT configure 52 --function qup1_se5 --pull up --drive-strength 4 --save" && \
ssh $DEVICE "$PT rollback"
```

**Expected:** Exit 0; DTB updated with new subnode specifying `qup1_se5`, pull-up, 4 mA drive strength; rollback restores prior state.

**Pass criteria:** Exit 0; view shows new node; rollback succeeds and view no longer shows the new node.

---

### C-04 — Configure with invalid drive-strength value is rejected

**Command:**
```bash
ssh $DEVICE "$PT configure 52 --drive-strength 3 --save"
```

**Expected:** Exit non-zero with an error that 3 mA is not a valid drive-strength value. Valid values are: 2, 4, 6, 8, 10, 12, 14, 16 mA.

**Pass criteria:** Exit 1; error message lists valid drive-strength options; DTB not modified.

---

### C-05 — Configure rename (gpio-line-name)

**Command:**
```bash
ssh $DEVICE "$PT configure 52 --name 'TEST-PIN-52' --save" && \
ssh $DEVICE "$PT view TEST-PIN-52" && \
ssh $DEVICE "$PT configure 52 --name '' --save"
```

**Expected:** After naming, `pintool view TEST-PIN-52` resolves to GPIO 52. After clearing the name, the label is gone.

**Pass criteria:** Rename resolves correctly; clear removes the label.

---

## E — Error Handling Tests

### E-01 — View without sudo shows appropriate message for debugfs section

**Command:**
```bash
ssh $DEVICE "python3 /home/ubuntu/pintool.py view 52" 2>&1 | grep -A3 'Live kernel state'
```

**Expected:** Live kernel state section appears but notes that debugfs requires root (or shows zeros/unknowns), rather than crashing.

**Pass criteria:** No Python traceback; section present with appropriate message.

---

### E-02 — View out-of-range GPIO number fails gracefully

**Command:**
```bash
ssh $DEVICE "$PT view 9999"
```

**Expected:** Exit non-zero with a clear error that GPIO 9999 does not exist on this chip. No traceback.

**Pass criteria:** Exit 1; error message mentions GPIO not found; no Python traceback.

---

### E-03 — Tool exits cleanly when TLMM chip is not found

This test is for environments where the pinctrl driver is not loaded. It is a manual / simulation test — inject a failure by temporarily renaming the sysfs path or running in a container. Expected behaviour: exit 1 with `ERROR: Cannot find TLMM gpiochip` message.

**Pass criteria (manual verification):** Descriptive error, no traceback.

---

## G — GRUB Setup Tests

### G-01 — `grub-setup` installs grub.d script with discovered DTB path

**Command:**
```bash
ssh $DEVICE "sudo python3 /home/ubuntu/pintool.py grub-setup" && \
ssh $DEVICE "cat /etc/grub.d/09-pintool-dtb"
```

**Expected:** Script is created/updated; the `devicetree` path inside refers to the discovered named DTB path (e.g., `/boot/pintool-named-8275-pro-sku-evk.dtb`), not a hardcoded path from a prior version.

**Pass criteria:** Script exists; path matches current `NAMED_DTB_PATH`; no hardcoded SoC-specific string.

---

### G-02 — `grub-setup` is idempotent (no duplicate devicetree lines)

**Command:**
```bash
ssh $DEVICE "sudo python3 /home/ubuntu/pintool.py grub-setup"
ssh $DEVICE "sudo python3 /home/ubuntu/pintool.py grub-setup"
ssh $DEVICE "grep 'devicetree' /boot/grub/grub.cfg | wc -l"
```

**Expected:** Running `grub-setup` twice does not add a second `devicetree` line to `grub.cfg`. The count should be 1 (or 0 if the script manages it via grub.d include only).

**Pass criteria:** `devicetree` count in grub.cfg is ≤ 1 after two runs.

**Background:** A prior regression inserted a new `devicetree` line on every `grub-setup` call without removing the previous one. The fix strips all existing `devicetree /boot/...` lines before inserting the correct one.

---

## EG — eGPIO Safety Guard Tests

These tests verify the pre-existing live-mode bug fix (plan Section 13).  EG-01 and
EG-02 run on the IQ-8275 EVK to confirm no regression on a non-eGPIO device.  EG-03
through EG-07 require an SA8775P (IQ-9075) device.

---

### EG-01 — Non-eGPIO device: no eGPIO messages on view

**Device:** IQ-8275 EVK (`ubuntu@10.73.94.19`)

**Command:**
```bash
ssh $DEVICE "$PT view 95" 2>&1 | grep -i 'egpio\|lpass\|lpi'
```

**Expected:** No output — no eGPIO-related lines appear for GPIO 95 on a device where
the QCS8300 chip has no eGPIO-capable pins (or none on gpio95).

**Pass criteria:** `grep` returns exit 1 (no matches); main `view` exit is 0.

---

### EG-02 — Non-eGPIO device: configure accepts --function gpio without egpio warning

**Device:** IQ-8275 EVK

**Command:**
```bash
ssh $DEVICE "$PT configure 52 --function gpio --save" 2>&1 | grep -i 'egpio\|lpass'
ssh $DEVICE "$PT rollback"
```

**Expected:** No eGPIO warning lines.  Configure succeeds normally (GPIO 52 on IQ-8275
has no eGPIO classification).

**Pass criteria:** `grep` returns exit 1 (no matches); configure exits 0.

---

### EG-03 — SA8775P: view egpio-capable pin shows eGPIO status section

**Device:** SA8775P / IQ-9075 (pending availability) — **mark as pending**

**Command:**
```bash
ssh $IQ9075_DEVICE "$PT view 126" 2>&1 | grep -A6 'eGPIO'
```

**Expected:**
```
[eGPIO / LPASS LPI status]
  This pin is an eGPIO-capable pad (SA8775P gpio126 ↔ LPASS LPI gpio0).
  Current DTB: claimed by LPASS LPI subnode '...' (function: qua_mi2s_sclk).
  WARNING: Configuring this pin via TLMM pinctrl sub-nodes while LPASS LPI owns it
           has no effect and may cause unexpected behavior on boot.
```

**Pass criteria:** Exit 0; `[eGPIO / LPASS LPI status]` section present; names the
owning LPI subnode and its audio function.

---

### EG-04 — SA8775P: `--function gpio` blocked on LPASS-claimed egpio pin

**Device:** SA8775P / IQ-9075 — **mark as pending**

**Command:**
```bash
ssh $IQ9075_DEVICE "$PT configure 126 --function gpio --save"
```

**Expected:**
```
ERROR: gpio126 is an eGPIO pad currently owned by LPASS LPI subnode '<name>'.
  Use --function egpio to keep LPASS LPI ownership, or see the LPASS LPI subnode
  to remove the audio config first.
```
Exit code: 1.  DTB **not** modified.

**Pass criteria:** Exit 1; error identifies the LPI subnode; DTB timestamp unchanged.

**Rationale:** Corresponds to the root-cause bug: `_validate_hw_function` previously
returned `True` unconditionally for `func == 'gpio'` (line 1260–1261), allowing a
write that would corrupt the LPASS LPI audio configuration on reboot.

---

### EG-05 — SA8775P: `--function egpio` allowed with warning on LPASS-claimed pin

**Device:** SA8775P / IQ-9075 — **mark as pending**

**Command:**
```bash
ssh $IQ9075_DEVICE "$PT configure 126 --function egpio --save" 2>&1
ssh $IQ9075_DEVICE "$PT rollback"
```

**Expected:** Exit 0; output includes a warning that LPASS LPI ownership will be
removed.  DTB is modified; rollback restores it.

**Pass criteria:** Exit 0; warning message present; rollback succeeds.

---

### EG-06 — SA8775P: gpio-hog blocked on LPASS-claimed egpio pin

**Device:** SA8775P / IQ-9075 — **mark as pending**

**Command:**
```bash
ssh $IQ9075_DEVICE "$PT configure 126 --direction output --value 0 --save"
```

**Expected:**
```
ERROR: Cannot add a gpio-hog on gpio126 while it is claimed by LPASS LPI subnode '<name>'.
```
Exit code: 1.  DTB **not** modified.

**Pass criteria:** Exit 1; error message names the owning LPI subnode; DTB unchanged.

---

### EG-07 — SA8775P: `--pull` on LPASS-claimed pin shows warning but proceeds

**Device:** SA8775P / IQ-9075 — **mark as pending**

**Command:**
```bash
ssh $IQ9075_DEVICE "$PT configure 126 --pull none --save" 2>&1
ssh $IQ9075_DEVICE "$PT rollback"
```

**Expected:** Exit 0; output includes a warning that pull settings on LPASS-claimed
pins may be ignored by the kernel.  DTB is modified; rollback restores it.

**Pass criteria:** Exit 0; warning present; configure does not error out.

---

### EG-08 — SA8775P: non-gpio/egpio function blocked on egpio-capable pin (regression)

**Device:** SA8775P / IQ-9075 — **mark as pending**

**Command:**
```bash
ssh $IQ9075_DEVICE "$PT configure 126 --function qup3_se0 --save"
```

**Expected:** Exit 1 with the existing hardware-function-list error — `qup3_se0` is
not in gpio126's function list (`gpio`, `egpio` only).  This already works in v1.8;
this test guards against regression.

**Pass criteria:** Exit 1; error names `qup3_se0` as unsupported; lists `gpio` and
`egpio` as the valid choices.

---

## OF — Offline Mode Tests

These tests run entirely on the laptop using `--dtb /tmp/iq9075_evk.dtb`.  No SSH
or physical device is required.  Run after the offline-mode implementation is merged.

```bash
PT_LOCAL="python3 /home/ashokb/rebase/qualcomm-ide/packages/shared-tools/pinctl/pintool.py"
DTB="/tmp/iq9075_evk.dtb"
```

---

### OF-01 — Offline view: egpio-capable pin shows eGPIO status section

**Command:**
```bash
$PT_LOCAL --dtb $DTB view 126 2>&1 | grep -A6 'eGPIO'
```

**Expected:** `[eGPIO / LPASS LPI status]` section present; identifies LPASS LPI
subnode and audio function (`qua_mi2s_sclk` for gpio126 on IQ9075 EVK DTB).

**Pass criteria:** Exit 0; eGPIO section present and names the LPI subnode.

---

### OF-02 — Offline view: egpio pin not in LPI subnodes shows "safe to configure"

**Command:**
```bash
$PT_LOCAL --dtb $DTB view 148 2>&1 | grep -A4 'eGPIO'
```

**Expected:**
```
  Current DTB: not claimed by any LPASS LPI subnode (safe to configure via TLMM).
```
GPIO 148 is egpio-capable but was not referenced by any LPI subnode in the IQ9075 EVK
DTB (verify during test execution — adjust GPIO number if needed).

**Pass criteria:** Exit 0; "safe to configure" message present; no warning about LPASS
ownership.

---

### OF-03 — Offline configure: `--function gpio` blocked on LPASS-claimed egpio pin

**Command:**
```bash
$PT_LOCAL --dtb $DTB configure 126 --function gpio --save
```

**Expected:** Exit 1; error message names the owning LPI subnode; DTB not modified.

**Pass criteria:** Exit 1; error matches the egpio ownership message; DTB file mtime
unchanged.

---

### OF-04 — Offline configure: `--function egpio` allowed with warning

**Command:**
```bash
cp $DTB /tmp/iq9075_test.dtb
$PT_LOCAL --dtb /tmp/iq9075_test.dtb configure 126 --function egpio --save 2>&1
```

**Expected:** Exit 0; warning about LPASS LPI ownership removal; DTB modified.

**Pass criteria:** Exit 0; warning present; `/tmp/iq9075_test.dtb` has a newer mtime.

---

### OF-05 — Offline configure: gpio-hog blocked on LPASS-claimed egpio pin

**Command:**
```bash
$PT_LOCAL --dtb $DTB configure 126 --direction output --value 0 --save
```

**Expected:** Exit 1; error names the owning LPI subnode.

**Pass criteria:** Exit 1; error message correct; DTB not modified.

---

### OF-06 — Offline view: non-egpio pin has no eGPIO section

**Command:**
```bash
$PT_LOCAL --dtb $DTB view 52 2>&1 | grep -i 'egpio\|lpass'
```

**Expected:** No eGPIO or LPASS lines in output for gpio52, which is not egpio-capable
(gpio0–125 on SA8775P are exclusively TLMM-controlled).

**Pass criteria:** `grep` returns exit 1 (no matches); `view 52` itself exits 0.

---

### OF-07 — Offline view: `view` table lists named GPIOs from DTB

**Command:**
```bash
$PT_LOCAL --dtb $DTB view
```

**Expected:** Compact table with at least the named GPIOs from the IQ9075 EVK DTB
`gpio-line-names` property.  Live-only columns show `—`.

**Pass criteria:** Exit 0; at least one named GPIO row present; no traceback.

---

### OF-08 — Offline tools missing: clear error before any work

**Command:**
```bash
PATH=/usr/bin $PT_LOCAL --dtb $DTB view 0
```
(Run with a PATH that excludes `dtc`/`fdtget`/`fdtput` — adjust as needed.)

**Expected:**
```
ERROR: Offline mode requires: dtc, fdtget, fdtput
  Install with: sudo apt-get install device-tree-compiler
```
Exit 1 before any DTB reads.

**Pass criteria:** Exit 1; all three tool names mentioned in the error; no partial output.

---

## Results Log

Use this table to record outcomes each time the test suite is run.

| ID | Description | Date | Version | Result | Notes |
|----|-------------|------|---------|--------|-------|
| D-01 | TLMM chip selected correctly | 2026-11-10 | 1.8 | PASS | f100000.pinctrl selected; 3440000.pinctrl correctly skipped |
| D-02 | Pinctrl FDT node not hardcoded | 2026-11-10 | 1.8 | PASS | Path: `/boot/pintool-named-8275-pro-sku-evk.dtb` |
| D-03 | Named DTB slug from board model | 2026-11-10 | 1.8 | PASS | Slug derived from `/model` property |
| D-04 | Debugfs dir matches TLMM label | 2026-11-10 | 1.8 | PASS | GPIO 84 shows a88000.spi / qup1_se2 |
| V-01 | `view` compact table | 2026-11-10 | 1.8 | PASS | JLS1-25 (gpio41) and JLS1-27 (gpio42) present |
| V-02 | `view 52` numeric offset | 2026-11-10 | 1.8 | PASS | All 4 sections populated; DTB shows qup-spi13/uart13 nodes |
| V-03 | `view gpio52` prefix notation | 2026-11-10 | 1.8 | PASS | Identical output to V-02 |
| V-04 | `view JLS1-25` by label | 2026-11-10 | 1.8 | PASS | Resolves to GPIO 41 |
| V-05 | `view JLS1-3` unlabeled name | 2026-11-10 | 1.8 | PASS | Exit 1, clean error; no traceback |
| V-06 | Live state not suppressed when debugfs available | 2026-11-10 | 1.8 | PASS | Section shows real unclaimed state |
| V-07 | No duplicate NOTE messages | 2026-11-10 | 1.8 | PASS | 0 NOTE lines (named DTB exists) |
| H-01 | HW caps populated from correct pinctrl dir | 2026-11-10 | 1.8 | PASS | GPIO 84 shows qup1_se2 |
| H-02 | gpio-only GPIO shows no QUP functions | 2026-11-10 | 1.8 | PASS | GPIO 95: only `gpio` listed |
| H-03 | parse_hw_functions reads single-line format | 2026-11-10 | 1.8 | PASS | GPIO 52 shows 6 functions |
| C-01 | Reject function not in silicon (SPI0_MISO on gpio52) | 2026-11-10 | 1.8 | PASS | Exit 1; lists valid alternatives; DTB unchanged |
| C-02 | Accept `gpio` function | — | — | — | Not run (would modify DTB) |
| C-03 | Accept silicon-supported function | — | — | — | Not run (would modify DTB) |
| C-04 | Reject invalid drive-strength | — | — | — | Not run |
| C-05 | Rename gpio-line-name | — | — | — | Not run |
| E-01 | View without sudo | — | — | — | Not run |
| E-02 | Out-of-range GPIO number | — | — | — | Not run |
| E-03 | TLMM not found (simulation) | — | — | — | Manual test |
| G-01 | grub-setup installs correct script | 2026-11-10 | 1.8 | PASS | Script uses discovered DTB path |
| G-02 | grub-setup idempotent | 2026-11-10 | 1.8 | PASS | No duplicate devicetree lines |
| EG-01 | No eGPIO messages on non-eGPIO device (IQ8275) | — | — | — | Run on IQ8275 after implementation |
| EG-02 | No eGPIO warning on --function gpio on IQ8275 | — | — | — | Run on IQ8275 after implementation |
| EG-03 | View egpio pin shows eGPIO status section | — | — | PENDING | SA8775P device required |
| EG-04 | --function gpio blocked on LPASS-claimed pin | — | — | PENDING | SA8775P device required |
| EG-05 | --function egpio allowed with warning | — | — | PENDING | SA8775P device required |
| EG-06 | gpio-hog blocked on LPASS-claimed pin | — | — | PENDING | SA8775P device required |
| EG-07 | --pull shows warning on LPASS-claimed pin | — | — | PENDING | SA8775P device required |
| EG-08 | Non-gpio/egpio function blocked (regression) | — | — | PENDING | SA8775P device required |
| OF-01 | Offline view egpio pin shows eGPIO section | — | — | — | Run on laptop after implementation |
| OF-02 | Offline view: unclaimed egpio pin shows safe | — | — | — | Run on laptop after implementation |
| OF-03 | Offline --function gpio blocked on LPASS pin | — | — | — | Run on laptop after implementation |
| OF-04 | Offline --function egpio allowed with warning | — | — | — | Run on laptop after implementation |
| OF-05 | Offline gpio-hog blocked on LPASS pin | — | — | — | Run on laptop after implementation |
| OF-06 | Offline view non-egpio pin has no eGPIO section | — | — | — | Run on laptop after implementation |
| OF-07 | Offline view table lists named GPIOs from DTB | — | — | — | Run on laptop after implementation |
| OF-08 | Missing tools gives clear error before any work | — | — | — | Run on laptop after implementation |
