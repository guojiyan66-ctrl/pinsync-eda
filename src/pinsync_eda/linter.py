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
_MODULE_BUILTIN_I2C_RE = re.compile(r"(OLED|SSD1306|SH1106|MODULE|BREAKOUT|GY-|LEVEL[_-]?SHIFT|TXS010|BSS138)", re.IGNORECASE)
_POWER_PIN_RE = re.compile(r"^(VCC|VDD|3V3|5V|VBUS|VBAT|VIN)$", re.IGNORECASE)
_GROUND_PIN_RE = re.compile(r"^(GND|AGND|DGND|PGND|VSS)$", re.IGNORECASE)
_USB_SIGNAL_RE = re.compile(r"(^|[_-])(USB|D[_-]?[PNM]|DM|DP|DN|D\+|D-)($|[_-])", re.IGNORECASE)
_PERIPH_AF_NET_RE = re.compile(
    r"(?:^|[_-])(I2C[12]|SPI[12]|U?S?ART[123]|CAN1)[_-](SCL|SDA|SCK|SCLK|MISO|MOSI|NSS|TXD?|RXD?)(?:$|[_-])",
    re.IGNORECASE,
)


def infer_rail_voltage(net_name: str) -> float | None:
    """Infer nominal DC voltage of a power rail name (e.g. '5V' -> 5.0, '3V3' -> 3.3)."""
    up = net_name.strip().upper().lstrip("+")
    if not up:
        return None
    if re.search(r"(^|[_-])(24V|24V0|VCC_24V)($|[_-])", up):
        return 24.0
    if re.search(r"(^|[_-])(12V|12V0|VCC_12V|VIN_12V)($|[_-])", up):
        return 12.0
    if re.search(r"(^|[_-])(5V|5V0|5\.0V|VBUS|VBUS_5V|VCC_5V|VDD_5V|USB_5V)($|[_-])", up):
        return 5.0
    if re.search(r"(^|[_-])(3V3|3\.3V|VCC_3V3|VDD_3V3|3V0)($|[_-])", up):
        return 3.3
    if re.search(r"(^|[_-])(1V8|1\.8V|VCC_1V8|VDD_1V8)($|[_-])", up):
        return 1.8
    return None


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
        if "ESP32-S3" in blob or "ESP32S3" in blob or "ESP32_S3" in blob:
            return "esp32-s3"
        if "ESP32-C3" in blob or "ESP32C3" in blob or "ESP32_C3" in blob:
            return "esp32-c3"
        if "ESP32" in blob:
            return "esp32-wroom-32"
        if "STM32F103" in blob or "STM32" in blob:
            return "stm32f103c8t6"
        if "RP2040" in blob:
            return "rp2040"
    return None


def _net_pullup_rails(
    net: NetIR,
    comp_map: dict[str, ComponentIR],
    nets_by_comp: dict[str, list[NetIR]],
) -> list[NetIR]:
    """Return all power rail nets connected to `net` through a pull-up resistor."""
    rails: list[NetIR] = []
    seen: set[str] = set()
    for ep in net.endpoints:
        comp = comp_map.get(ep.designator)
        if not comp:
            continue
        if comp.role == "passive" and comp.designator.upper().startswith("R"):
            for other in nets_by_comp.get(comp.designator, []):
                if other.is_power and other.name != net.name and other.name not in seen:
                    seen.add(other.name)
                    rails.append(other)
    return rails


def _net_has_pullup(
    net: NetIR,
    comp_map: dict[str, ComponentIR],
    nets_by_comp: dict[str, list[NetIR]],
) -> bool:
    """Check whether `net` is connected via a resistor to any power rail."""
    return bool(_net_pullup_rails(net, comp_map, nets_by_comp))


def _parse_peripheral_af_net(net_name: str) -> tuple[str, str] | None:
    """Parse explicit hardware bus instance & role (e.g. 'I2C1_SDA' -> ('I2C1', 'SDA'))."""
    m = _PERIPH_AF_NET_RE.search(net_name.strip().upper())
    if not m:
        return None
    inst = m.group(1).upper()
    role = m.group(2).upper()
    if inst.startswith("UART"):
        inst = "US" + inst[1:]  # UART1 -> USART1
    if role == "SCLK":
        role = "SCK"
    elif role == "TXD":
        role = "TX"
    elif role == "RXD":
        role = "RX"
    return inst, role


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
    octal_psram: bool = False,
    strict_power: bool = False,
    rules_dir: str | Path | None = None,
) -> LintResult:
    """Run deterministic MCU hardware constraint & semantic voltage-domain checks on a `HardwareIR`."""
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
    mcu_vdd = float(rules.get("voltage_logic_v", 3.3))
    flash_pins = set(rules.get("flash_reserved_pins", []))
    psram_pins = set(rules.get("octal_psram_reserved_pins", []))
    input_only = set(rules.get("input_only_pins", []))
    strapping = dict(rules.get("strapping_pins", {}))
    usb_jtag = dict(rules.get("usb_jtag_pins", {}))
    adc2_pins = set(rules.get("adc2_pins", []))
    adc1_pool = list(rules.get("adc1_pins") or ("GPIO32", "GPIO33", "GPIO34", "GPIO35", "GPIO36", "GPIO39"))
    ft_pins = {str(p).upper() for p in (rules.get("five_volt_tolerant_pins") or [])}
    peripheral_af = rules.get("peripheral_af") if isinstance(rules.get("peripheral_af"), dict) else {}

    # 1. Check power/ground short circuits & direct power-rail voltage overdrive on MCU pins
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

        rail_v = infer_rail_voltage(net.name)
        if rail_v is not None and rail_v > mcu_vdd + 0.3:
            for ep in net.endpoints:
                if ep.designator not in mcu_designators:
                    continue
                pin_up = ep.pin_name.strip().upper()
                # Allow dedicated 5V/VIN/VBUS board power input pins
                if any(tok in pin_up for tok in ("5V", "VIN", "VBUS")):
                    continue
                if ep.gpio and ep.gpio.upper() not in ft_pins:
                    findings.append(
                        DiagnosticIR(
                            code="VOLTAGE_DOMAIN_OVERDRIVE",
                            severity="ERROR",
                            message=(
                                f"Higher-voltage rail '{net.name}' ({rail_v:g}V) is tied directly to non-5V-tolerant "
                                f"{resolved_mcu} GPIO {ep.gpio} (max {mcu_vdd:g}V)"
                            ),
                            location=f"{ep.designator}.{ep.pin_number}({ep.gpio}) -> NET:{net.name}",
                            suggestion=f"Insert a voltage divider or logic level shifter down to {mcu_vdd:g}V.",
                        )
                    )
                elif not ep.gpio and re.match(r"^(3V3|VDD|VDDA|VCC)$", pin_up):
                    findings.append(
                        DiagnosticIR(
                            code="VOLTAGE_DOMAIN_OVERDRIVE",
                            severity="ERROR",
                            message=(
                                f"Higher-voltage rail '{net.name}' ({rail_v:g}V) is tied directly to "
                                f"{resolved_mcu} {mcu_vdd:g}V power pin {ep.designator}.{ep.pin_name}"
                            ),
                            location=f"{ep.designator}.{ep.pin_number}({ep.pin_name}) -> NET:{net.name}",
                            suggestion=f"Feed {ep.designator}.{ep.pin_name} from a regulated {mcu_vdd:g}V rail (LDO/DC-DC).",
                        )
                    )

    # 2. Check GPIO-level MCU constraints & STM32 hardware Alternate Function (AF) pinmux
    af_assignments: dict[str, list[tuple[str, str, NetIR, PinRef]]] = {}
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

            if gpio in psram_pins:
                findings.append(
                    DiagnosticIR(
                        code="MCU_PSRAM_PIN_CONFLICT",
                        severity="ERROR" if octal_psram else "WARNING",
                        message=(
                            f"{gpio} is reserved for Octal SPI PSRAM on {resolved_mcu} (e.g. N8R8/N16R8 modules); "
                            f"connected to '{net.name}'"
                        ),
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

            if gpio in usb_jtag and not _USB_SIGNAL_RE.search(net.name):
                uinfo = usb_jtag[gpio] if isinstance(usb_jtag[gpio], dict) else {}
                note = str(uinfo.get("note", "Native USB Serial/JTAG pin"))
                findings.append(
                    DiagnosticIR(
                        code="MCU_USB_JTAG_CONFLICT",
                        severity="WARNING",
                        message=f"{gpio} on {resolved_mcu} is {note}; connected to non-USB net '{net.name}'",
                        location=loc,
                        suggestion=suggest_str,
                    )
                )

            if gpio in adc2_pins and _ADC_SIGNAL_RE.search(net.name):
                sev = "ERROR" if wifi_enabled else "WARNING"
                adc1_candidates = [g for g in adc1_pool if g not in used_gpios_set]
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

            # Hardware Alternate Function (AF) pinmux validation (embassy-rs/stm32-data style)
            if peripheral_af:
                parsed_af = _parse_peripheral_af_net(net.name)
                if parsed_af:
                    inst, role = parsed_af
                    inst_map = peripheral_af.get(inst)
                    if isinstance(inst_map, dict):
                        legal_pins: list[str] = []
                        group_desc: list[str] = []
                        for grp_name, grp_roles in inst_map.items():
                            if isinstance(grp_roles, dict) and role in grp_roles:
                                gp_list = [str(p).upper() for p in grp_roles[role]]
                                legal_pins.extend(gp_list)
                                group_desc.append(f"{grp_name}: {'/'.join(gp_list)}")
                        if legal_pins:
                            af_assignments.setdefault(inst, []).append((role, gpio.upper(), net, ep))
                            if gpio.upper() not in legal_pins:
                                findings.append(
                                    DiagnosticIR(
                                        code="STM32_AF_ILLEGAL_PIN",
                                        severity="ERROR",
                                        message=(
                                            f"{resolved_mcu} hardware peripheral {inst}_{role} cannot map to {gpio} "
                                            f"(net '{net.name}'); legal AF pins: {', '.join(group_desc)}"
                                        ),
                                        location=loc,
                                        suggestion=f"Reassign {inst}_{role} to a legal hardware AF pin ({'; '.join(group_desc)}).",
                                    )
                                )

    # Check mixed default/remap groups within the same peripheral instance (e.g. I2C1_SCL=PB6 + I2C1_SDA=PB9)
    for inst, items in sorted(af_assignments.items()):
        if len(items) < 2:
            continue
        inst_map = peripheral_af.get(inst) or {}
        # Only check when every individual pin is legal in at least one group
        all_individually_legal = True
        for role, pin_up, _, _ in items:
            if not any(
                isinstance(grp, dict) and pin_up in [str(p).upper() for p in grp.get(role, [])]
                for grp in inst_map.values()
            ):
                all_individually_legal = False
                break
        if not all_individually_legal:
            continue
        compatible_groups = [
            grp_name
            for grp_name, grp in inst_map.items()
            if isinstance(grp, dict)
            and all(pin_up in [str(p).upper() for p in grp.get(role, [])] for role, pin_up, _, _ in items)
        ]
        if not compatible_groups:
            desc = ", ".join(f"{role}={pin}" for role, pin, _, _ in items)
            findings.append(
                DiagnosticIR(
                    code="STM32_AF_REMAP_MIXED",
                    severity="ERROR",
                    message=(
                        f"{resolved_mcu} peripheral {inst} mixes default and remapped AF pins ({desc}), "
                        f"which cannot be activated simultaneously via AFIO_MAPR"
                    ),
                    location=f"PERIPH:{inst}",
                    suggestion=f"Move all {inst} signals into the same AF group (all 'default' or all 'remap').",
                )
            )

    # 3. Check I2C bus pull-up resistors AND pull-up rail voltage domain compatibility
    i2c_rules = (rules.get("bus_rules") or {}).get("i2c", {})
    if i2c_rules.get("requires_pullup", True):
        for net in ir.nets:
            if not _I2C_NET_RE.search(net.name):
                continue
            pullup_rails = _net_pullup_rails(net, comp_map, nets_by_comp)
            if pullup_rails:
                mcu_eps = [ep for ep in net.endpoints if ep.designator in mcu_designators and ep.gpio]
                for pr in pullup_rails:
                    pv = infer_rail_voltage(pr.name)
                    if pv is not None and pv > mcu_vdd + 0.3:
                        non_ft = [ep.gpio for ep in mcu_eps if ep.gpio.upper() not in ft_pins]
                        if non_ft:
                            findings.append(
                                DiagnosticIR(
                                    code="I2C_PULLUP_VOLTAGE_MISMATCH",
                                    severity="ERROR",
                                    message=(
                                        f"I2C net '{net.name}' is pulled up to {pr.name} ({pv:g}V), exceeding "
                                        f"{resolved_mcu} {mcu_vdd:g}V tolerance on non-FT pin(s): {', '.join(non_ft)}"
                                    ),
                                    location=f"NET:{net.name}",
                                    suggestion=f"Connect the I2C pull-up resistor to {mcu_vdd:g}V (3V3) instead of {pr.name}.",
                                )
                            )
                        else:
                            # Even if MCU pin is 5V-tolerant (FT), warn if a 3.3V slave IC shares the bus
                            has_3v3_slave = False
                            for ep in net.endpoints:
                                c = comp_map.get(ep.designator)
                                if c and c.role == "ic" and ep.designator not in mcu_designators:
                                    c_rails = [
                                        infer_rail_voltage(cn.name)
                                        for cn in nets_by_comp.get(c.designator, [])
                                        if cn.is_power
                                    ]
                                    if any(v is not None and v <= mcu_vdd + 0.2 for v in c_rails):
                                        has_3v3_slave = True
                            if has_3v3_slave:
                                findings.append(
                                    DiagnosticIR(
                                        code="I2C_PULLUP_VOLTAGE_MISMATCH",
                                        severity="WARNING",
                                        message=(
                                            f"I2C net '{net.name}' is pulled up to {pr.name} ({pv:g}V) while sharing "
                                            f"the bus with a {mcu_vdd:g}V peripheral IC"
                                        ),
                                        location=f"NET:{net.name}",
                                        suggestion=f"Connect the I2C pull-up resistor to 3V3 or add a bidirectional I2C level shifter.",
                                    )
                                )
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

    # 4. Semantic cross-IC voltage-domain overdrive (5V-only bare IC -> non-FT 3.3V MCU GPIO)
    comp_supply_v: dict[str, list[float]] = {}
    for c in ir.components:
        if c.role != "ic" or c.designator in mcu_designators:
            continue
        if _MODULE_BUILTIN_I2C_RE.search(f"{c.name} {c.device} {c.value} {c.properties.get('DESCRIPTION', '')}"):
            continue
        vs: list[float] = []
        for cn in nets_by_comp.get(c.designator, []):
            if not cn.is_power:
                continue
            v = infer_rail_voltage(cn.name)
            if v is not None:
                vs.append(v)
        if vs:
            comp_supply_v[c.designator] = vs

    for net in ir.nets:
        if net.is_power or net.is_ground:
            continue
        mcu_non_ft = [
            ep for ep in net.endpoints
            if ep.designator in mcu_designators and ep.gpio and ep.gpio.upper() not in ft_pins
        ]
        if not mcu_non_ft:
            continue
        for ep in net.endpoints:
            vs = comp_supply_v.get(ep.designator)
            if vs and min(vs) > mcu_vdd + 0.3:
                c = comp_map[ep.designator]
                target = mcu_non_ft[0]
                findings.append(
                    DiagnosticIR(
                        code="VOLTAGE_DOMAIN_OVERDRIVE",
                        severity="ERROR",
                        message=(
                            f"5V-domain IC '{c.designator}' ({c.device or c.name}, supply {min(vs):g}V) connects directly "
                            f"to non-5V-tolerant {resolved_mcu} pin {target.gpio} ({mcu_vdd:g}V) on net '{net.name}'"
                        ),
                        location=f"{target.designator}.{target.pin_number}({target.gpio}) <-> {c.designator}.{ep.pin_name}",
                        suggestion=f"Add a level shifter / resistor divider, or power '{c.designator}' from {mcu_vdd:g}V if supported.",
                    )
                )

    # 5. Optional strict power-integrity check: MCU decoupling capacitor presence
    if strict_power and mcu_designators:
        mcu_pwr_nets: list[NetIR] = []
        for des in sorted(mcu_designators):
            for cn in nets_by_comp.get(des, []):
                if cn.is_power and cn not in mcu_pwr_nets:
                    v = infer_rail_voltage(cn.name)
                    if v is None or v <= mcu_vdd + 0.3:
                        mcu_pwr_nets.append(cn)
        for pnet in mcu_pwr_nets:
            has_decoupling_cap = False
            for ep in pnet.endpoints:
                c = comp_map.get(ep.designator)
                if c and c.role == "passive" and c.designator.upper().startswith("C"):
                    if any(other.is_ground for other in nets_by_comp.get(c.designator, [])):
                        has_decoupling_cap = True
                        break
            if not has_decoupling_cap:
                findings.append(
                    DiagnosticIR(
                        code="MCU_MISSING_DECOUPLING",
                        severity="WARNING",
                        message=f"MCU power rail '{pnet.name}' has no decoupling capacitor to GND detected",
                        location=f"NET:{pnet.name}",
                        suggestion="Place a 100nF (0805/0603) ceramic decoupling capacitor close to each MCU VDD/VSS pin pair.",
                    )
                )

    return LintResult(
        project_name=ir.project_name,
        mcu=resolved_mcu,
        findings=findings,
        used_gpios=sorted(used_gpios_set),
        available_safe_gpios=safe_pool,
    )
