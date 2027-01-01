"""Command-line interface for PinSync-EDA."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Sequence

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
from pinsync_eda.ir import HardwareIR
from pinsync_eda.layout_audit import audit_live_schematic
from pinsync_eda.linter import lint_hardware_ir
from pinsync_eda.llm_client import ProviderConfig
from pinsync_eda.mcp_server import serve_stdio
from pinsync_eda.pcb_audit import audit_live_pcb, audit_pcb_snapshot, load_pcb_snapshot
from pinsync_eda.pcb_finish import finish_live_pcb
from pinsync_eda.pcb_place import place_pcb_components
from pinsync_eda.rules_loader import search_lcsc_catalog
from pinsync_eda.sch_diff import diff_schematics
from pinsync_eda.synth_sch import synthesize_schematic_from_firmware
from pinsync_eda.tidy_sch import tidy_live_schematic


def _detect_eda_binary() -> str | None:
    for candidate in ("lceda-pro", "easyeda-pro"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _parse_last_json_line(output: str) -> Any:
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            return json.loads(stripped)
    return output.strip()


def _run_eda_json(binary: str, args: list[str], timeout: int = 15) -> Any:
    proc = subprocess.run(
        [binary, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return _parse_last_json_line(proc.stdout)


def cmd_doctor(_args: argparse.Namespace) -> int:
    binary = _detect_eda_binary()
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
            payload["edaDoctor"] = _run_eda_json(binary, ["doctor"])
            payload["edaMode"] = _run_eda_json(binary, ["mode", "query"])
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
        except (OSError, RuntimeError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            payload["edaDoctorError"] = str(exc)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    doctor_ok = isinstance(payload.get("edaDoctor"), dict) and payload["edaDoctor"].get("ok")
    return 0 if (binary and doctor_ok) else 1


def _load_or_extract_ir(
    source: str | None,
    live: bool,
    session: str | None,
    project: str | None = None,
    page: str | None = None,
) -> HardwareIR:
    if live:
        return extract_live_session(
            session_id=session,
            project_path=source,
            project_hint=project,
            page_name=page,
        )
    if not source:
        raise SystemExit("Either --source <path> or --live is required.")
    src_path = Path(source)
    if src_path.is_file() and src_path.suffix.lower() == ".json":
        return HardwareIR.load(src_path)
    if src_path.is_file() and src_path.suffix.lower() == ".net":
        return parse_protel2_netlist(src_path)
    return extract_eprj3(src_path)


def _load_provider(config_path: str | None, vendor_name: str | None) -> ProviderConfig | None:
    if not config_path:
        return None
    raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    providers = raw.get("providers", raw) if isinstance(raw, dict) else raw
    if not isinstance(providers, list) or not providers:
        raise SystemExit(f"No providers found in {config_path}")
    chosen = None
    if vendor_name:
        for item in providers:
            if str(item.get("vendor", "")).lower() == vendor_name.strip().lower():
                chosen = item
                break
        if chosen is None:
            raise SystemExit(f"Vendor '{vendor_name}' not found in {config_path}")
    else:
        chosen = providers[0]
    return ProviderConfig(
        vendor=chosen["vendor"],
        protocol=chosen["protocol"],
        model=chosen["model"],
        base_url=chosen["base_url"],
        api_key_env=chosen["api_key_env"],
        base_url_env=str(chosen.get("base_url_env", "")),
        model_env=str(chosen.get("model_env", "")),
        temperature=float(chosen.get("temperature", 0.1)),
        max_tokens=int(chosen.get("max_tokens", 2048)),
        timeout_s=int(chosen.get("timeout_s", 90)),
    )


def cmd_extract(args: argparse.Namespace) -> int:
    ir = _load_or_extract_ir(args.source, args.live, args.session, args.project, getattr(args, "page", None))
    if args.out:
        out_path = ir.save(args.out)
        print(
            json.dumps(
                {
                    "ok": True,
                    "output": str(out_path).replace("\\", "/"),
                    "projectName": ir.project_name,
                    "components": len(ir.components),
                    "nets": len(ir.nets),
                    "diagnostics": len(ir.diagnostics),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(ir.to_json())
    has_errors = any(d.severity == "ERROR" for d in ir.diagnostics)
    return 1 if (has_errors and not args.allow_errors) else 0


def cmd_lint(args: argparse.Namespace) -> int:
    ir = _load_or_extract_ir(args.source, args.live, args.session, args.project, getattr(args, "page", None))
    result = lint_hardware_ir(
        ir,
        mcu=args.mcu,
        wifi_enabled=args.wifi,
        strict_i2c_pullup=args.strict_i2c,
        octal_psram=getattr(args, "octal_psram", False),
        strict_power=getattr(args, "strict_power", False),
    )
    text = (
        result.to_markdown()
        if args.format == "markdown"
        else json.dumps(result.to_dict(), ensure_ascii=False, indent=2) + "\n"
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if result.passed else 2


def cmd_diff(args: argparse.Namespace) -> int:
    ir = _load_or_extract_ir(args.source, args.live, args.session, args.project)
    defines = getattr(args, "define", None)
    pio_env = getattr(args, "pio_env", None)
    result = diff_schematic_and_firmware(
        ir,
        args.firmware,
        report_unmapped_schematic=args.report_unmapped,
        defines=defines,
        pio_env=pio_env,
    )
    applied_fixes: list[dict[str, str]] = []
    if args.fix and not result.passed:
        applied_fixes = apply_firmware_pin_fixes(result, args.firmware)
        result = diff_schematic_and_firmware(
            ir,
            args.firmware,
            report_unmapped_schematic=args.report_unmapped,
            defines=defines,
            pio_env=pio_env,
        )

    if args.format == "markdown":
        text = result.to_markdown()
        if applied_fixes:
            text += f"\n> Applied {len(applied_fixes)} firmware pin fix(es) and re-verified.\n"
    else:
        payload = result.to_dict()
        if applied_fixes:
            payload["applied_fixes"] = applied_fixes
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if result.passed else 2


def cmd_gen_bsp(args: argparse.Namespace) -> int:
    ir = _load_or_extract_ir(args.source, args.live, args.session, args.project)
    result = generate_bsp(
        ir,
        args.out,
        mcu=args.mcu,
        verify=args.verify,
        fqbn=args.fqbn,
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    if args.verify and result.compile_passed is False:
        return 2
    return 0


def cmd_agent_fix(args: argparse.Namespace) -> int:
    ir = _load_or_extract_ir(args.source, args.live, args.session, args.project)
    provider = _load_provider(args.provider_config, args.vendor)
    report = run_agent_fix(
        ir,
        out_dir=args.out,
        mcu=args.mcu,
        firmware_path=args.firmware,
        wifi_enabled=args.wifi,
        provider=provider,
        max_rounds=args.max_rounds,
        apply_live_eco=args.apply_live_eco,
        live_session_id=args.session,
        project_hint=args.project,
        verify_bsp=args.verify_bsp,
    )
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0 if report.converged else 2


def cmd_synth_sch(args: argparse.Namespace) -> int:
    report = synthesize_schematic_from_firmware(
        args.firmware,
        out_dir=args.out,
        project_name=args.name,
        mcu=args.mcu,
        wifi_enabled=args.wifi,
        auto_fix_pins=not args.no_auto_fix,
        with_power=args.with_power,
        with_clock=args.with_clock,
        board_ready=args.board_ready,
        devkit_baseboard=args.devkit_baseboard,
        defines=args.define,
        pio_env=args.pio_env,
        apply_live=args.apply_live,
        session_id=args.session,
        project_hint=args.project,
        create_new_project=not args.current_project,
    )
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0 if report.converged else 2


def cmd_search_part(args: argparse.Namespace) -> int:
    matches = search_lcsc_catalog(
        args.query,
        category=args.category,
        basic_only=args.basic_only,
    )
    if args.format == "json":
        print(json.dumps({"query": args.query, "count": len(matches), "parts": matches}, ensure_ascii=False, indent=2))
    else:
        lines = [
            f"## PinSync-EDA LCSC Catalog Search: `{args.query or '*'}` ({len(matches)} match(es))",
            "",
            "| Key | LCSC | Value | Footprint | Category | JLCPCB Basic | Description |",
            "|---|---|---|---|---|---|---|",
        ]
        for p in matches:
            basic = "✅ Basic" if p.get("jlcpcb_basic") else "Extended"
            lines.append(
                f"| `{p['key']}` | `{p.get('lcsc', '')}` | `{p.get('value', '')}` | `{p.get('footprint', '')}` | "
                f"`{p.get('category', '')}` | {basic} | {p.get('description', '')} |"
            )
        print("\n".join(lines))
    return 0 if matches else 1


def cmd_tidy(args: argparse.Namespace) -> int:
    report = tidy_live_schematic(
        out_dir=args.out,
        session_id=args.session,
        project_hint=args.project,
        page_name=args.page,
        relayout=args.relayout,
    )
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0 if report.converged else 2


def cmd_audit_layout(args: argparse.Namespace) -> int:
    report = audit_live_schematic(
        session_id=args.session,
        project_hint=args.project,
        page_name=args.page,
    )
    rendered = report.to_markdown() if args.format == "markdown" else json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report.passed else 2


def cmd_sch_diff(args: argparse.Namespace) -> int:
    before_ir = _load_or_extract_ir(args.before, False, None, None, None)
    after_ir = _load_or_extract_ir(
        args.after,
        args.after_live,
        args.session,
        args.project,
        args.page,
    )
    report = diff_schematics(
        before_ir,
        after_ir,
        mcu=args.mcu,
        wifi_enabled=args.wifi,
        octal_psram=args.octal_psram,
        strict_power=args.strict_power,
        firmware_path=args.firmware,
        defines=args.define,
        pio_env=args.pio_env,
    )
    rendered = (
        report.to_markdown()
        if args.format == "markdown"
        else json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    if args.fail_on_regression and report.has_regressions:
        return 2
    return 0


def cmd_pcb_audit(args: argparse.Namespace) -> int:
    sch_ir: HardwareIR | None = None
    if args.schematic:
        sch_ir = _load_or_extract_ir(args.schematic, False, None, None, None)

    if args.live:
        report = audit_live_pcb(
            session_id=args.session,
            project_hint=args.project,
            pcb_name=args.pcb,
            schematic_ir=sch_ir,
        )
    else:
        if not args.source:
            raise SystemExit("Either --source <eprj3|epcb2|json> or --live is required.")
        snap = load_pcb_snapshot(args.source, pcb_name=args.pcb)
        report = audit_pcb_snapshot(snap, schematic_ir=sch_ir)

    rendered = (
        report.to_markdown()
        if args.format == "markdown"
        else json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"
    )
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if report.passed else 2


def cmd_pcb_place(args: argparse.Namespace) -> int:
    sch_ir: HardwareIR | None = None
    if args.schematic:
        sch_ir = _load_or_extract_ir(args.schematic, False, None, None, None)

    report = place_pcb_components(
        source=args.source,
        live=args.live,
        apply_live=args.apply_live,
        import_changes=args.import_changes,
        session_id=args.session,
        project_hint=args.project,
        pcb_name=args.pcb,
        schematic_ir=sch_ir,
        board_width_mm=args.board_width,
        board_height_mm=args.board_height,
        optimize_orientation=not args.no_optimize_orientation,
        draw_board_outline=args.board_outline,
        corner_radius_mm=args.corner_radius,
        mounting_holes=args.mounting_holes,
        tidy_silkscreen=args.tidy_silkscreen,
        out_dir=args.out,
    )
    rendered = (
        report.to_markdown()
        if args.format == "markdown"
        else json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"
    )
    print(rendered, end="")
    return 0


def cmd_pcb_finish(args: argparse.Namespace) -> int:
    sch_ir = _load_ir_from_args(args.schematic, False, None, None) if args.schematic else None
    pour_layers = [int(x.strip()) for x in args.pour_layers.split(",") if x.strip()] if args.pour_layers else None
    report = finish_live_pcb(
        session_id=args.session,
        project_hint=args.project,
        pcb_name=args.pcb,
        schematic_ir=sch_ir,
        autoroute=args.autoroute,
        autoroute_mode=args.autoroute_mode,
        clear_routing=args.clear_routing,
        autoroute_timeout_s=args.autoroute_timeout,
        pour_gnd=args.pour_gnd,
        pour_net=args.pour_net,
        pour_layers=pour_layers,
        edge_inset_mm=args.edge_inset,
        tidy_silkscreen=args.tidy_silkscreen,
        export_preview=args.export_preview,
        export_fab=args.export_fab,
        force_export_fab=args.force_export_fab,
        out_dir=args.out,
    )
    rendered = (
        report.to_markdown()
        if args.format == "markdown"
        else json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"
    )
    print(rendered, end="")
    return 0


def cmd_mcp(_args: argparse.Namespace) -> int:
    return serve_stdio()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pinsync",
        description="PinSync-EDA: JLCEDA schematic <-> embedded firmware sync & BSP agent",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    doctor = sub.add_parser("doctor", help="Check JLCEDA/EasyEDA CLI and toolchain status")
    doctor.set_defaults(func=cmd_doctor)

    extract = sub.add_parser("extract", help="Extract canonical Hardware IR from .eprj3, .net, or live JLCEDA Pro")
    extract.add_argument("--source", "-s", help="Path to .eprj3 directory, Protel2 .net file, or project file")
    extract.add_argument("--live", action="store_true", help="Extract directly from a running JLCEDA Pro session")
    extract.add_argument("--session", help="Optional explicit JLCEDA Pro sessionId for --live")
    extract.add_argument("--project", help="Optional project name/title filter when multiple JLCEDA windows are open")
    extract.add_argument("--page", help="Optional schematic sheet/page name for multi-sheet projects")
    extract.add_argument("--out", "-o", help="Write Hardware IR JSON to this file")
    extract.add_argument("--allow-errors", action="store_true", help="Return exit code 0 even if diagnostics contain ERRORs")
    extract.set_defaults(func=cmd_extract)

    lint = sub.add_parser("lint", help="Run deterministic MCU pin & electrical constraint checks")
    lint.add_argument("--source", "-s", help="Path to Hardware IR .json, .eprj3 directory, or Protel2 .net file")
    lint.add_argument("--live", action="store_true", help="Extract live from JLCEDA Pro then lint")
    lint.add_argument("--session", help="Optional explicit JLCEDA Pro sessionId for --live")
    lint.add_argument("--project", help="Optional project name/title filter when multiple JLCEDA windows are open")
    lint.add_argument("--page", help="Optional schematic sheet/page name for multi-sheet projects")
    lint.add_argument("--mcu", help="Target MCU ruleset (esp32-wroom-32, esp32-s3, esp32-c3, stm32f103c8t6, rp2040)")
    lint.add_argument("--wifi", action="store_true", help="Treat Wi-Fi/BLE as active (escalates ESP32 ADC2 usage to ERROR)")
    lint.add_argument("--strict-i2c", action="store_true", help="Require explicit pull-up resistors even for breakout modules")
    lint.add_argument("--octal-psram", action="store_true", help="Escalate ESP32-S3 Octal PSRAM GPIO33-37 usage to ERROR")
    lint.add_argument("--strict-power", action="store_true", help="Require MCU VDD decoupling capacitor to GND")
    lint.add_argument("--format", choices=("json", "markdown"), default="markdown")
    lint.add_argument("--out", "-o", help="Optional report file path")
    lint.set_defaults(func=cmd_lint)

    diff = sub.add_parser("diff", help="Diff JLCEDA schematic pinout against embedded firmware source")
    diff.add_argument("--source", "-s", help="Path to Hardware IR .json, .eprj3 directory, or Protel2 .net file")
    diff.add_argument("--live", action="store_true", help="Extract live from JLCEDA Pro then diff")
    diff.add_argument("--session", help="Optional explicit JLCEDA Pro sessionId for --live")
    diff.add_argument("--project", help="Optional project name/title filter when multiple JLCEDA windows are open")
    diff.add_argument("--firmware", "-f", required=True, help="Path to firmware file or directory (.ino/.h/.c/.cpp)")
    diff.add_argument("--define", "-D", action="append", default=[], help="Preprocessor macro definition KEY or KEY=VAL (repeatable)")
    diff.add_argument("--pio-env", help="Optional PlatformIO [env:<name>] for auto-reading platformio.ini build_flags")
    diff.add_argument("--fix", action="store_true", help="Automatically patch mismatched firmware pins and re-verify")
    diff.add_argument("--report-unmapped", action="store_true", help="Also list schematic pins not referenced in firmware")
    diff.add_argument("--format", choices=("json", "markdown"), default="markdown")
    diff.add_argument("--out", "-o", help="Optional report file path")
    diff.set_defaults(func=cmd_diff)

    gen = sub.add_parser("gen-bsp", help="Generate board_pins.h + bring-up self-test firmware and optionally compile")
    gen.add_argument("--source", "-s", help="Path to Hardware IR .json, .eprj3 directory, or Protel2 .net file")
    gen.add_argument("--live", action="store_true", help="Extract live from JLCEDA Pro then generate BSP")
    gen.add_argument("--session", help="Optional explicit JLCEDA Pro sessionId for --live")
    gen.add_argument("--project", help="Optional project name/title filter when multiple JLCEDA windows are open")
    gen.add_argument("--out", "-o", required=True, help="Output directory for generated BSP / sketch")
    gen.add_argument("--mcu", help="Target MCU (auto-inferred if omitted)")
    gen.add_argument("--verify", action="store_true", help="Compile generated firmware with real toolchain (arduino-cli)")
    gen.add_argument("--fqbn", default="esp32:esp32:esp32", help="Arduino FQBN for --verify")
    gen.set_defaults(func=cmd_gen_bsp)

    afix = sub.add_parser("agent-fix", help="Run closed-loop AI + deterministic self-healing and ECO script generation")
    afix.add_argument("--source", "-s", help="Path to Hardware IR .json, .eprj3 directory, or Protel2 .net file")
    afix.add_argument("--live", action="store_true", help="Extract live from JLCEDA Pro before healing")
    afix.add_argument("--session", help="Optional explicit JLCEDA Pro sessionId")
    afix.add_argument("--project", help="Optional project name/title filter when multiple JLCEDA windows are open")
    afix.add_argument("--firmware", "-f", help="Optional firmware file/directory for bidirectional diff & patching")
    afix.add_argument("--mcu", help="Target MCU ruleset override")
    afix.add_argument("--wifi", action="store_true", help="Treat Wi-Fi/BLE as active")
    afix.add_argument("--provider-config", help="Path to providers JSON (e.g. benchmarks/providers.example.json)")
    afix.add_argument("--vendor", help="Vendor name inside --provider-config")
    afix.add_argument("--max-rounds", type=int, default=3, help="Max LLM self-correction rounds")
    afix.add_argument("--apply-live-eco", action="store_true", help="Execute generated ECO JS directly on running JLCEDA Pro")
    afix.add_argument("--verify-bsp", action="store_true", help="Generate and compile-verify BSP after patching")
    afix.add_argument("--out", "-o", required=True, help="Directory for patched IR, ECO script, and audit report")
    afix.set_defaults(func=cmd_agent_fix)

    synth = sub.add_parser("synth-sch", help="Synthesize a 0-DRC JLCEDA Pro schematic directly from firmware pin definitions")
    synth.add_argument("--firmware", "-f", required=True, help="Path to firmware file or directory (.ino/.h/.c/.cpp)")
    synth.add_argument("--out", "-o", required=True, help="Output directory for synth IR, JLCEDA JS builder, and report")
    synth.add_argument("--name", help="Optional schematic project name")
    synth.add_argument("--mcu", help="Target MCU ruleset (esp32-wroom-32, esp32-s3, esp32-c3, stm32f103c8t6, rp2040)")
    synth.add_argument("--wifi", action="store_true", help="Treat Wi-Fi/BLE as active when validating ADC pins")
    synth.add_argument("--no-auto-fix", action="store_true", help="Do not auto-remap unsafe firmware GPIOs during synthesis")
    synth.add_argument("--with-power", action="store_true", help="Include USB-C 16P + 5.1k CC + AMS1117-3.3 5V->3.3V power tree")
    synth.add_argument("--with-clock", action="store_true", help="Include STM32 8MHz crystal or RP2040 12MHz crystal + W25Q128 QSPI Flash")
    synth.add_argument("--board-ready", action="store_true", help="Enable full manufacturable minimum system (--with-power + --with-clock)")
    synth.add_argument("--devkit-baseboard", action="store_true", help="Route-A plug-in baseboard mode (38P ESP32 dual 1x19 female headers, optional Li-Ion/TP4056/5V-Boost/SS14 power chain, OLED/TF/EC11 RC debounce)")
    synth.add_argument("--define", "-D", action="append", default=[], help="Preprocessor macro definition KEY or KEY=VAL (repeatable)")
    synth.add_argument("--pio-env", help="Optional PlatformIO [env:<name>] for build_flags")
    synth.add_argument("--apply-live", action="store_true", help="Execute builder script directly inside running JLCEDA Pro and verify 0-DRC")
    synth.add_argument("--session", help="Optional explicit JLCEDA Pro sessionId for --apply-live")
    synth.add_argument("--project", help="Optional project name/title filter when multiple JLCEDA windows are open")
    synth.add_argument("--current-project", action="store_true", help="Draw into the currently open project instead of creating a new one")
    synth.set_defaults(func=cmd_synth_sch)

    spart = sub.add_parser("search-part", help="Search PinSync-EDA declarative JLCPCB/LCSC parts catalog (`rules/lcsc_parts.yaml`)")
    spart.add_argument("query", nargs="?", default="", help="Keyword, value, footprint, or LCSC ID (e.g. 'AMS1117', 'C6186', 'crystal')")
    spart.add_argument("--category", help="Filter by category (mcu, power, crystal, memory, capacitor, resistor, sensor, connector)")
    spart.add_argument("--basic-only", action="store_true", help="Show only JLCPCB Basic Parts (no SMT setup fee)")
    spart.add_argument("--format", choices=("json", "markdown"), default="markdown")
    spart.set_defaults(func=cmd_search_part)

    tidy = sub.add_parser("tidy", help="Audit and auto-optimize an existing live JLCEDA Pro schematic to eliminate label overlaps & grid warnings")
    tidy.add_argument("--session", help="Optional explicit JLCEDA Pro sessionId")
    tidy.add_argument("--project", help="Optional project name/title filter when multiple JLCEDA windows are open")
    tidy.add_argument("--page", help="Optional schematic page name (or 'all' to tidy every sheet in a multi-sheet project)")
    tidy.add_argument("--relayout", action="store_true", help="Re-pack existing schematic modules onto a clean two-row A4 grid with 0-diff electrical equivalence proof")
    tidy.add_argument("--out", "-o", required=True, help="Output directory for before/after screenshots, IR equivalence diff, and report")
    tidy.set_defaults(func=cmd_tidy)

    audit = sub.add_parser("audit-layout", help="Run read-only geometry & visual quality gate on a live JLCEDA Pro schematic")
    audit.add_argument("--session", help="Optional explicit JLCEDA Pro sessionId")
    audit.add_argument("--project", help="Optional project name/title filter when multiple JLCEDA windows are open")
    audit.add_argument("--page", help="Optional schematic page name")
    audit.add_argument("--format", choices=("json", "markdown"), default="markdown")
    audit.add_argument("--out", "-o", help="Optional report output path")
    audit.set_defaults(func=cmd_audit_layout)

    sdiff = sub.add_parser("sch-diff", help="Semantic schematic revision diff (BOM, pin rewires, ERC delta, firmware blast-radius)")
    sdiff.add_argument("--before", required=True, help="Baseline schematic (.eprj3, .net, or Hardware IR .json)")
    sdiff.add_argument("--after", help="Updated schematic (.eprj3, .net, or Hardware IR .json)")
    sdiff.add_argument("--after-live", action="store_true", help="Use currently open live JLCEDA Pro schematic as --after")
    sdiff.add_argument("--session", help="Optional explicit JLCEDA Pro sessionId for --after-live")
    sdiff.add_argument("--project", help="Optional project name/title filter for --after-live")
    sdiff.add_argument("--page", help="Optional schematic page name for --after-live")
    sdiff.add_argument("--firmware", "-f", help="Optional firmware path to calculate newly broken/fixed source lines")
    sdiff.add_argument("--define", "-D", action="append", default=[], help="Preprocessor macro definition KEY or KEY=VAL (repeatable)")
    sdiff.add_argument("--pio-env", help="Optional PlatformIO [env:<name>] for build_flags")
    sdiff.add_argument("--mcu", help="Optional MCU ruleset override")
    sdiff.add_argument("--wifi", action="store_true", help="Treat Wi-Fi/BLE as active during ERC risk delta")
    sdiff.add_argument("--octal-psram", action="store_true", help="Treat ESP32-S3 Octal PSRAM pins as reserved")
    sdiff.add_argument("--strict-power", action="store_true", help="Include MCU decoupling check in ERC risk delta")
    sdiff.add_argument("--fail-on-regression", action="store_true", help="Exit with code 2 if new ERC errors or broken firmware pins are introduced")
    sdiff.add_argument("--format", choices=("json", "markdown"), default="markdown")
    sdiff.add_argument("--out", "-o", help="Optional report output path")
    sdiff.set_defaults(func=cmd_sch_diff)

    pa = sub.add_parser(
        "pcb-audit",
        help="Read-only 10-rule PCB DFM, placement, silkscreen, edge-clearance & DRC audit (live JLCEDA Pro or offline .eprj3/.epcb2/.json)",
    )
    pa.add_argument("--source", "-s", help="Offline .eprj3 folder, .epcb2 file, or PCB snapshot .json")
    pa.add_argument("--live", action="store_true", help="Inspect live PCB open in running JLCEDA Pro window")
    pa.add_argument("--session", help="Explicit live JLCEDA Pro sessionId")
    pa.add_argument("--project", help="Target JLCEDA Pro window title/path substring")
    pa.add_argument("--pcb", help="Optional PCB document name substring")
    pa.add_argument("--schematic", help="Optional schematic (.eprj3/.net/IR .json) for BOM parity & placement room grouping")
    pa.add_argument("--format", choices=("json", "markdown"), default="markdown")
    pa.add_argument("--out", "-o", help="Optional report output path")
    pa.set_defaults(func=cmd_pcb_audit)

    pp = sub.add_parser(
        "pcb-place",
        help="Net-aware modular PCB room pre-placement (zero courtyard overlap, tight decoupling/crystal placement; dry-run or --apply-live)",
    )
    pp.add_argument("--source", "-s", help="Offline .eprj3 folder, .epcb2 file, or PCB snapshot .json")
    pp.add_argument("--live", action="store_true", help="Inspect live PCB open in running JLCEDA Pro window")
    pp.add_argument("--apply-live", action="store_true", help="Apply computed placement directly to live JLCEDA Pro PCB and run before/after pcb-audit")
    pp.add_argument("--import-changes", action="store_true", help="Call PCB_Document.importChanges() before placing footprints")
    pp.add_argument("--session", help="Explicit live JLCEDA Pro sessionId")
    pp.add_argument("--project", help="Target JLCEDA Pro window title/path substring")
    pp.add_argument("--pcb", help="Optional PCB document name substring")
    pp.add_argument("--schematic", help="Optional schematic (.eprj3/.net/IR .json) for net-aware room grouping")
    pp.add_argument("--board-width", type=float, help="Optional target board width in mm (auto-sized if omitted)")
    pp.add_argument("--board-height", type=float, help="Optional target board height in mm (auto-sized if omitted)")
    pp.add_argument("--no-optimize-orientation", action="store_true", help="Disable HPWL 0/90/180/270-deg rotation optimization")
    pp.add_argument("--board-outline", action="store_true", help="Draw a clean rounded rectangular BOARD_OUTLINE around placed footprints")
    pp.add_argument("--corner-radius", type=float, default=2.0, help="Board outline corner radius in mm (default 2.0)")
    pp.add_argument("--mounting-holes", action="store_true", help="Reserve corners and place 4x M3 non-plated mounting holes (3.2mm drill)")
    pp.add_argument("--tidy-silkscreen", action="store_true", help="Auto-deoverlap PCB silkscreen Designators off pads and enforce >=1.0mm legibility")
    pp.add_argument("--out", "-o", help="Optional directory to save pcb_place.js and pcb_place_report.json")
    pp.add_argument("--format", choices=("json", "markdown"), default="markdown")
    pp.set_defaults(func=cmd_pcb_place)

    pf = sub.add_parser(
        "pcb-finish",
        help="Live PCB finishing pipeline: non-blocking autoroute, dual-layer GND copper pour, silkscreen de-overlap & JLCPCB Gerber/BOM/CPL export",
    )
    pf.add_argument("--session", help="Explicit live JLCEDA Pro sessionId")
    pf.add_argument("--project", help="Target JLCEDA Pro window title/path substring")
    pf.add_argument("--pcb", help="Optional PCB document name substring")
    pf.add_argument("--schematic", help="Optional schematic (.eprj3/.net/IR .json) for post-finish BOM parity audit")
    pf.add_argument("--autoroute", action="store_true", help="Run JLCEDA Pro non-blocking startAutoRouting job and poll until completion")
    pf.add_argument("--autoroute-mode", choices=("ultra_fast", "completion", "faster"), default="ultra_fast")
    pf.add_argument("--clear-routing", action="store_true", help="Clear existing routing tracks before --autoroute")
    pf.add_argument("--autoroute-timeout", type=int, default=120, help="Autoroute polling timeout in seconds (default 120)")
    pf.add_argument("--pour-gnd", action="store_true", help="Create solid GND copper pours on TOP/BOTTOM inset >=0.4mm from board edge and rebuild")
    pf.add_argument("--pour-net", default="GND", help="Target copper pour net name (default GND)")
    pf.add_argument("--pour-layers", default="1,2", help="Comma-separated copper layer IDs (default 1,2 = TOP,BOTTOM)")
    pf.add_argument("--edge-inset", type=float, default=0.4, help="Copper pour edge inset in mm (default 0.40mm > JLCPCB 0.30mm min)")
    pf.add_argument("--tidy-silkscreen", action="store_true", help="Run standalone PCB silkscreen de-overlap & >=1.0mm legibility pass")
    pf.add_argument("--export-preview", action="store_true", help="Export merged vector PCB preview PDF (`pcb_preview.pdf`) for visual verification")
    pf.add_argument("--export-fab", action="store_true", help="Export JLCPCB fabrication pack (Gerber.zip + PickAndPlace.csv + BOM.csv) to --out/fab/ (gated by 0 unrouted ratlines)")
    pf.add_argument("--force-export-fab", action="store_true", help="Bypass unrouted-ratline / collision safety gate when exporting fab pack")
    pf.add_argument("--out", "-o", help="Output directory for fab pack and pcb_finish_report.json")
    pf.add_argument("--format", choices=("json", "markdown"), default="markdown")
    pf.set_defaults(func=cmd_pcb_finish)

    mcp = sub.add_parser("mcp", help="Run PinSync-EDA as a native stdio MCP (Model Context Protocol) server")
    mcp.set_defaults(func=cmd_mcp)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
