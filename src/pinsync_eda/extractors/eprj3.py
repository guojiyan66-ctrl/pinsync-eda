"""Offline extractor for JLCEDA Pro `.eprj3` folder-based projects.

Supports:
1. Reading `project.json` / manifest metadata from an `.eprj3` directory.
2. Consuming a bundled/exported Protel 2.0 `.net` file when present (highest fidelity).
3. Direct JSON-lines record stream extraction from `.esch2` schematic sheets
   (`COMPONENT`, `ATTR`, `WIRE`, `PIN`, `NET` records) when no `.net` export exists.
4. Graceful degradation with structured `DiagnosticIR` items on incomplete or
   malformed projects (never crashes).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pinsync_eda.extractors.netlist import normalize_gpio, parse_protel2_text
from pinsync_eda.ir import ComponentIR, DiagnosticIR, HardwareIR, NetIR, PinRef


def _parse_esch2_records(
    esch_files: list[Path],
    *,
    project_name: str,
    source_path: str,
    eda_version: str,
    diagnostics: list[DiagnosticIR],
) -> HardwareIR:
    """Best-effort extractor for JLCEDA Pro `.esch2` JSON-lines record streams."""
    components: dict[str, ComponentIR] = {}
    comp_by_id: dict[str, ComponentIR] = {}
    attrs_by_parent: dict[str, dict[str, str]] = {}
    nets_map: dict[str, list[PinRef]] = {}
    wire_nets: set[str] = set()

    for esch in esch_files:
        text = esch.read_text(encoding="utf-8", errors="replace")
        for lineno, raw in enumerate(text.splitlines(), start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                diagnostics.append(
                    DiagnosticIR(
                        code="EPRJ3_MALFORMED_RECORD",
                        severity="WARNING",
                        message=f"Skipping malformed JSON record at {esch.name}:{lineno}",
                        location=f"{esch.name}:{lineno}",
                    )
                )
                continue

            if not isinstance(rec, list) or not rec:
                continue
            rtype = str(rec[0]).upper()

            if rtype == "COMPONENT" and len(rec) >= 3:
                cid = str(rec[1])
                sym = str(rec[2]) if len(rec) > 2 else ""
                comp = ComponentIR(
                    designator=cid,
                    name=sym or cid,
                    device=sym,
                    role="unknown",
                    properties={"esch2Id": cid, "sheet": esch.name},
                )
                comp_by_id[cid] = comp
            elif rtype == "ATTR" and len(rec) >= 5:
                parent_id = str(rec[2])
                key = str(rec[3])
                val = str(rec[4]) if rec[4] is not None else ""
                attrs_by_parent.setdefault(parent_id, {})[key] = val
            elif rtype == "WIRE":
                # Capture any explicit net label token present in the wire record
                for item in rec[1:]:
                    if isinstance(item, dict) and item.get("net"):
                        wire_nets.add(str(item["net"]))
            elif rtype == "NET_LINK" and len(rec) >= 4:
                # Optional simplified record format supported in offline fixtures
                net_name = str(rec[1])
                designator = str(rec[2])
                pin_num = str(rec[3])
                pin_name = str(rec[4]) if len(rec) > 4 else ""
                nets_map.setdefault(net_name, []).append(
                    PinRef(
                        designator=designator,
                        pin_number=pin_num,
                        pin_name=pin_name,
                        gpio=normalize_gpio(pin_name),
                    )
                )

    for cid, comp in comp_by_id.items():
        attrs = attrs_by_parent.get(cid, {})
        des = attrs.get("Designator") or attrs.get("DESIGNATOR") or ""
        if des:
            comp.designator = des
        else:
            diagnostics.append(
                DiagnosticIR(
                    code="EPRJ3_MISSING_DESIGNATOR",
                    severity="WARNING",
                    message=f"Component record '{cid}' has no Designator attribute",
                    location=f"COMP:{cid}",
                    suggestion="Assign a unique Designator in JLCEDA Pro.",
                )
            )
        if attrs.get("Device"):
            comp.device = attrs["Device"]
        if attrs.get("Name"):
            comp.name = attrs["Name"]
        if attrs.get("Value"):
            comp.value = attrs["Value"]
        if attrs.get("Footprint"):
            comp.footprint = attrs["Footprint"]
        comp.properties.update(attrs)
        blob = f"{comp.device} {comp.name} {comp.value}".upper()
        if any(m in blob for m in ("ESP32", "STM32", "RP2040")):
            comp.role = "mcu"
        elif comp.designator.upper().startswith(("R", "C", "L")):
            comp.role = "passive"
        elif comp.designator.upper().startswith("LED"):
            comp.role = "led"
        elif comp.designator.upper().startswith(("J", "CN", "USB")):
            comp.role = "connector"
        elif comp.designator.upper().startswith("U"):
            comp.role = "ic"
        components[comp.designator] = comp

    nets: list[NetIR] = []
    for net_name, pins in nets_map.items():
        upper = net_name.upper()
        nets.append(
            NetIR(
                name=net_name,
                is_ground=upper in ("GND", "AGND", "DGND", "PGND", "VSS"),
                is_power=any(upper.startswith(p) for p in ("VCC", "VDD", "VBUS", "VBAT", "3V3", "5V")),
                endpoints=pins,
            )
        )
        for pin in pins:
            if pin.designator in components:
                components[pin.designator].pins.append(pin)

    for wnet in sorted(wire_nets - set(nets_map)):
        nets.append(NetIR(name=wnet, endpoints=[]))

    if not components and not nets:
        diagnostics.append(
            DiagnosticIR(
                code="EPRJ3_EMPTY_SCHEMATIC",
                severity="ERROR",
                message="No components or nets were found in the .eprj3 schematic sheets",
                location=source_path,
                suggestion="Save the project in JLCEDA Pro or export a Protel2 netlist for verification.",
            )
        )

    return HardwareIR(
        project_name=project_name,
        source_kind="eprj3",
        source_path=source_path,
        eda_version=eda_version,
        components=list(components.values()),
        nets=nets,
        diagnostics=diagnostics,
        metadata={
            "componentCount": len(components),
            "netCount": len(nets),
            "eschFiles": [f.name for f in esch_files],
        },
    )


def extract_eprj3(project_dir: str | Path) -> HardwareIR:
    """Extract canonical HardwareIR from an offline `.eprj3` project directory."""
    root = Path(project_dir)
    diagnostics: list[DiagnosticIR] = []
    norm_path = str(root).replace("\\", "/")

    if not root.exists():
        return HardwareIR(
            project_name=root.stem,
            source_kind="eprj3",
            source_path=norm_path,
            diagnostics=[
                DiagnosticIR(
                    code="EPRJ3_PATH_NOT_FOUND",
                    severity="ERROR",
                    message=f"Project path does not exist: {norm_path}",
                    location=norm_path,
                    suggestion="Provide a valid .eprj3 folder or Protel2 .net file path.",
                )
            ],
        )

    if root.is_file() and root.suffix.lower() == ".net":
        return parse_protel2_text(
            root.read_text(encoding="utf-8", errors="replace"),
            project_name=root.stem,
            source_path=norm_path,
            source_kind="netlist",
        )

    project_name = root.stem
    eda_version = ""

    manifest = root / "project.json"
    if manifest.is_file():
        try:
            meta: dict[str, Any] = json.loads(manifest.read_text(encoding="utf-8"))
            project_name = str(meta.get("friendlyName") or meta.get("name") or project_name)
            eda_version = str(meta.get("editorVersion") or meta.get("version") or "")
        except (OSError, json.JSONDecodeError) as exc:
            diagnostics.append(
                DiagnosticIR(
                    code="EPRJ3_INVALID_MANIFEST",
                    severity="WARNING",
                    message=f"Failed to parse project.json: {exc}",
                    location=str(manifest).replace("\\", "/"),
                )
            )
    else:
        diagnostics.append(
            DiagnosticIR(
                code="EPRJ3_MISSING_MANIFEST",
                severity="WARNING",
                message="project.json manifest not found in .eprj3 directory; falling back to directory scan",
                location=norm_path,
            )
        )

    # Prefer exported Protel2 netlist inside the project folder if available
    net_files = sorted(root.rglob("*.net"))
    if net_files:
        primary_net = net_files[0]
        ir = parse_protel2_text(
            primary_net.read_text(encoding="utf-8", errors="replace"),
            project_name=project_name,
            source_path=norm_path,
            source_kind="eprj3",
            eda_version=eda_version,
        )
        ir.diagnostics = diagnostics + ir.diagnostics
        ir.metadata["netlistFile"] = primary_net.name
        return ir

    esch_files = sorted(root.rglob("*.esch2"))
    if esch_files:
        return _parse_esch2_records(
            esch_files,
            project_name=project_name,
            source_path=norm_path,
            eda_version=eda_version,
            diagnostics=diagnostics,
        )

    diagnostics.append(
        DiagnosticIR(
            code="EPRJ3_NO_SCHEMATIC_DATA",
            severity="ERROR",
            message="No .net or .esch2 schematic files found in project directory",
            location=norm_path,
            suggestion="Ensure the directory is a valid JLCEDA Pro .eprj3 folder or export its Protel2 netlist.",
        )
    )
    return HardwareIR(
        project_name=project_name,
        source_kind="eprj3",
        source_path=norm_path,
        eda_version=eda_version,
        diagnostics=diagnostics,
    )
