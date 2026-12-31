"""Bidirectional schematic <-> firmware pin consistency diff engine (G3).

Compares canonical `HardwareIR` MCU pin bindings against firmware source pin
definitions, accurately detecting:
- PIN_SWAP: two related signals swapped between schematic and firmware
- PIN_MISMATCH: signal bound to different GPIOs in schematic vs. firmware
- FIRMWARE_ONLY_PIN: firmware references a GPIO unconnected in the schematic
- SCHEMATIC_UNMAPPED_PIN: schematic connects an MCU GPIO not found in firmware

Also provides deterministic firmware patch generation for mismatches/swaps.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
from typing import Any

from pinsync_eda.firmware_parser import FirmwarePinBinding, parse_firmware_path
from pinsync_eda.ir import HardwareIR

# Canonical signal role equivalence table so e.g. I2C_SDA <-> OLED_SDA,
# SPI_MOSI <-> SD_MOSI, I2S_DIN <-> I2S_DOUT match deterministically.
_SIGNAL_ROLE_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(^|[_-])(I2C\d*[_-])?(OLED[_-])?SDA\d*$", re.IGNORECASE), "I2C_SDA"),
    (re.compile(r"(^|[_-])(I2C\d*[_-])?(OLED[_-])?SCL\d*$", re.IGNORECASE), "I2C_SCL"),
    (re.compile(r"(^|[_-])(SPI\d*[_-])?(SD[_-])?MOSI\d*$", re.IGNORECASE), "SPI_MOSI"),
    (re.compile(r"(^|[_-])(SPI\d*[_-])?(SD[_-])?MISO\d*$", re.IGNORECASE), "SPI_MISO"),
    (re.compile(r"(^|[_-])(SPI\d*[_-])?(SD[_-])?(SCK|SCLK)\d*$", re.IGNORECASE), "SPI_SCK"),
    (re.compile(r"(^|[_-])(SPI\d*[_-])?(SD[_-])?(CS|SS)\d*$", re.IGNORECASE), "SPI_CS"),
    (re.compile(r"(^|[_-])(I2S\d*[_-])?(BCLK|BCK)\d*$", re.IGNORECASE), "I2S_BCLK"),
    (re.compile(r"(^|[_-])(I2S\d*[_-])?(LRC|LRCLK|WS)\d*$", re.IGNORECASE), "I2S_LRC"),
    (re.compile(r"(^|[_-])(I2S\d*[_-])?(DIN|DOUT|SD|DATA)\d*$", re.IGNORECASE), "I2S_DATA"),
    (re.compile(r"(^|[_-])ENC[_-]?A$", re.IGNORECASE), "ENC_A"),
    (re.compile(r"(^|[_-])ENC[_-]?B$", re.IGNORECASE), "ENC_B"),
    (re.compile(r"(^|[_-])ENC[_-]?SW$", re.IGNORECASE), "ENC_SW"),
]


def canonical_signal_key(name: str) -> str:
    clean = re.sub(r"^(PIN_|GPIO_)", "", name.strip().upper())
    clean = re.sub(r"_PIN$", "", clean)
    for pattern, canonical in _SIGNAL_ROLE_RULES:
        if pattern.search(clean):
            return canonical
    return clean


def canonical_gpio_name(gpio: str) -> str:
    """Normalize equivalent MCU GPIO aliases (e.g. RP2040 GP4 <-> GPIO4)."""
    clean = gpio.strip().upper()
    m = re.fullmatch(r"GP(\d{1,2})", clean)
    if m:
        return f"GPIO{m.group(1)}"
    return clean


@dataclass
class DiffItem:
    code: str  # PIN_SWAP | PIN_MISMATCH | FIRMWARE_ONLY_PIN | SCHEMATIC_UNMAPPED_PIN
    severity: str  # ERROR | WARNING | INFO
    signal: str
    schematic_net: str
    schematic_gpio: str
    firmware_symbol: str
    firmware_gpio: str
    firmware_location: str
    message: str
    suggestion: str
    raw_line: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DiffResult:
    project_name: str
    firmware_path: str
    matched_count: int = 0
    items: list[DiffItem] = field(default_factory=list)
    matched_pairs: list[dict[str, str]] = field(default_factory=list)

    @property
    def error_count(self) -> int:
        return sum(1 for it in self.items if it.severity == "ERROR")

    @property
    def warning_count(self) -> int:
        return sum(1 for it in self.items if it.severity == "WARNING")

    @property
    def passed(self) -> bool:
        return self.error_count == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "firmware_path": self.firmware_path,
            "passed": self.passed,
            "matched_count": self.matched_count,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "matched_pairs": self.matched_pairs,
            "items": [it.to_dict() for it in self.items],
        }

    def to_markdown(self) -> str:
        lines = [
            f"# PinSync-EDA Schematic <-> Firmware Diff Report: `{self.project_name}`",
            "",
            f"- **Firmware Source**: `{self.firmware_path}`",
            f"- **Status**: {'PASS (0 mismatches)' if self.passed else f'FAIL ({self.error_count} mismatch(es))'}",
            f"- **Matched Signals**: `{self.matched_count}` | **Errors**: `{self.error_count}` | **Warnings**: `{self.warning_count}`",
            "",
        ]
        if self.items:
            lines.extend(
                [
                    "## Discrepancies",
                    "",
                    "| Severity | Code | Signal | Schematic | Firmware | Source Location | Suggestion |",
                    "|---|---|---|---|---|---|---|",
                ]
            )
            for it in self.items:
                sch_desc = f"`{it.schematic_net}` = `{it.schematic_gpio}`" if it.schematic_gpio else "—"
                fw_desc = f"`{it.firmware_symbol}` = `{it.firmware_gpio}`" if it.firmware_gpio else "—"
                loc = f"`{it.firmware_location}`" if it.firmware_location else "—"
                lines.append(
                    f"| **{it.severity}** | `{it.code}` | `{it.signal}` | {sch_desc} | {fw_desc} | {loc} | {it.suggestion} |"
                )
        else:
            lines.append("All matched firmware pins agree 100% with the JLCEDA schematic netlist.")

        if self.matched_pairs:
            lines.extend(["", "## Verified Matching Signals", "", "| Signal | Schematic Net | Firmware Symbol | GPIO |", "|---|---|---|---|"])
            for p in self.matched_pairs:
                lines.append(f"| `{p['signal']}` | `{p['schematic_net']}` | `{p['firmware_symbol']}` | `{p['gpio']}` |")
        return "\n".join(lines) + "\n"


def _extract_schematic_gpio_map(ir: HardwareIR) -> dict[str, tuple[str, str]]:
    """Return canonical_signal -> (net_name, gpio) for MCU signal nets."""
    mcu_des = {c.designator for c in ir.components if c.role == "mcu"}
    if not mcu_des:
        for c in ir.components:
            if any(p.gpio for p in c.pins):
                mcu_des.add(c.designator)

    mapping: dict[str, tuple[str, str]] = {}
    for net in ir.nets:
        if net.is_power or net.is_ground:
            continue
        for ep in net.endpoints:
            if ep.gpio and (ep.designator in mcu_des or not mcu_des):
                key = canonical_signal_key(net.name)
                mapping[key] = (net.name, ep.gpio)
                break
    return mapping


def diff_schematic_and_firmware(
    ir: HardwareIR,
    firmware_path: str | Path,
    *,
    report_unmapped_schematic: bool = False,
    defines: dict[str, str] | list[str] | None = None,
    pio_env: str | None = None,
) -> DiffResult:
    """Compare schematic HardwareIR against firmware pin bindings (preprocessor-aware)."""
    fw_bindings = parse_firmware_path(firmware_path, defines=defines, pio_env=pio_env)
    sch_by_sig = _extract_schematic_gpio_map(ir)
    sch_gpio_to_sig = {canonical_gpio_name(gpio): (sig, net) for sig, (net, gpio) in sch_by_sig.items()}

    fw_by_sig: dict[str, FirmwarePinBinding] = {}
    for b in fw_bindings:
        sig = canonical_signal_key(b.symbol)
        if sig not in fw_by_sig:
            fw_by_sig[sig] = b

    matched_pairs: list[dict[str, str]] = []
    mismatches: dict[str, tuple[str, str, FirmwarePinBinding]] = {}
    items: list[DiffItem] = []

    for sig, binding in fw_by_sig.items():
        loc = f"{binding.file}:{binding.line}"
        fw_gpio_norm = canonical_gpio_name(binding.gpio)
        if sig in sch_by_sig:
            net_name, sch_gpio = sch_by_sig[sig]
            if canonical_gpio_name(sch_gpio) == fw_gpio_norm:
                matched_pairs.append(
                    {
                        "signal": sig,
                        "schematic_net": net_name,
                        "firmware_symbol": binding.symbol,
                        "gpio": sch_gpio,
                    }
                )
            else:
                mismatches[sig] = (net_name, sch_gpio, binding)
        else:
            # Check whether this firmware GPIO connects to any schematic net under a different name
            if fw_gpio_norm in sch_gpio_to_sig:
                other_sig, other_net = sch_gpio_to_sig[fw_gpio_norm]
                matched_pairs.append(
                    {
                        "signal": other_sig,
                        "schematic_net": other_net,
                        "firmware_symbol": binding.symbol,
                        "gpio": binding.gpio,
                    }
                )
            else:
                items.append(
                    DiffItem(
                        code="FIRMWARE_ONLY_PIN",
                        severity="WARNING",
                        signal=sig,
                        schematic_net="",
                        schematic_gpio="",
                        firmware_symbol=binding.symbol,
                        firmware_gpio=binding.gpio,
                        firmware_location=loc,
                        message=f"Firmware defines {binding.symbol}={binding.gpio}, which is not connected on the schematic",
                        suggestion="Verify wiring in JLCEDA schematic or remove unused firmware pin definition.",
                        raw_line=binding.raw_line,
                    )
                )

    # Upgrade mutually swapped pins to PIN_SWAP for crystal-clear root-cause reporting
    for sig, (net_name, sch_gpio, binding) in mismatches.items():
        loc = f"{binding.file}:{binding.line}"
        swap_partner = None
        for other_sig, (_other_net, other_sch_gpio, other_binding) in mismatches.items():
            if (
                other_sig != sig
                and canonical_gpio_name(binding.gpio) == canonical_gpio_name(other_sch_gpio)
                and canonical_gpio_name(sch_gpio) == canonical_gpio_name(other_binding.gpio)
            ):
                swap_partner = other_binding.symbol
                break

        code = "PIN_SWAP" if swap_partner else "PIN_MISMATCH"
        if swap_partner:
            msg = f"{binding.symbol} ({binding.gpio}) is swapped with {swap_partner}; schematic '{net_name}' uses {sch_gpio}"
        else:
            msg = f"{binding.symbol} uses {binding.gpio} in firmware, but schematic '{net_name}' connects to {sch_gpio}"

        items.append(
            DiffItem(
                code=code,
                severity="ERROR",
                signal=sig,
                schematic_net=net_name,
                schematic_gpio=sch_gpio,
                firmware_symbol=binding.symbol,
                firmware_gpio=binding.gpio,
                firmware_location=loc,
                message=msg,
                suggestion=f"Update {binding.symbol} in {loc} from {binding.gpio} to {sch_gpio} (or update schematic net '{net_name}').",
                raw_line=binding.raw_line,
            )
        )

    if report_unmapped_schematic:
        matched_nets = {p["schematic_net"] for p in matched_pairs} | {it.schematic_net for it in items if it.schematic_net}
        for sig, (net_name, sch_gpio) in sorted(sch_by_sig.items()):
            if net_name not in matched_nets:
                items.append(
                    DiffItem(
                        code="SCHEMATIC_UNMAPPED_PIN",
                        severity="INFO",
                        signal=sig,
                        schematic_net=net_name,
                        schematic_gpio=sch_gpio,
                        firmware_symbol="",
                        firmware_gpio="",
                        firmware_location="",
                        message=f"Schematic net '{net_name}' ({sch_gpio}) has no corresponding pin definition in firmware",
                        suggestion="Add pin configuration in firmware or confirm peripheral is unused in this build.",
                    )
                )

    return DiffResult(
        project_name=ir.project_name,
        firmware_path=str(firmware_path).replace("\\", "/"),
        matched_count=len(matched_pairs),
        items=items,
        matched_pairs=matched_pairs,
    )


def apply_firmware_pin_fixes(diff_result: DiffResult, firmware_root: str | Path) -> list[dict[str, str]]:
    """Deterministically patch firmware pin definitions to match the schematic (for G5 auto-heal)."""
    root = Path(firmware_root)
    base_dir = root.parent if root.is_file() else root
    changes_by_file: dict[Path, list[DiffItem]] = {}

    for it in diff_result.items:
        if it.code not in ("PIN_SWAP", "PIN_MISMATCH") or not it.firmware_location or not it.schematic_gpio:
            continue
        rel_file, _line_str = it.firmware_location.rsplit(":", 1)
        target = root if root.is_file() else (base_dir / rel_file)
        changes_by_file.setdefault(target, []).append(it)

    applied: list[dict[str, str]] = []
    for file_path, file_items in changes_by_file.items():
        lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        for it in file_items:
            lineno = int(it.firmware_location.rsplit(":", 1)[1]) - 1
            if not (0 <= lineno < len(lines)):
                continue
            old_line = lines[lineno]
            old_num = re.sub(r"^GPIO", "", it.firmware_gpio)
            new_num = re.sub(r"^GPIO", "", it.schematic_gpio)
            # Replace numeric token or GPIO_NUM_ token on that exact line only
            new_line = re.sub(rf"\bGPIO_NUM_{re.escape(old_num)}\b", f"GPIO_NUM_{new_num}", old_line, count=1)
            if new_line == old_line:
                new_line = re.sub(rf"(?<=[=\s]){re.escape(old_num)}\b", new_num, old_line, count=1)
            if new_line != old_line:
                lines[lineno] = new_line
                applied.append(
                    {
                        "file": str(file_path).replace("\\", "/"),
                        "line": str(lineno + 1),
                        "symbol": it.firmware_symbol,
                        "old": it.firmware_gpio,
                        "new": it.schematic_gpio,
                    }
                )
        file_path.write_text("".join(lines), encoding="utf-8")
    return applied
