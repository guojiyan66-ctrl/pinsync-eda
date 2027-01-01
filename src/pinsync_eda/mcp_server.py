"""Zero-dependency native stdio MCP (Model Context Protocol) server for PinSync-EDA.

Exposes all PinSync-EDA capabilities (`doctor`, `extract`, `lint`, `diff`,
`gen-bsp`, `agent-fix`, `synth-sch`, `tidy`) as standard MCP tools over stdio
JSON-RPC 2.0, supporting both `Content-Length` framing and newline-delimited
JSON messages so any MCP client (Antigravity, Claude Code, Codex, Cursor, Trae)
can connect with `pinsync mcp`.
"""

from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import sys
import tempfile
from typing import Any, BinaryIO

from pinsync_eda import __version__
from pinsync_eda.agent_loop import run_agent_fix
from pinsync_eda.bsp_gen import detect_arduino_cli, generate_bsp
from pinsync_eda.diff_engine import apply_firmware_pin_fixes, diff_schematic_and_firmware
from pinsync_eda.extractors import (
    extract_eprj3,
    extract_live_session,
    list_live_sessions,
    parse_protel2_netlist,
)
from pinsync_eda.extractors.lceda_cli import _run_cli, detect_eda_binary
from pinsync_eda.ir import HardwareIR
from pinsync_eda.layout_audit import audit_live_schematic
from pinsync_eda.linter import lint_hardware_ir
from pinsync_eda.pcb_audit import audit_live_pcb, audit_pcb_snapshot, load_pcb_snapshot
from pinsync_eda.pcb_finish import finish_live_pcb
from pinsync_eda.pcb_place import place_pcb_components
from pinsync_eda.rules_loader import search_lcsc_catalog
from pinsync_eda.sch_diff import diff_schematics
from pinsync_eda.synth_sch import synthesize_schematic_from_firmware
from pinsync_eda.tidy_sch import tidy_live_schematic

MCP_PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "pinsync_doctor",
        "description": "Probe local JLCEDA / EasyEDA Pro CLI status, active editor windows/sessions, and arduino-cli toolchain availability.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "pinsync_extract",
        "description": "Extract canonical Hardware IR JSON from an offline .eprj3 folder, Protel2 .net file, or a live running JLCEDA Pro window.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Path to .eprj3 folder, .net netlist, or .json IR"},
                "live": {"type": "boolean", "description": "Extract directly from a running JLCEDA Pro session"},
                "session": {"type": "string", "description": "Optional explicit JLCEDA Pro sessionId"},
                "project": {"type": "string", "description": "Optional project title filter when multiple windows are open"},
                "page": {"type": "string", "description": "Optional schematic page name filter for multi-sheet projects"},
                "out": {"type": "string", "description": "Optional file path to save the extracted IR JSON"},
            },
        },
    },
    {
        "name": "pinsync_lint",
        "description": "Run deterministic MCU pin, STM32 Alternate-Function (AF) pinmux, and semantic voltage-domain ERC checks (ESP32, ESP32-S3, ESP32-C3, STM32F103, RP2040): input-only output misuse, strapping/USB-JTAG/PSRAM traps, ADC2/Wi-Fi conflicts, STM32 AF illegal/mixed remap pins, 5V-to-3.3V overdrive & pull-up rail mismatch, and missing I2C pull-ups.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Path to Hardware IR .json, .eprj3 folder, or .net file"},
                "live": {"type": "boolean", "description": "Extract live from JLCEDA Pro before linting"},
                "session": {"type": "string"},
                "project": {"type": "string"},
                "page": {"type": "string"},
                "mcu": {"type": "string", "description": "Target MCU ruleset: esp32-wroom-32, esp32-s3, esp32-c3, stm32f103c8t6, or rp2040"},
                "wifi": {"type": "boolean", "description": "Treat Wi-Fi/BLE as active (escalates ESP32 ADC2 usage to ERROR)"},
                "strict_i2c": {"type": "boolean", "description": "Require explicit I2C pull-up resistors even for breakout modules"},
                "octal_psram": {"type": "boolean", "description": "Escalate ESP32-S3 Octal PSRAM GPIO33-37 usage to ERROR"},
                "strict_power": {"type": "boolean", "description": "Require MCU VDD decoupling capacitor to GND"},
            },
        },
    },
    {
        "name": "pinsync_diff",
        "description": "Bidirectionally diff a JLCEDA schematic against embedded firmware source (.ino/.h/.c/.cpp), pinpointing PIN_SWAP and PIN_MISMATCH lines and optionally auto-patching firmware.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "live": {"type": "boolean"},
                "session": {"type": "string"},
                "project": {"type": "string"},
                "firmware": {"type": "string", "description": "Path to firmware file or directory"},
                "defines": {
                    "description": "Optional preprocessor macro definitions (object {KEY: VAL} or list of 'KEY=VAL' strings)",
                },
                "pio_env": {"type": "string", "description": "Optional PlatformIO [env:<name>] for build_flags"},
                "fix": {"type": "boolean", "description": "Automatically patch mismatched firmware pins and re-verify"},
                "report_unmapped": {"type": "boolean"},
            },
            "required": ["firmware"],
        },
    },
    {
        "name": "pinsync_gen_bsp",
        "description": "Generate compilable board_pins.h + bring-up self-test firmware from a schematic and optionally verify compilation with arduino-cli.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "live": {"type": "boolean"},
                "session": {"type": "string"},
                "project": {"type": "string"},
                "out": {"type": "string", "description": "Output directory for generated BSP & sketch"},
                "mcu": {"type": "string"},
                "verify": {"type": "boolean", "description": "Run real arduino-cli compile check"},
                "fqbn": {"type": "string", "description": "Arduino board FQBN (default esp32:esp32:esp32)"},
            },
            "required": ["out"],
        },
    },
    {
        "name": "pinsync_agent_fix",
        "description": "Run closed-loop deterministic + AI self-healing: diagnose MCU hazards, generate verified JLCEDA Source API ECO script, patch firmware, optionally apply live ECO and compile-verify BSP.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string"},
                "live": {"type": "boolean"},
                "session": {"type": "string"},
                "project": {"type": "string"},
                "firmware": {"type": "string"},
                "out": {"type": "string"},
                "mcu": {"type": "string"},
                "wifi": {"type": "boolean"},
                "apply_live_eco": {"type": "boolean"},
                "verify_bsp": {"type": "boolean"},
            },
            "required": ["out"],
        },
    },
    {
        "name": "pinsync_synth_sch",
        "description": "Code-to-Schematic synthesizer: turn embedded firmware pin definitions (ESP32, STM32F103, RP2040) into a 0-DRC, dynamic two-row A4 grid JLCEDA Pro schematic with modular dashed frames and standard power/GND symbols.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "firmware": {"type": "string", "description": "Path to firmware file or directory"},
                "defines": {
                    "description": "Optional preprocessor macro definitions (object {KEY: VAL} or list of 'KEY=VAL' strings)",
                },
                "pio_env": {"type": "string", "description": "Optional PlatformIO [env:<name>] for build_flags"},
                "out": {"type": "string", "description": "Output directory for IR, builder JS, and report"},
                "name": {"type": "string", "description": "Optional project name"},
                "mcu": {"type": "string", "description": "Optional MCU override (esp32-wroom-32, esp32-s3, esp32-c3, stm32f103c8t6, rp2040)"},
                "wifi": {"type": "boolean"},
                "auto_fix_pins": {"type": "boolean", "description": "Auto-remap unsafe firmware GPIOs (default true)"},
                "with_power": {"type": "boolean", "description": "Include USB-C 16P + 5.1k CC + AMS1117-3.3 5V->3.3V power tree"},
                "with_clock": {"type": "boolean", "description": "Include STM32 8MHz crystal or RP2040 12MHz crystal + W25Q128 QSPI Flash"},
                "board_ready": {"type": "boolean", "description": "Enable full manufacturable minimum system (with_power + with_clock)"},
                "devkit_baseboard": {"type": "boolean", "description": "Route-A plug-in baseboard mode (ESP32-38P dual 1x19 female headers, optional Li-Ion/TP4056/5V-Boost/SS14 power chain, OLED/TF/EC11 hardware RC debounce)"},
                "apply_live": {"type": "boolean", "description": "Execute directly in running JLCEDA Pro and verify 0 DRC"},
                "session": {"type": "string"},
                "project": {"type": "string"},
                "current_project": {"type": "boolean", "description": "Draw into currently open project instead of creating a new one"},
            },
            "required": ["firmware", "out"],
        },
    },
    {
        "name": "pinsync_tidy",
        "description": "Audit and auto-optimize a live JLCEDA Pro schematic (anti-overlap outward labels, zero crossings, modular dashed framing, optional --relayout full grid reorganization) with mathematical before/after netlist equivalence proof.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "out": {"type": "string", "description": "Output directory for reports, screenshots, and IR equivalence diff"},
                "session": {"type": "string"},
                "project": {"type": "string"},
                "page": {"type": "string", "description": "Optional schematic page name (or 'all' for multi-sheet projects)"},
                "relayout": {"type": "boolean", "description": "Reorganize components onto a clean two-row A4 modular grid while preserving 100% electrical equivalence"},
            },
            "required": ["out"],
        },
    },
    {
        "name": "pinsync_audit_layout",
        "description": "Read-only 13-rule schematic geometry & visual quality gate: audits a live JLCEDA Pro schematic for inter-module frame overlap/tight gutters, A4 border/title-block breaches, NetLabel/attribute/netflag/wire-on-pin-shaft collisions, component & attribute frame escapes, and graded electrical DRC errors vs warnings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "project": {"type": "string"},
                "page": {"type": "string"},
            },
        },
    },
    {
        "name": "pinsync_sch_diff",
        "description": "Semantic schematic revision diff: compares two schematic versions (.eprj3, .net, Hardware IR .json, or live JLCEDA Pro) stripping UUID/coordinate noise to report BOM/LCSC changes, exact pin rewires, semantic ERC risk regressions, and optional firmware blast-radius impact.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "before": {"type": "string", "description": "Path to baseline .eprj3, .net, or IR .json"},
                "after": {"type": "string", "description": "Path to updated .eprj3, .net, or IR .json"},
                "after_live": {"type": "boolean", "description": "Compare against currently open live JLCEDA Pro schematic"},
                "session": {"type": "string"},
                "project": {"type": "string"},
                "page": {"type": "string"},
                "firmware": {"type": "string", "description": "Optional firmware path to pinpoint newly broken/fixed source lines"},
                "defines": {"description": "Optional preprocessor macro definitions (dict or list of KEY=VAL)"},
                "pio_env": {"type": "string"},
                "mcu": {"type": "string"},
                "wifi": {"type": "boolean"},
                "octal_psram": {"type": "boolean"},
                "strict_power": {"type": "boolean"},
            },
            "required": ["before"],
        },
    },
    {
        "name": "pinsync_search_part",
        "description": "Search PinSync-EDA declarative JLCPCB/LCSC parts catalog (`rules/lcsc_parts.yaml`) by keyword, LCSC ID, category, or JLCPCB Basic Part status.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword, value, footprint, or LCSC ID (e.g. 'AMS1117', 'crystal', 'C6186')"},
                "category": {"type": "string", "description": "Optional category filter (mcu, power, crystal, memory, capacitor, resistor, sensor, connector)"},
                "basic_only": {"type": "boolean", "description": "Return only JLCPCB Basic Parts (no SMT setup fee)"},
            },
        },
    },
    {
        "name": "pinsync_pcb_audit",
        "description": "Read-only 10-rule PCB DFM, placement, silkscreen, edge-clearance & DRC audit (supports live JLCEDA Pro PCB or offline .eprj3/.epcb2/.json, plus optional schematic BOM parity & placement room grouping).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Offline .eprj3 folder, .epcb2 file, or PCB snapshot .json"},
                "live": {"type": "boolean", "description": "Inspect live PCB open in running JLCEDA Pro"},
                "session": {"type": "string"},
                "project": {"type": "string"},
                "pcb": {"type": "string", "description": "Optional PCB name substring"},
                "schematic": {"type": "string", "description": "Optional schematic (.eprj3/.net/IR .json) for BOM parity & room suggestions"},
            },
        },
    },
    {
        "name": "pinsync_pcb_place",
        "description": "Net-aware modular PCB room pre-placement with HPWL 0/90/180/270-deg orientation optimization, optional rounded Board Outline, 4x M3 mounting holes, and JLCPCB silkscreen de-overlap; supports dry-run JS generation or live JLCEDA Pro execution with before/after pcb-audit.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Offline .eprj3 folder, .epcb2 file, or PCB snapshot .json"},
                "live": {"type": "boolean", "description": "Inspect live PCB open in running JLCEDA Pro"},
                "apply_live": {"type": "boolean", "description": "Apply placement directly to live JLCEDA Pro PCB and run before/after pcb-audit"},
                "import_changes": {"type": "boolean", "description": "Call PCB_Document.importChanges() before placing"},
                "session": {"type": "string"},
                "project": {"type": "string"},
                "pcb": {"type": "string"},
                "schematic": {"type": "string", "description": "Optional schematic (.eprj3/.net/IR .json) for room grouping"},
                "board_width_mm": {"type": "number"},
                "board_height_mm": {"type": "number"},
                "optimize_orientation": {"type": "boolean", "description": "Optimize 0/90/180/270-deg component rotation for minimum signal HPWL (default true)"},
                "board_outline": {"type": "boolean", "description": "Draw rounded rectangular BOARD_OUTLINE around placed footprints"},
                "corner_radius_mm": {"type": "number", "description": "Board outline corner radius in mm (default 2.0)"},
                "mounting_holes": {"type": "boolean", "description": "Reserve corners and place 4x M3 non-plated mounting holes"},
                "tidy_silkscreen": {"type": "boolean", "description": "Auto-deoverlap PCB silkscreen Designators off pads and enforce >=1.0mm legibility"},
                "out": {"type": "string", "description": "Optional output directory for pcb_place.js and report JSON"},
            },
        },
    },
    {
        "name": "pinsync_pcb_finish",
        "description": "Live JLCEDA Pro PCB finishing pipeline: non-blocking autorouting (startAutoRouting + getAutoJobStatus), dual-layer solid GND copper pour (inset >=0.4mm from board edge), silkscreen de-overlap, JLCPCB Gerber/BOM/PickAndPlace fab export, and final 10-rule DFM audit.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "project": {"type": "string"},
                "pcb": {"type": "string"},
                "schematic": {"type": "string", "description": "Optional schematic (.eprj3/.net/IR .json) for BOM parity audit"},
                "autoroute": {"type": "boolean", "description": "Run JLCEDA Pro async autorouting job"},
                "autoroute_mode": {"type": "string", "enum": ["completion", "faster", "ultra_fast"]},
                "clear_routing": {"type": "boolean"},
                "autoroute_timeout_s": {"type": "integer"},
                "pour_gnd": {"type": "boolean", "description": "Create dual-layer solid GND copper pours and rebuild"},
                "pour_net": {"type": "string", "description": "Copper pour net name (default GND)"},
                "pour_layers": {"type": "array", "items": {"type": "integer"}, "description": "Copper layer IDs (default [1, 2])"},
                "edge_inset_mm": {"type": "number", "description": "Board edge copper inset in mm (default 0.4)"},
                "tidy_silkscreen": {"type": "boolean", "description": "De-overlap PCB silkscreen Designators off pads"},
                "export_preview": {"type": "boolean", "description": "Export merged vector PCB preview PDF (`pcb_preview.pdf`) for visual inspection"},
                "export_fab": {"type": "boolean", "description": "Export Gerber.zip, PickAndPlace.csv, and BOM.csv to out/fab/ (blocked if unrouted ratlines or hole collisions exist)"},
                "force_export_fab": {"type": "boolean", "description": "Override fab safety gate and export fab files even if unrouted ratlines exist"},
                "out": {"type": "string", "description": "Output directory for fab files and pcb_finish_report.json"},
            },
        },
    },
]


def _load_ir(args: dict[str, Any]) -> HardwareIR:
    live = bool(args.get("live", False))
    source = args.get("source")
    session = args.get("session")
    project = args.get("project")
    page = args.get("page")
    if live:
        return extract_live_session(
            session_id=session,
            project_path=source,
            project_hint=project,
            page_name=page,
        )
    if not source:
        raise ValueError("Either 'source' or 'live=true' is required.")
    src_path = Path(str(source))
    if src_path.is_file() and src_path.suffix.lower() == ".json":
        return HardwareIR.load(src_path)
    if src_path.is_file() and src_path.suffix.lower() == ".net":
        return parse_protel2_netlist(src_path)
    return extract_eprj3(src_path)


def dispatch_tool(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute one PinSync MCP tool and return a JSON-serializable result dict."""
    args = arguments or {}

    if name == "pinsync_doctor":
        binary = detect_eda_binary()
        arduino_cli, arduino_cfg = detect_arduino_cli()
        payload: dict[str, Any] = {
            "pinsyncVersion": __version__,
            "python": sys.version.split()[0],
            "edaBinary": binary,
            "arduinoCli": arduino_cli,
            "arduinoConfig": arduino_cfg,
        }
        if binary:
            try:
                payload["edaDoctor"] = _run_cli(binary, ["doctor"], timeout=15)
                payload["edaMode"] = _run_cli(binary, ["mode", "query"], timeout=15)
                sessions = list_live_sessions(binary, alive_only=True)
                payload["edaSessions"] = [
                    {
                        "sessionId": s.get("sessionId"),
                        "renderId": s.get("renderId"),
                        "origin": s.get("origin"),
                        "title": s.get("title"),
                        "mode": s.get("mode"),
                    }
                    for s in sessions
                ]
            except Exception as exc:  # pragma: no cover - defensive runtime guard
                payload["edaDoctorError"] = str(exc)
        return payload

    if name == "pinsync_extract":
        ir = _load_ir(args)
        saved = ""
        if args.get("out"):
            saved = str(ir.save(args["out"])).replace("\\", "/")
        return {
            "ok": True,
            "output": saved,
            "projectName": ir.project_name,
            "sourceKind": ir.source_kind,
            "components": len(ir.components),
            "nets": len(ir.nets),
            "diagnostics": [asdict(d) for d in ir.diagnostics],
            "metadata": ir.metadata,
            "ir": ir.to_dict() if not saved else None,
        }

    if name == "pinsync_lint":
        ir = _load_ir(args)
        result = lint_hardware_ir(
            ir,
            mcu=args.get("mcu"),
            wifi_enabled=bool(args.get("wifi", False)),
            strict_i2c_pullup=bool(args.get("strict_i2c", False)),
            octal_psram=bool(args.get("octal_psram", False)),
            strict_power=bool(args.get("strict_power", False)),
        )
        return result.to_dict()

    if name == "pinsync_diff":
        fw = args.get("firmware")
        if not fw:
            raise ValueError("'firmware' is required.")
        ir = _load_ir(args)
        defines = args.get("defines")
        pio_env = args.get("pio_env")
        result = diff_schematic_and_firmware(
            ir,
            fw,
            report_unmapped_schematic=bool(args.get("report_unmapped", False)),
            defines=defines,
            pio_env=pio_env,
        )
        applied_fixes: list[dict[str, str]] = []
        if args.get("fix") and not result.passed:
            applied_fixes = apply_firmware_pin_fixes(result, fw)
            result = diff_schematic_and_firmware(
                ir,
                fw,
                report_unmapped_schematic=bool(args.get("report_unmapped", False)),
                defines=defines,
                pio_env=pio_env,
            )
        payload = result.to_dict()
        if applied_fixes:
            payload["applied_fixes"] = applied_fixes
        return payload

    if name == "pinsync_gen_bsp":
        out = args.get("out")
        if not out:
            raise ValueError("'out' is required.")
        ir = _load_ir(args)
        result = generate_bsp(
            ir,
            out,
            mcu=args.get("mcu"),
            verify=bool(args.get("verify", False)),
            fqbn=str(args.get("fqbn") or "esp32:esp32:esp32"),
        )
        return result.to_dict()

    if name == "pinsync_agent_fix":
        out = args.get("out")
        if not out:
            raise ValueError("'out' is required.")
        ir = _load_ir(args)
        report = run_agent_fix(
            ir,
            out_dir=out,
            mcu=args.get("mcu"),
            firmware_path=args.get("firmware"),
            wifi_enabled=bool(args.get("wifi", False)),
            provider=None,
            apply_live_eco=bool(args.get("apply_live_eco", False)),
            live_session_id=args.get("session"),
            project_hint=args.get("project"),
            verify_bsp=bool(args.get("verify_bsp", False)),
        )
        return report.to_dict()

    if name == "pinsync_synth_sch":
        fw = args.get("firmware")
        out = args.get("out")
        if not fw or not out:
            raise ValueError("'firmware' and 'out' are required.")
        report = synthesize_schematic_from_firmware(
            fw,
            out_dir=out,
            project_name=args.get("name"),
            mcu=args.get("mcu"),
            wifi_enabled=bool(args.get("wifi", False)),
            auto_fix_pins=bool(args.get("auto_fix_pins", True)),
            with_power=bool(args.get("with_power", False)),
            with_clock=bool(args.get("with_clock", False)),
            board_ready=bool(args.get("board_ready", False)),
            devkit_baseboard=bool(args.get("devkit_baseboard", False)),
            defines=args.get("defines"),
            pio_env=args.get("pio_env"),
            apply_live=bool(args.get("apply_live", False)),
            session_id=args.get("session"),
            project_hint=args.get("project"),
            create_new_project=not bool(args.get("current_project", False)),
        )
        return report.to_dict()

    if name == "pinsync_tidy":
        out = args.get("out") or str(Path(tempfile.mkdtemp(prefix="pinsync_tidy_")))
        report = tidy_live_schematic(
            out_dir=out,
            session_id=args.get("session"),
            project_hint=args.get("project"),
            page_name=args.get("page"),
            relayout=bool(args.get("relayout", False)),
        )
        return report.to_dict()

    if name == "pinsync_audit_layout":
        report = audit_live_schematic(
            session_id=args.get("session"),
            project_hint=args.get("project"),
            page_name=args.get("page"),
        )
        return report.to_dict()

    if name == "pinsync_sch_diff":
        before_src = args.get("before")
        if not before_src:
            raise ValueError("'before' is required.")
        before_ir = _load_ir({"source": before_src, "live": False})
        after_ir = _load_ir(
            {
                "source": args.get("after"),
                "live": bool(args.get("after_live", False)),
                "session": args.get("session"),
                "project": args.get("project"),
                "page": args.get("page"),
            }
        )
        report = diff_schematics(
            before_ir,
            after_ir,
            mcu=args.get("mcu"),
            wifi_enabled=bool(args.get("wifi", False)),
            octal_psram=bool(args.get("octal_psram", False)),
            strict_power=bool(args.get("strict_power", False)),
            firmware_path=args.get("firmware"),
            defines=args.get("defines"),
            pio_env=args.get("pio_env"),
        )
        return report.to_dict()

    if name == "pinsync_search_part":
        matches = search_lcsc_catalog(
            str(args.get("query", "")),
            category=args.get("category"),
            basic_only=bool(args.get("basic_only", False)),
        )
        return {"query": str(args.get("query", "")), "count": len(matches), "parts": matches}

    if name == "pinsync_pcb_audit":
        sch_ir = _load_ir({"source": args["schematic"]}) if args.get("schematic") else None
        if bool(args.get("live", False)):
            rep = audit_live_pcb(
                session_id=args.get("session"),
                project_hint=args.get("project"),
                pcb_name=args.get("pcb"),
                schematic_ir=sch_ir,
            )
        else:
            if not args.get("source"):
                raise ValueError("Either 'source' or 'live=true' is required for pinsync_pcb_audit.")
            snap = load_pcb_snapshot(str(args["source"]), pcb_name=args.get("pcb"))
            rep = audit_pcb_snapshot(snap, schematic_ir=sch_ir)
        data = rep.to_dict()
        data["markdown"] = rep.to_markdown()
        return data

    if name == "pinsync_pcb_place":
        sch_ir = _load_ir({"source": args["schematic"]}) if args.get("schematic") else None
        rep = place_pcb_components(
            source=args.get("source"),
            live=bool(args.get("live", False)),
            apply_live=bool(args.get("apply_live", False)),
            import_changes=bool(args.get("import_changes", False)),
            session_id=args.get("session"),
            project_hint=args.get("project"),
            pcb_name=args.get("pcb"),
            schematic_ir=sch_ir,
            board_width_mm=args.get("board_width_mm"),
            board_height_mm=args.get("board_height_mm"),
            optimize_orientation=bool(args.get("optimize_orientation", True)),
            draw_board_outline=bool(args.get("board_outline", False)),
            corner_radius_mm=float(args.get("corner_radius_mm", 2.0)),
            mounting_holes=bool(args.get("mounting_holes", False)),
            tidy_silkscreen=bool(args.get("tidy_silkscreen", False)),
            out_dir=args.get("out"),
        )
        data = rep.to_dict()
        data["markdown"] = rep.to_markdown()
        return data

    if name == "pinsync_pcb_finish":
        sch_ir = _load_ir({"source": args["schematic"]}) if args.get("schematic") else None
        rep = finish_live_pcb(
            session_id=args.get("session"),
            project_hint=args.get("project"),
            pcb_name=args.get("pcb"),
            schematic_ir=sch_ir,
            autoroute=bool(args.get("autoroute", False)),
            autoroute_mode=str(args.get("autoroute_mode") or "ultra_fast"),
            clear_routing=bool(args.get("clear_routing", False)),
            autoroute_timeout_s=int(args.get("autoroute_timeout_s", 120)),
            pour_gnd=bool(args.get("pour_gnd", False)),
            pour_net=str(args.get("pour_net") or "GND"),
            pour_layers=args.get("pour_layers"),
            edge_inset_mm=float(args.get("edge_inset_mm", 0.4)),
            tidy_silkscreen=bool(args.get("tidy_silkscreen", False)),
            export_preview=bool(args.get("export_preview", False)),
            export_fab=bool(args.get("export_fab", False)),
            force_export_fab=bool(args.get("force_export_fab", False)),
            out_dir=args.get("out"),
        )
        data = rep.to_dict()
        data["markdown"] = rep.to_markdown()
        return data

    raise ValueError(f"Unknown PinSync MCP tool: {name}")


def handle_jsonrpc_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Handle one decoded JSON-RPC 2.0 request/notification and return response dict (or None for notifications)."""
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    # Notifications have no `id` and must not produce a response
    if req_id is None and method in ("notifications/initialized", "notifications/cancelled"):
        return None

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or MCP_PROTOCOL_VERSION)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": "pinsync-eda",
                    "version": __version__,
                },
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": TOOL_DEFINITIONS},
        }

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        try:
            data = dispatch_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(data, ensure_ascii=False, indent=2),
                        }
                    ],
                    "structuredContent": data,
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    if req_id is None:
        return None

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read one JSON-RPC message supporting both Content-Length framing and NDJSON."""
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), "ndjson"
        # Header-framed Content-Length message (LSP / MCP stdio)
        headers: dict[str, str] = {}
        cur = line
        while cur and cur.strip():
            decoded = cur.decode("ascii", errors="ignore")
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            cur = stream.readline()
        length = int(headers.get("content-length", "0"))
        if length <= 0:
            continue
        body = stream.read(length)
        if not body:
            return None, "framed"
        return json.loads(body.decode("utf-8")), "framed"


def _write_message(stream: BinaryIO, payload: dict[str, Any], mode: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if mode == "framed":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio(
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> int:
    """Run the PinSync-EDA MCP server loop over stdio until EOF."""
    stdin_bin = in_stream or sys.stdin.buffer
    stdout_bin = out_stream or sys.stdout.buffer
    while True:
        try:
            msg, mode = _read_message(stdin_bin)
        except json.JSONDecodeError as exc:
            _write_message(
                stdout_bin,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                },
                "ndjson",
            )
            continue
        if msg is None:
            return 0
        resp = handle_jsonrpc_message(msg)
        if resp is not None:
            _write_message(stdout_bin, resp, mode)
