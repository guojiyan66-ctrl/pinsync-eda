"""Semantic Schematic Revision Diff & Blast-Radius Analyzer (`pinsync sch-diff`).

Inspired by `kicadiff` and `kicad-mcp-pro` while extending beyond pure EDA diff
into embedded firmware impact analysis:
1. Strips raw coordinate / UUID / graphical formatting noise to compare two
   schematic revisions (`.eprj3`, `.net`, `.json` IR, or live JLCEDA Pro session).
2. Component & BOM Delta: added, removed, and modified components (value, device,
   footprint, and LCSC `Supplier Part` changes).
3. Connectivity & Pin-Rewiring Delta: added/removed nets, exact pin-level
   `old_net -> new_net` rewires, and highlighted MCU GPIO reassignments.
4. Semantic ERC Risk Delta: newly introduced vs. resolved MCU/AF/voltage-domain
   electrical lint findings (ideal for CI/PR regression gating).
5. Firmware Blast-Radius Delta (optional `--firmware`): pinpoints exact `.h/.c/.ino`
   source lines newly broken (or fixed) by the schematic revision.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from pinsync_eda.diff_engine import diff_schematic_and_firmware
from pinsync_eda.ir import ComponentIR, HardwareIR
from pinsync_eda.linter import lint_hardware_ir


@dataclass
class ComponentChange:
    designator: str
    changes: dict[str, dict[str, str]]  # field -> {"before": ..., "after": ...}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PinRewire:
    designator: str
    pin_number: str
    pin_name: str
    gpio: str
    before_net: str
    after_net: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SchematicDiffReport:
    before_name: str
    after_name: str
    before_source: str
    after_source: str
    added_components: list[dict[str, str]] = field(default_factory=list)
    removed_components: list[dict[str, str]] = field(default_factory=list)
    modified_components: list[ComponentChange] = field(default_factory=list)
    added_nets: list[str] = field(default_factory=list)
    removed_nets: list[str] = field(default_factory=list)
    rewired_pins: list[PinRewire] = field(default_factory=list)
    mcu_pin_changes: list[PinRewire] = field(default_factory=list)
    new_lint_findings: list[dict[str, Any]] = field(default_factory=list)
    resolved_lint_findings: list[dict[str, Any]] = field(default_factory=list)
    firmware_path: str = ""
    newly_broken_firmware_pins: list[dict[str, Any]] = field(default_factory=list)
    resolved_firmware_mismatches: list[dict[str, Any]] = field(default_factory=list)
    has_changes: bool = False
    has_regressions: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "before_name": self.before_name,
            "after_name": self.after_name,
            "before_source": self.before_source,
            "after_source": self.after_source,
            "has_changes": self.has_changes,
            "has_regressions": self.has_regressions,
            "summary": {
                "added_components": len(self.added_components),
                "removed_components": len(self.removed_components),
                "modified_components": len(self.modified_components),
                "added_nets": len(self.added_nets),
                "removed_nets": len(self.removed_nets),
                "rewired_pins": len(self.rewired_pins),
                "mcu_pin_changes": len(self.mcu_pin_changes),
                "new_lint_findings": len(self.new_lint_findings),
                "resolved_lint_findings": len(self.resolved_lint_findings),
                "newly_broken_firmware_pins": len(self.newly_broken_firmware_pins),
                "resolved_firmware_mismatches": len(self.resolved_firmware_mismatches),
            },
            "added_components": self.added_components,
            "removed_components": self.removed_components,
            "modified_components": [c.to_dict() for c in self.modified_components],
            "added_nets": self.added_nets,
            "removed_nets": self.removed_nets,
            "rewired_pins": [p.to_dict() for p in self.rewired_pins],
            "mcu_pin_changes": [p.to_dict() for p in self.mcu_pin_changes],
            "new_lint_findings": self.new_lint_findings,
            "resolved_lint_findings": self.resolved_lint_findings,
            "firmware_path": self.firmware_path,
            "newly_broken_firmware_pins": self.newly_broken_firmware_pins,
            "resolved_firmware_mismatches": self.resolved_firmware_mismatches,
        }

    def to_markdown(self) -> str:
        verdict = "REGRESSION DETECTED" if self.has_regressions else ("NO ELECTRICAL CHANGES" if not self.has_changes else "CLEAN REVISION")
        lines = [
            f"# PinSync-EDA Schematic Semantic Diff: `{self.before_name}` → `{self.after_name}`",
            "",
            f"- **Verdict**: **{verdict}**",
            f"- **Before**: `{self.before_source}`",
            f"- **After**: `{self.after_source}`",
            (
                f"- **BOM Delta**: `+{len(self.added_components)}` added · `-{len(self.removed_components)}` removed · "
                f"`~{len(self.modified_components)}` modified"
            ),
            (
                f"- **Netlist Delta**: `+{len(self.added_nets)}` nets · `-{len(self.removed_nets)}` nets · "
                f"`{len(self.rewired_pins)}` pin rewire(s) (`{len(self.mcu_pin_changes)}` on MCU)"
            ),
            (
                f"- **Semantic ERC Delta**: `+{len(self.new_lint_findings)}` new finding(s) · "
                f"`-{len(self.resolved_lint_findings)}` resolved"
            ),
        ]
        if self.firmware_path:
            lines.append(
                f"- **Firmware Impact (`{self.firmware_path}`)**: `+{len(self.newly_broken_firmware_pins)}` newly broken · "
                f"`-{len(self.resolved_firmware_mismatches)}` resolved"
            )

        if self.added_components or self.removed_components or self.modified_components:
            lines.extend(["", "## 1. Component & BOM Changes", ""])
            if self.added_components:
                lines.extend(["| Action | Designator | Device / Name | Value | Footprint | LCSC |", "|---|---|---|---|---|---|"])
                for c in self.added_components:
                    lines.append(
                        f"| **ADDED** | `{c['designator']}` | `{c['device']}` | `{c['value']}` | `{c['footprint']}` | `{c['lcsc']}` |"
                    )
            if self.removed_components:
                if not self.added_components:
                    lines.extend(["| Action | Designator | Device / Name | Value | Footprint | LCSC |", "|---|---|---|---|---|---|"])
                for c in self.removed_components:
                    lines.append(
                        f"| **REMOVED** | `{c['designator']}` | `{c['device']}` | `{c['value']}` | `{c['footprint']}` | `{c['lcsc']}` |"
                    )
            if self.modified_components:
                lines.extend(["", "| Designator | Field | Before | After |", "|---|---|---|---|"])
                for mc in self.modified_components:
                    for field_name, delta in mc.changes.items():
                        lines.append(
                            f"| `{mc.designator}` | `{field_name}` | `{delta['before'] or '—'}` | `{delta['after'] or '—'}` |"
                        )

        if self.added_nets or self.removed_nets or self.rewired_pins:
            lines.extend(["", "## 2. Netlist & Pin Rewiring Changes", ""])
            if self.added_nets:
                lines.append(f"- **Added Nets**: {', '.join(f'`{n}`' for n in self.added_nets)}")
            if self.removed_nets:
                lines.append(f"- **Removed Nets**: {', '.join(f'`{n}`' for n in self.removed_nets)}")
            if self.rewired_pins:
                lines.extend(["", "| Pin | Pin Name / GPIO | Before Net | After Net |", "|---|---|---|---|"])
                for rw in self.rewired_pins:
                    pin_lbl = f"{rw.pin_name} ({rw.gpio})" if rw.gpio and rw.gpio != rw.pin_name else (rw.pin_name or rw.gpio or "—")
                    lines.append(
                        f"| `{rw.designator}.{rw.pin_number}` | `{pin_lbl}` | `{rw.before_net or 'NC'}` | `{rw.after_net or 'NC'}` |"
                    )

        if self.new_lint_findings or self.resolved_lint_findings:
            lines.extend(["", "## 3. Semantic ERC Risk Delta", ""])
            lines.extend(["| Delta | Severity | Code | Location | Message |", "|---|---|---|---|---|"])
            for f in self.new_lint_findings:
                lines.append(
                    f"| **NEW** | **{f['severity']}** | `{f['code']}` | `{f['location']}` | {f['message']} |"
                )
            for f in self.resolved_lint_findings:
                lines.append(
                    f"| **RESOLVED** | {f['severity']} | `{f['code']}` | `{f['location']}` | {f['message']} |"
                )

        if self.newly_broken_firmware_pins or self.resolved_firmware_mismatches:
            lines.extend(["", "## 4. Firmware Blast-Radius Impact", ""])
            lines.extend(["| Impact | Code | Signal | Firmware Location | Detail |", "|---|---|---|---|---|"])
            for it in self.newly_broken_firmware_pins:
                lines.append(
                    f"| **BROKEN** | `{it['code']}` | `{it['signal']}` | `{it['firmware_location']}` | {it['message']} |"
                )
            for it in self.resolved_firmware_mismatches:
                lines.append(
                    f"| **FIXED** | `{it['code']}` | `{it['signal']}` | `{it['firmware_location']}` | {it['message']} |"
                )

        return "\n".join(lines) + "\n"


def _comp_lcsc(comp: ComponentIR) -> str:
    for key in ("Supplier Part", "LCSC", "LCSC Part", "LCSC_PART"):
        val = str(comp.properties.get(key, "")).strip()
        if val:
            return val
    return ""


def _comp_summary(comp: ComponentIR) -> dict[str, str]:
    return {
        "designator": comp.designator,
        "device": comp.device or comp.name,
        "value": comp.value,
        "footprint": comp.footprint,
        "lcsc": _comp_lcsc(comp),
        "role": comp.role,
    }


def _extract_pin_net_map(ir: HardwareIR) -> dict[tuple[str, str], tuple[str, str, str]]:
    """Map `(designator, pin_number)` -> `(net_name, pin_name, gpio)`."""
    out: dict[tuple[str, str], tuple[str, str, str]] = {}
    for net in ir.nets:
        for ep in net.endpoints:
            key = (ep.designator, str(ep.pin_number))
            out[key] = (net.name, ep.pin_name, ep.gpio)
    return out


def _finding_sig(f: dict[str, Any]) -> tuple[str, str, str]:
    return (str(f.get("code", "")), str(f.get("location", "")), str(f.get("severity", "")))


def _fw_item_sig(it: dict[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(it.get("code", "")),
        str(it.get("signal", "")),
        str(it.get("firmware_location", "")),
        str(it.get("schematic_gpio", "")),
    )


def diff_schematics(
    before_ir: HardwareIR,
    after_ir: HardwareIR,
    *,
    mcu: str | None = None,
    wifi_enabled: bool = False,
    octal_psram: bool = False,
    strict_power: bool = False,
    firmware_path: str | Path | None = None,
    defines: dict[str, str] | list[str] | None = None,
    pio_env: str | None = None,
) -> SchematicDiffReport:
    """Compute semantic BOM, netlist, ERC risk, and optional firmware blast-radius diff."""
    before_comps = {c.designator: c for c in before_ir.components}
    after_comps = {c.designator: c for c in after_ir.components}

    added_components = [_comp_summary(after_comps[d]) for d in sorted(set(after_comps) - set(before_comps))]
    removed_components = [_comp_summary(before_comps[d]) for d in sorted(set(before_comps) - set(after_comps))]

    modified_components: list[ComponentChange] = []
    for des in sorted(set(before_comps) & set(after_comps)):
        bc = before_comps[des]
        ac = after_comps[des]
        b_fields = {
            "device": bc.device or bc.name,
            "value": bc.value,
            "footprint": bc.footprint,
            "lcsc": _comp_lcsc(bc),
        }
        a_fields = {
            "device": ac.device or ac.name,
            "value": ac.value,
            "footprint": ac.footprint,
            "lcsc": _comp_lcsc(ac),
        }
        delta = {
            k: {"before": b_fields[k], "after": a_fields[k]}
            for k in ("device", "value", "footprint", "lcsc")
            if b_fields[k] != a_fields[k]
        }
        if delta:
            modified_components.append(ComponentChange(designator=des, changes=delta))

    before_net_names = {n.name for n in before_ir.nets}
    after_net_names = {n.name for n in after_ir.nets}
    added_nets = sorted(after_net_names - before_net_names)
    removed_nets = sorted(before_net_names - after_net_names)

    before_pins = _extract_pin_net_map(before_ir)
    after_pins = _extract_pin_net_map(after_ir)
    mcu_designators = {c.designator for c in before_ir.components if c.role == "mcu"} | {
        c.designator for c in after_ir.components if c.role == "mcu"
    }

    rewired_pins: list[PinRewire] = []
    mcu_pin_changes: list[PinRewire] = []
    for key in sorted(set(before_pins) | set(after_pins)):
        b_net, b_pname, b_gpio = before_pins.get(key, ("", "", ""))
        a_net, a_pname, a_gpio = after_pins.get(key, ("", "", ""))
        if b_net == a_net:
            continue
        rw = PinRewire(
            designator=key[0],
            pin_number=key[1],
            pin_name=a_pname or b_pname,
            gpio=a_gpio or b_gpio,
            before_net=b_net,
            after_net=a_net,
        )
        rewired_pins.append(rw)
        if key[0] in mcu_designators or bool(rw.gpio):
            mcu_pin_changes.append(rw)

    # Semantic ERC Risk Delta
    before_lint = lint_hardware_ir(
        before_ir,
        mcu=mcu,
        wifi_enabled=wifi_enabled,
        octal_psram=octal_psram,
        strict_power=strict_power,
    ).to_dict()["findings"]
    after_lint = lint_hardware_ir(
        after_ir,
        mcu=mcu,
        wifi_enabled=wifi_enabled,
        octal_psram=octal_psram,
        strict_power=strict_power,
    ).to_dict()["findings"]
    b_sigs = {_finding_sig(f) for f in before_lint}
    a_sigs = {_finding_sig(f) for f in after_lint}
    new_lint_findings = [f for f in after_lint if _finding_sig(f) not in b_sigs]
    resolved_lint_findings = [f for f in before_lint if _finding_sig(f) not in a_sigs]

    # Optional Firmware Blast-Radius Delta
    fw_str = str(firmware_path).replace("\\", "/") if firmware_path else ""
    newly_broken_fw: list[dict[str, Any]] = []
    resolved_fw: list[dict[str, Any]] = []
    if firmware_path:
        b_fw = diff_schematic_and_firmware(before_ir, firmware_path, defines=defines, pio_env=pio_env).to_dict()["items"]
        a_fw = diff_schematic_and_firmware(after_ir, firmware_path, defines=defines, pio_env=pio_env).to_dict()["items"]
        b_fw_sigs = {_fw_item_sig(it) for it in b_fw}
        a_fw_sigs = {_fw_item_sig(it) for it in a_fw}
        newly_broken_fw = [
            it for it in a_fw if _fw_item_sig(it) not in b_fw_sigs and it.get("severity") in ("ERROR", "WARNING")
        ]
        resolved_fw = [
            it for it in b_fw if _fw_item_sig(it) not in a_fw_sigs and it.get("severity") in ("ERROR", "WARNING")
        ]

    has_changes = bool(
        added_components
        or removed_components
        or modified_components
        or added_nets
        or removed_nets
        or rewired_pins
    )
    has_regressions = any(f.get("severity") == "ERROR" for f in new_lint_findings) or bool(newly_broken_fw)

    return SchematicDiffReport(
        before_name=before_ir.project_name or "before",
        after_name=after_ir.project_name or "after",
        before_source=before_ir.source_path,
        after_source=after_ir.source_path,
        added_components=added_components,
        removed_components=removed_components,
        modified_components=modified_components,
        added_nets=added_nets,
        removed_nets=removed_nets,
        rewired_pins=rewired_pins,
        mcu_pin_changes=mcu_pin_changes,
        new_lint_findings=new_lint_findings,
        resolved_lint_findings=resolved_lint_findings,
        firmware_path=fw_str,
        newly_broken_firmware_pins=newly_broken_fw,
        resolved_firmware_mismatches=resolved_fw,
        has_changes=has_changes,
        has_regressions=has_regressions,
    )
