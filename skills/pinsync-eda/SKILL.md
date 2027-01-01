---
name: pinsync-eda
description: >-
  Bidirectional JLCEDA / EasyEDA Pro schematic <-> embedded firmware agent
  (ESP32, ESP32-S3, ESP32-C3, STM32F103, RP2040): audit schematics against
  firmware, detect MCU pin, STM32 Alternate-Function (AF) pinmux, and semantic
  voltage-domain ERC hazards (input-only pins, strapping/USB-JTAG/PSRAM boot
  traps, ADC2/Wi-Fi conflicts, 5V-to-3.3V overdrive & I2C pull-up rail
  mismatch), generate compilable BSP & bring-up self-test firmware, emit
  verified 10-grid-aligned JLCEDA Source API ECO writeback scripts, synthesize
  clean 0-DRC schematics directly from firmware pin definitions (`pinsync
  synth-sch`), and auto-tidy / relayout any existing JLCEDA schematic with
  13-rule geometry audit gate + PMARS Refine auto-heal (`pinsync tidy` /
  `pinsync audit-layout`).
---

# PinSync-EDA Agent Skill

> Contest tag: `#嘉立创EDA AI生态热身赛`
> Compatible with Antigravity, Claude Code, Codex, Trae, and any OpenAI/Gemini/Anthropic agent host.

## Core Guardrails (Non-Negotiable)

1. **Never guess pin numbers, API signatures, or electrical rules from memory.** Always run the deterministic `pinsync` CLI engine first and base every fix on its structured JSON/Markdown diagnostics.
2. **Never concurrently mutate `.eprj3` files on disk while a live JLCEDA Pro session owns the same project.** Use offline `.eprj3` mode OR live `--live` CLI mode, never both simultaneously on the same folder.
3. **Never close sessions with `origin: "user"`.** Any session opened by CLI automation must be closed with `--destroy`.
4. **Target the exact JLCEDA window when multiple windows are open.** Run `pinsync doctor` first to inspect `edaSessions`, then pass `--project <title-substring>` (or `--session <sessionId>`). Never call `openProject` on a project that is already open in a user window (it spawns duplicate windows and can stall the old session).
5. **Every ECO writeback, synthesized schematic, or tidy pass MUST obey the Anti-Overlap Schematic Drafting Standard (`rules/drafting_standards.yaml`)**, dynamically injected into all JS generators:
   - **10-Grid Alignment**: Snap all wire/flag/label coordinates to clean grid multiples (`even-pin` 2P/4P/6P headers must be placed at `y` ending in `5` so all pins land on the 10-grid).
   - **Single-Source Net Naming**: Whenever a wire connects to a `Power`/`Ground` NetFlag or explicit `addNetLabel`, **omit `net` in `SCH_SourcePrimitiveWire.add`** so JLCEDA never stamps duplicate vertical/midline wire text overlapping flags or component bodies.
   - **Outward-Aligned Zero-Wire-Underlay NetLabels**: Left-side pin stubs extend by `leftStubLength` (`30`) and set `alignMode = 8` (`ESCH_PrimitiveTextAlignMode.RIGHT_MIDDLE`) with child text offset outward by `netlabel_anchor_gap` (`-4u`); right-side & rightward L-bend stubs set `alignMode = 2` (`LEFT_MIDDLE`) with child text offset `+4u` outward. The electrical anchor dot stays locked on the 5-grid wire tip (`0 DRC`), while text has clean whitespace from both the green wire and the gray anchor dot.
   - **L-Bend Horizontal Labels for Top/Bottom Pins**: For vertical pins (e.g., top IC pins, pull-up resistor bottom pins, vertical divider midpoints), route an L-shaped horizontal stub (`20` vertical + `20` horizontal) before placing an upright `addNetLabel` clear of component bodies.
   - **Zero Text-on-Wire, Wire-Crossing & Attribute Overlap**: Neither NetLabels nor component identifiers (`Designator`, `Name`, `Value`) may cross or touch any schematic wire, pin lead, component body, or flag; avoid wire-to-wire crossings (`avoid_wire_crossings: true`, preferring straight or non-crossing escape paths whenever a 0-crossing route exists); resolve template text (`={Manufacturer Part}` / `={Value}`), relocate colliding component attributes via `SCH_SourcePrimitiveComponent.updateAttribute`, and lift Power NetFlag `Name` attributes to `power_flag_label_offset` (`+15` vs JLCEDA's flush `+10`) so underscores (`VBUS_5V`, `VCC_LED`) never touch the red power T-bar.
   - **Modular Circuit Grouping, Dashed Framing & Titling**: Classify circuit blocks by functional topology and power rails, enclose each module in a clean dashed rounded frame (`ESCH_PrimitiveLineType.DASHED`, `#4A6B8A`, transparent fill), and place a numbered bold engineering title (`#1F4E79`, `14u`) cleanly above the top-left corner of each frame with uniform `20u` gutters (`target_frame_gutter: 20`), aligned row heights (`align_row_heights: true`), conservative NetLabel bbox margins, and idempotent redraws.
   - **Dynamic Row-Grid Layout & Textbook Circuit Topology (`layout_topology`)**: Pack modules onto a balanced two-row A4 grid (`Row 1: Y 470..790` for Power/Reset, MCU Core, and Primary Bus; `Row 2: Y 205..425` for Peripherals, strictly `15u` above the bottom-right A4 title block `X >= 460, Y <= 190`, with cross-row vertical column snapping and `20u` equal gutters); prefer real Power T-bar (UP) and Ground (DOWN) symbols over plain text NetLabels on power pins; use shared decoupling buses, vertical stacked RC/voltage dividers with horizontal T-taps (`SCH_PrimitiveWire.create`), and direct-wired I2C pull-ups with zero wire crossings.
   - **Wait Barrier & DRC**: Always await `SCH_Document.waitForAllDocsConsistent()` before `SCH_Drc.check(true, false, true)` and confirm 0 violations.
6. **Mandatory Visual PNG Verification after Live Schematic Edits.** Never declare `agent-fix --apply-live-eco`, `synth-sch --apply-live`, or `tidy` finished based solely on `DRC = 0`; always inspect the exported PNG screenshot (`after_tidy.png` / `synth_schematic.png`) to confirm zero overlapping labels, pin numbers, flags, or component bodies.

## Standard 7-Step Closed-Loop Workflow

### Step 1: Probe JLCEDA Pro & Toolchain
```bash
pinsync doctor
```
Verify `edaDoctor.ok === true` (for live mode) and confirm `arduinoCli` path if compile verification is needed.

### Step 2: Extract Canonical Hardware IR (G1)
```bash
# Offline .eprj3 or Protel2 .net:
pinsync extract --source <path/to/project.eprj3> --out tmp/ir.json

# Or live from the currently open JLCEDA Pro window (use --project if multiple windows are open):
pinsync extract --live --project <project-name> --out tmp/ir.json
```

### Step 3: Deterministic MCU Electrical, AF Pinmux & Semantic Voltage-Domain Linting (G2)
```bash
pinsync lint --source tmp/ir.json --wifi --strict-power --format markdown
```
Supports **ESP32 / ESP32-S3 (`--octal-psram`) / ESP32-C3 / STM32F103C8T6 (AF + 5V-tolerant `FT` matrix) / RP2040**. Inspect every `ERROR`/`WARNING` finding and the dynamically computed `available_safe_gpios` pool.

### Step 4: Bidirectional Schematic <-> Firmware Diff & Schematic Revision Diff (G3)
```bash
# Diff schematic vs firmware (supports #ifdef via -D, macro chains, enum, and platformio.ini build_flags):
pinsync diff --source tmp/ir.json --firmware <path/to/firmware> -D BOARD_V2 --format markdown

# Semantic schematic revision diff (BOM/LCSC delta, pin rewires, ERC risk regressions, firmware blast-radius):
pinsync sch-diff --before rev1.eprj3 --after rev2.eprj3 --firmware <path/to/firmware> --fail-on-regression
```
Review `PIN_SWAP`, `PIN_MISMATCH`, and newly broken firmware lines with exact file and line numbers.

### Step 5: Closed-Loop Self-Healing, ECO Writeback & Compile Verification (G4 + G5)
```bash
# Generate verified ECO plan + runnable JLCEDA Source API script + patched firmware + compile check:
pinsync agent-fix --source <path/to/project.eprj3> --firmware <path/to/firmware> --wifi --out tmp/fix_out --verify-bsp

# Or generate standalone BSP + bring-up self-test sketch and compile with arduino-cli:
pinsync gen-bsp --source tmp/ir.json --out tmp/bsp --verify
```
When the user confirms applying schematic changes to an open JLCEDA Pro window, run `pinsync agent-fix ... --apply-live-eco` (or invoke `tmp/fix_out/apply_eco.js` through `lceda-pro invoke --code-file`) and report the post-ECO `sch_Drc.check` count.

### Step 6: Board-Ready Code-to-Schematic Synthesis (Firmware → 0-DRC JLCEDA Schematic)
When the user starts from embedded firmware (`board_pins.h` / `.ino` / `.c`) for **ESP32 / ESP32-S3 / ESP32-C3 / STM32F103C8T6 / RP2040** and wants to generate or redraw a clean schematic directly in JLCEDA Pro (using declarative `rules/lcsc_parts.yaml`, searchable via `pinsync search-part`):
```bash
# Generate full board-ready schematic (USB-C 5V->3.3V AMS1117 power tree + STM32 8MHz crystal / RP2040 12MHz crystal + W25Q128 QSPI Flash):
pinsync synth-sch --firmware <path/to/firmware> --board-ready --wifi --out tmp/synth_out

# Or generate Route-A plug-in DevKit baseboard (38P ESP32 dual 1x19 female headers, Li-Ion/TP4056/5V-Boost/SS14 + OLED/TF/EC11 RC debounce):
pinsync synth-sch --firmware <path/to/firmware> --devkit-baseboard --with-power --out tmp/baseboard_out

# Execute directly in a running JLCEDA Pro window and verify 0 DRC + 0 Lint + 0 Diff:
pinsync synth-sch --firmware <path/to/firmware> --board-ready --out tmp/synth_out --apply-live
```
This automatically synthesizes the MCU minimum system (shared decoupling bus + vertical reset RC with T-tap, plus 4P SWD debug header for STM32/RP2040), auto-adds direct-wired 4.7kOhm I2C pull-ups (supporting simultaneous BME280 + OLED on shared I2C), upgrades buzzer/relay/motor outputs to **NPN S8050 low-side transistor drivers**, dynamically packs all peripheral modules onto an aligned two-row A4 grid with equal `20u` gutters and real Power/Ground symbols, marks unused pins No-Connect, and verifies `sch_Drc.check` = 0.

### Step 7: Audit, Auto-Tidy, Full Modular Relayout & Geometry Quality Gate (`pinsync tidy` / `pinsync audit-layout`)
When an existing JLCEDA Pro schematic has overlapping wire/label text, off-grid stubs, or disorganized placement:
```bash
# In-place anti-overlap cleanup + modular dashed framing (never moves parts):
pinsync tidy --project <project-name> --page <sheet-name> --out tmp/tidy_out

# Full two-row A4 modular auto-relayout (re-packs parts + rebuilds clean nets + 0-diff equivalence proof):
pinsync tidy --project <project-name> --relayout --out tmp/relayout_out

# Standalone read-only 13-rule geometry & visual quality gate (frame overlap, A4 border/title-block clearance, NetLabel/attr/netflag/wire-on-pin-shaft collisions, component & attr frame escapes, 0 DRC):
pinsync audit-layout --project <project-name> --format markdown
```
Both `synth-sch --apply-live` and `tidy` automatically enforce the 13-rule electrical + geometry quality gate and run up to 2 **PMARS Refine** auto-heal passes (dynamically tightening margins/gaps and re-verifying) before reporting `converged: true`.

### Step 8: PCB-Side Pin-Barycenter Placement, ULTRA_FAST Finishing & 15-Rule DFM Audit (`pinsync pcb-place` / `pinsync pcb-finish` / `pinsync pcb-audit`)
After updating PCB from schematic, automatically organize stacked footprints using mechanical-edge + pin-barycenter placement (USB-C flush on TOP edge with outward opening, **DevKit dual-row socket mechanical lock** for `1x19P/1x15P/1x20P` carrier boards at exact `25.40/22.86/17.78 mm` pitch with tall-connector keepout, top-row/vertical-edge perimeter headers, crystal + load capacitors paired directly beside MCU OSC pins, vertical/tight decoupling caps `< 3 mm` beside distinct IC VDD pads, post-placement **Auto-Fit compact board outline & horizontal centering**, HPWL `0°/90°/180°/270°` orientation optimization, strictly idempotent rounded Board Outline + 4× M3 corner holes, and **footprint-body-envelope silkscreen de-overlap** clear of component outlines); then run `ULTRA_FAST` autorouting (wide power trace class), **post-route Rule 15 acute/90° bend auto-healer with per-fix DRC rollback**, dual-layer solid GND copper pour (with automatic `objs[0]` Clearance/slot-collision GND track healing), deterministic IPC-2221 trace/via/LDO thermal budget check, true-scale SVG visual preview, 15-rule DFM audit (including Rule 15 acute `< 85°` acid-trap / `90°` trace-bend angle checks), and safety-gated JLCPCB Gerber/BOM/CPL export with automated Gerber release-pack layer verification (`audit_gerber_release_zip`):
```bash
# Live PCB pre-placement + USB-C edge flush + crystal/load-cap pairing + HPWL rotation + rounded outline + 4x M3 holes + silkscreen tidy:
pinsync pcb-place --live --apply-live --import-changes --board-outline --mounting-holes --tidy-silkscreen --project <project-name> --out tmp/pcb_place_out

# Live PCB finishing: ULTRA_FAST autoroute -> dual-layer solid GND pour (inset >=0.4mm) -> SVG preview -> safety-gated JLCPCB Gerber/BOM/CPL pack:
pinsync pcb-finish --autoroute --clear-routing --pour-gnd --tidy-silkscreen --export-preview --export-fab --project <project-name> --out tmp/pcb_finish_out

# Live JLCEDA Pro 15-rule PCB audit + schematic BOM parity & room suggestions:
pinsync pcb-audit --live --project <project-name> --schematic tmp/ir.json --format markdown

# Offline .eprj3 / .epcb2 PCB DFM audit:
pinsync pcb-audit --source <path/to/project.eprj3> --format markdown
```
Audits all 15 JLCPCB rules: native JLCEDA `pcb_Drc.check` grouped tree, unrouted ratlines, decoupling cap distance (`<= 5mm` warn / `12mm` error), crystal proximity (`<= 12mm`), crystal load-cap proximity (`<= 6.5mm` warn / `10mm` error), mounting hole collisions (duplicate holes or hole-to-component hits), edge-mating connector placement (`USB-C/jack <= 4.5mm` from board edge), silkscreen-to-pad clearance (`>= 0.15mm`), silkscreen legibility (`>= 0.80mm / 0.15mm`), silkscreen out-of-board clipping, JLCPCB trace/power width (`0.127mm / 0.30mm`), via drill/annular ring (`0.30mm / 0.13mm`), board-edge copper clearance (`>= 0.30mm`), same-layer courtyard overlaps, and Rule 15 trace bend angles (`< 85°` acute acid-trap ERROR, `90°` right-angle WARNING, `135°` obtuse miter PASS). Fab export (`--export-fab`) is automatically blocked if unrouted ratlines or critical mechanical/hole collisions remain unless `--force-export-fab` is explicitly passed.

### Step 9: Native Zero-Dependency Stdio MCP Server (`pinsync mcp`)
Expose all 14 PinSync-EDA tools (`pinsync_doctor`, `pinsync_extract`, `pinsync_lint`, `pinsync_diff`, `pinsync_sch_diff`, `pinsync_gen_bsp`, `pinsync_agent_fix`, `pinsync_synth_sch`, `pinsync_search_part`, `pinsync_tidy`, `pinsync_audit_layout`, `pinsync_pcb_audit`, `pinsync_pcb_place`, `pinsync_pcb_finish`) directly to any MCP-compatible host (Antigravity, Claude Code, Codex, Cursor, Trae) via:
```bash
pinsync mcp
```
