"""Deterministic MCU hardware constraint linter (G2).

Operates solely on canonical `HardwareIR` + declarative YAML MCU rulesets
(`rules/*.yaml`), guaranteeing zero hallucination and reproducible diagnostics.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
from typing import Any

from pinsync_eda.ir import ComponentIR, DiagnosticIR, HardwareIR, NetIR, PinRef
from pinsync_eda.rules_loader import load_mcu_rules

_I2C_NET_RE = re.compile(r"(^|[_-])(I2C\d*[_-])?(SDA|SCL)\d*$", re.IGNORECASE)
_OUTPUT_SIGNAL_RE = re.compile(
    r"(LED|PWM|RELAY|BUZZ|BEEP|MOTOR|MOS|CTRL|EN|RST|RESET|CS|SS|SCK|CLK|MOSI|BCLK|LRC|LRCLK|WS|DIN|DOUT|TXD?|SDA|SCL)",
    re.IGNORECASE,
)
_ADC_SIGNAL_RE = re.compile(r"(^|[_-])(ADC\d*|AIN\d*|ANALOG|VBAT[_-]?SENSE|VBAT[_-]?DIV|NTC|LDR|POT|TEMP[_-]?SENS)", re.IGNORECASE)
_MODULE_BUILTIN_I2C_RE = re.compile(r"(OLED|SSD1306|SH1106|MODULE|BREAKOUT|GY-)", re.IGNORECASE)
_POWER_PIN_RE = re.compile(r"^(VCC|VDD|3V3|5V|VBUS|VBAT|VIN)$", re.IGNORECASE)
_GROUND_PIN_RE = re.compile(r"^(GND|AGND|DGND|PGND|VSS)$", re.IGNORECASE)


@dataclass
class LintResult:
    project_name: str
    mcu: str
    findings: list[DiagnosticIR] = field(default_factory=list)
    used_gpios: list[str] = field(default_factory=list)
    available_safe_gpios: list[str] = field(default_factory=list)

    @property
    def error_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "ERROR")

    @property
    def warning_count(self) -> int:
        return sum(1 for f in self.findings if f.severity == "WARNING")

    @property
    def passed(self) -> bool:
        return self.error_count == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "mcu": self.mcu,
            "passed": self.passed,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "used_gpios": self.used_gpios,
            "available_safe_gpios": self.available_safe_gpios,
            "findings": [asdict(f) for f in self.findings],
        }

    def to_markdown(self) -> str:
        lines = [
            f"# PinSync-EDA Hardware Lint Report: `{self.project_name}`",
            "",
            f"- **MCU Ruleset**: `{self.mcu}`",
            f"- **Status**: {'PASS (0 errors)' if self.passed else f'FAIL ({self.error_count} error(s))'}",
            f"- **Errors**: `{self.error_count}` | **Warnings**: `{self.warning_count}`",
            f"- **Used GPIOs ({len(self.used_gpios)})**: {', '.join(self.used_gpios) or 'None'}",
            f"- **Suggested Safe Free GPIOs**: {', '.join(self.available_safe_gpios[:8]) or 'None'}",
            "",
        ]
        if not self.findings:
            lines.append("No hardware constraint violations detected.")
            return "\n".join(lines) + "\n"

        lines.extend(["| Severity | Code | Location | Message | Suggestion |", "|---|---|---|---|---|"])
        for f in self.findings:
            lines.append(f"| **{f.severity}** | `{f.code}` | `{f.location}` | {f.message} | {f.suggestion} |")
        return "\n".join(lines) + "\n"


def infer_mcu_name(ir: HardwareIR) -> str | None:
    """Infer MCU ruleset name from component names/devices."""
    for comp in ir.components:
        blob = f"{comp.device} {comp.name} {comp.value}".upper()
        if "ESP32" in blob:
            return "esp32-wroom-32"
        if "STM32F103" in blob or "STM32" in blob:
            return "stm32f103c8t6"
        if "RP2040" in blob:
            return "rp2040"
    return None


def _net_has_pullup(
    net: NetIR,
    comp_map: dict[str, ComponentIR],
    nets_by_comp: dict[str, list[NetIR]],
) -> bool:
    """Check whether `net` is connected via a resistor to any power rail."""
    for ep in net.endpoints:
        comp = comp_map.get(ep.designator)
        if not comp:
            continue
        if comp.role == "passive" and comp.designator.upper().startswith("R"):
            other_nets = nets_by_comp.get(comp.designator, [])
            if any(other.is_power and other.name != net.name for other in other_nets):
                return True
    return False


def _net_only_module_breakout(net: NetIR, comp_map: dict[str, ComponentIR]) -> bool:
    """Return True if the non-MCU side is a known breakout module with onboard pull-ups."""
    non_mcu = [comp_map.get(ep.designator) for ep in net.endpoints if comp_map.get(ep.designator) and comp_map[ep.designator].role != "mcu"]
    if not non_mcu:
        return False
    return all(
        c is not None and bool(_MODULE_BUILTIN_I2C_RE.search(f"{c.name} {c.device} {c.value} {c.properties.get('DESCRIPTION', '')}"))
        for c in non_mcu
    )


def _net_looks_like_output_drive(net: NetIR, comp_map: dict[str, ComponentIR], mcu_des: set[str]) -> str | None:
    """Return a short reason if this net drives an output load or active output bus."""
    if _OUTPUT_SIGNAL_RE.search(net.name):
        return f"signal name '{net.name}' indicates output/clock/bus drive"
    for ep in net.endpoints:
        if ep.designator in mcu_des:
            continue
        comp = comp_map.get(ep.designator)
        if not comp:
            continue
        if comp.role in ("led", "transistor"):
            return f"drives {comp.role} '{comp.designator}' ({comp.device or comp.name})"
        # Check through a series resistor to an LED or transistor
        if comp.role == "passive" and comp.designator.upper().startswith("R"):
            if "LED" in net.name.upper() or "BASE" in net.name.upper() or "GATE" in net.name.upper():
                return f"drives load through resistor '{comp.designator}'"
    return None


def lint_hardware_ir(
    ir: HardwareIR,
    *,
    mcu: str | None = None,
    wifi_enabled: bool = False,
    strict_i2c_pullup: bool = False,
    rules_dir: str | Path | None = None,
) -> LintResult:
    """Run deterministic MCU hardware constraint checks on a `HardwareIR`."""
    resolved_mcu = mcu or infer_mcu_name(ir) or "esp32-wroom-32"
    rules = load_mcu_rules(resolved_mcu, rules_dir=rules_dir)

    comp_map = {c.designator: c for c in ir.components}
    mcu_designators = {c.designator for c in ir.components if c.role == "mcu"}
    # Also support breakout/header sockets carrying MCU GPIO pins (e.g., ESP32 baseboard J1)
    if not mcu_designators:
        for c in ir.components:
            if any(p.gpio for p in c.pins):
                mcu_designators.add(c.designator)

    nets_by_comp: dict[str, list[NetIR]] = {}
    for net in ir.nets:
        for ep in net.endpoints:
            nets_by_comp.setdefault(ep.designator, []).append(net)

    used_gpios_set: set[str] = set()
    gpio_to_refs: dict[str, list[tuple[NetIR, PinRef]]] = {}
    for net in ir.nets:
        for ep in net.endpoints:
            if ep.gpio and (ep.designator in mcu_designators or not mcu_designators):
                used_gpios_set.add(ep.gpio)
                gpio_to_refs.setdefault(ep.gpio, []).append((net, ep))

    safe_pool = [g for g in rules.get("safe_general_gpio", []) if g not in used_gpios_set]
    suggest_str = f"Consider remapping to a free safe GPIO: {', '.join(safe_pool[:4])}." if safe_pool else "Review pin assignment."

    findings: list[DiagnosticIR] = []
    flash_pins = set(rules.get("flash_reserved_pins", []))
    input_only = set(rules.get("input_only_pins", []))
    strapping = dict(rules.get("strapping_pins", {}))
    adc2_pins = set(rules.get("adc2_pins", []))

    # 1. Check power/ground short circuits on every net
    for net in ir.nets:
        has_pwr_pin = any(_POWER_PIN_RE.match(ep.pin_name) for ep in net.endpoints)
        has_gnd_pin = any(_GROUND_PIN_RE.match(ep.pin_name) for ep in net.endpoints)
        if (net.is_ground and has_pwr_pin) or (net.is_power and has_gnd_pin) or (has_pwr_pin and has_gnd_pin):
            findings.append(
                DiagnosticIR(
                    code="POWER_GROUND_SHORT",
                    severity="ERROR",
                    message=f"Net '{net.name}' mixes power and ground pins ({', '.join(f'{e.designator}.{e.pin_name}' for e in net.endpoints[:6])})",
                    location=f"NET:{net.name}",
                    suggestion="Separate power rail and ground net immediately before manufacturing.",
                )
            )

    # 2. Check GPIO-level MCU constraints
    for gpio, bindings in sorted(gpio_to_refs.items()):
        for net, ep in bindings:
            if net.is_power or net.is_ground:
                continue
            loc = f"{ep.designator}.{ep.pin_number}({gpio}) -> NET:{net.name}"

            if gpio in flash_pins:
                findings.append(
                    DiagnosticIR(
                        code="MCU_FLASH_PIN_CONFLICT",
                        severity="ERROR",
                        message=f"{gpio} is reserved for internal SPI Flash on {resolved_mcu} and cannot be used for '{net.name}'",
                        location=loc,
                        suggestion=suggest_str,
                    )
                )

            if gpio in input_only:
                reason = _net_looks_like_output_drive(net, comp_map, mcu_designators)
                if reason:
                    findings.append(
                        DiagnosticIR(
                            code="MCU_INPUT_ONLY_OUTPUT_MISUSE",
                            severity="ERROR",
                            message=f"{gpio} on {resolved_mcu} is INPUT-ONLY (no output driver/internal pull-up), but net '{net.name}' {reason}",
                            location=loc,
                            suggestion=suggest_str,
                        )
                    )

            if gpio in strapping:
                info = strapping[gpio] if isinstance(strapping[gpio], dict) else {}
                sev = str(info.get("severity", "WARNING")).upper()
                req = str(info.get("boot_requirement", "Boot strapping pin"))
                # Do not warn when a debug pin (e.g. STM32 PA13/PA14) is wired to its intended SWD/JTAG debug net!
                net_up = net.name.strip().upper()
                is_intended_debug = (
                    ("SWDIO" in req.upper() and any(k in net_up for k in ("SWDIO", "JTMS")))
                    or ("SWCLK" in req.upper() and any(k in net_up for k in ("SWCLK", "JTCK")))
                    or ("SWO" in req.upper() and "SWO" in net_up)
                )
                # Skip benign INFO-only pins unless driving external load
                if sev in ("ERROR", "WARNING") and not is_intended_debug:
                    findings.append(
                        DiagnosticIR(
                            code="MCU_STRAPPING_PIN_CONFLICT",
                            severity=sev,
                            message=f"{gpio} is a strapping/boot pin ({req}); connected to '{net.name}'",
                            location=loc,
                            suggestion=suggest_str,
                        )
                    )

            if gpio in adc2_pins and _ADC_SIGNAL_RE.search(net.name):
                sev = "ERROR" if wifi_enabled else "WARNING"
                adc1_candidates = [g for g in ("GPIO32", "GPIO33", "GPIO34", "GPIO35", "GPIO36", "GPIO39") if g not in used_gpios_set]
                adc_hint = f"Move analog input '{net.name}' to ADC1: {', '.join(adc1_candidates[:4])}." if adc1_candidates else suggest_str
                findings.append(
                    DiagnosticIR(
                        code="MCU_ADC2_WIFI_CONFLICT",
                        severity=sev,
                        message=f"{gpio} belongs to ADC2 which cannot be read reliably while Wi-Fi is active (net '{net.name}')",
                        location=loc,
                        suggestion=adc_hint,
                    )
                )

    # 3. Check I2C bus pull-up resistors
    i2c_rules = (rules.get("bus_rules") or {}).get("i2c", {})
    if i2c_rules.get("requires_pullup", True):
        for net in ir.nets:
            if not _I2C_NET_RE.search(net.name):
                continue
            if _net_has_pullup(net, comp_map, nets_by_comp):
                continue
            if not strict_i2c_pullup and _net_only_module_breakout(net, comp_map):
                continue
            findings.append(
                DiagnosticIR(
                    code="I2C_MISSING_PULLUP",
                    severity="WARNING",
                    message=f"I2C bus net '{net.name}' has no pull-up resistor to power rail detected",
                    location=f"NET:{net.name}",
                    suggestion="Add a 4.7kOhm (2.2k-10k) pull-up resistor from this net to 3V3.",
                )
            )

    return LintResult(
        project_name=ir.project_name,
        mcu=resolved_mcu,
        findings=findings,
        used_gpios=sorted(used_gpios_set),
        available_safe_gpios=safe_pool,
    )
