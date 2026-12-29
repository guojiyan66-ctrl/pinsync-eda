---
name: pinsync-eda
description: >-
  Bidirectional JLCEDA / EasyEDA Pro schematic <-> embedded firmware agent
  (ESP32, STM32F103, RP2040): audit schematics against firmware, detect MCU pin
  & electrical hazards (input-only pins, strapping boot traps, ADC2/Wi-Fi
  conflicts, missing I2C pull-ups), generate compilable BSP & bring-up self-test
  firmware, emit verified 10-grid-aligned JLCEDA Source API ECO writeback
  scripts, and synthesize clean 0-DRC schematics directly from firmware pin
  definitions (`pinsync synth-sch`).
---

# PinSync-EDA Agent Skill

> Contest tag: `#嘉立创EDA AI生态热身赛`
> Compatible with Antigravity, Claude Code, Codex, Trae, and any OpenAI/Gemini/Anthropic agent host.

## Core Guardrails (Non-Negotiable)

1. **Never guess pin numbers, API signatures, or electrical rules from memory.** Always run the deterministic `pinsync` CLI engine first and base every fix on its structured JSON/Markdown diagnostics.
2. **Never concurrently mutate `.eprj3` files on disk while a live JLCEDA Pro session owns the same project.** Use offline `.eprj3` mode OR live `--live` CLI mode, never both simultaneously on the same folder.
3. **Never close sessions with `origin: "user"`.** Any session opened by CLI automation must be closed with `--destroy`.
4. **Every ECO writeback must align to 10-grid steps and await `SCH_Document.waitForAllDocsConsistent()` before `SCH_Drc.check(true, false, true)`.**

## Standard 5-Step Closed-Loop Workflow

### Step 1: Probe JLCEDA Pro & Toolchain
```bash
pinsync doctor
```
Verify `edaDoctor.ok === true` (for live mode) and confirm `arduinoCli` path if compile verification is needed.

### Step 2: Extract Canonical Hardware IR (G1)
```bash
# Offline .eprj3 or Protel2 .net:
pinsync extract --source <path/to/project.eprj3> --out tmp/ir.json

# Or live from the currently open JLCEDA Pro window:
pinsync extract --live --out tmp/ir.json
```

### Step 3: Deterministic MCU Electrical Linting (G2)
```bash
pinsync lint --source tmp/ir.json --wifi --format markdown
```
Inspect every `ERROR`/`WARNING` finding and the dynamically computed `available_safe_gpios` pool.

### Step 4: Bidirectional Schematic <-> Firmware Diff (G3)
```bash
pinsync diff --source tmp/ir.json --firmware <path/to/firmware> --format markdown
```
Review `PIN_SWAP` and `PIN_MISMATCH` rows with exact file and line numbers.

### Step 5: Closed-Loop Self-Healing, ECO Writeback & Compile Verification (G4 + G5)
```bash
# Generate verified ECO plan + runnable JLCEDA Source API script + patched firmware + compile check:
pinsync agent-fix --source <path/to/project.eprj3> --firmware <path/to/firmware> --wifi --out tmp/fix_out --verify-bsp

# Or generate standalone BSP + bring-up self-test sketch and compile with arduino-cli:
pinsync gen-bsp --source tmp/ir.json --out tmp/bsp --verify
```
When the user confirms applying schematic changes to an open JLCEDA Pro window, run `pinsync agent-fix ... --apply-live-eco` (or invoke `tmp/fix_out/apply_eco.js` through `lceda-pro invoke --code-file`) and report the post-ECO `sch_Drc.check` count.

### Step 6: Code-to-Schematic Synthesis (Firmware → 0-DRC JLCEDA Schematic)
When the user starts from embedded firmware (`board_pins.h` / `.ino` / `.c`) and wants to generate or redraw a clean schematic directly in JLCEDA Pro:
```bash
# Generate target IR + 10-grid JLCEDA Source API builder script (auto-remaps unsafe GPIOs):
pinsync synth-sch --firmware <path/to/firmware> --wifi --out tmp/synth_out

# Execute directly in a running JLCEDA Pro window and verify 0 DRC + 0 Lint + 0 Diff:
pinsync synth-sch --firmware <path/to/firmware> --out tmp/synth_out --apply-live
```
This automatically synthesizes the MCU minimum system (decoupling caps + EN reset RC), auto-adds 4.7kOhm I2C pull-ups, groups SPI/I2S/I2C/Encoder/LED/ADC peripheral blocks onto non-overlapping 10-grid A4 zones, marks unused pins No-Connect, and verifies `sch_Drc.check` = 0.
