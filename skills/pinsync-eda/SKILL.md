---
name: pinsync-eda
description: >-
  Audit JLCEDA/EasyEDA Pro schematics against embedded firmware (ESP32, STM32,
  RP2040), catch MCU pin/electrical hazards, generate compilable BSP & bring-up
  self-test firmware, and write verified ECO fixes back through lceda-pro CLI.
---

# PinSync-EDA Skill

> Draft v0.1 — aligned with `ACCEPTANCE.md` (#嘉立创EDA AI生态热身赛).

## Workflow

1. **Detect environment**: Run `pinsync doctor` and confirm `lceda-pro` / `easyeda-pro` version and bridge connection.
2. **Extract Hardware IR**: Extract netlist, components, and pin topology from `.eprj3` (offline) or live `lceda-pro` CLI session (never concurrently mutate `.eprj3` files while a live editor session owns the project).
3. **Static MCU Lint**: Run deterministic rules against the MCU constraint library (`rules/`) to catch input-only pin misuse, strapping pin conflicts, ADC2/Wi-Fi conflicts, missing I²C pull-ups, and power errors.
4. **Firmware Diff**: Parse target firmware pin macros/config and diff against the schematic netlist.
5. **Closed-loop Fix & Verify**:
   - Propose firmware patch OR `lceda-pro` Source API schematic ECO fix;
   - Re-run `pinsync lint`, `pinsync diff`, `eda.sch_Drc.check`, and compiler verification (`arduino-cli compile`) until violations reach zero.
