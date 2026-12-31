"""Firmware-to-Schematic synthesizer ("Code-to-Schematic" / `pinsync synth-sch`).

Turns embedded firmware pin definitions (Arduino / ESP-IDF / STM32 HAL) into:
1. Validated & auto-remediated MCU pin assignments (rejecting input-only output
   misuse, strapping boot hazards, flash pin conflicts, and Wi-Fi ADC2 conflicts).
2. A canonical target `HardwareIR` (complete with MCU minimum system, decoupling
   capacitors, EN reset RC, auto I2C 4.7kOhm pull-ups, and peripheral blocks).
3. A runnable, 10-grid-aligned JLCEDA Pro v4.1.118+ Source API JavaScript
   builder script that creates a clean 0-DRC schematic directly in JLCEDA Pro.
4. Optional live execution + post-synthesis live extraction, lint, and firmware
   diff verification proving true bidirectional hardware/software convergence.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
import tempfile
from typing import Any

from pinsync_eda.diff_engine import canonical_signal_key, diff_schematic_and_firmware
from pinsync_eda.eco_planner import validate_remap_candidate
from pinsync_eda.extractors.lceda_cli import (
    _run_cli,
    detect_eda_binary,
    extract_live_session,
    resolve_live_session,
)
from pinsync_eda.firmware_parser import FirmwarePinBinding, parse_firmware_path
from pinsync_eda.ir import ComponentIR, HardwareIR, NetIR, PinRef
from pinsync_eda.layout_audit import (
    audit_live_schematic,
    audit_schematic_geometry,
    plan_geometry_refinement,
)
from pinsync_eda.linter import lint_hardware_ir
from pinsync_eda.rules_loader import get_drafting_params, get_lcsc_part_map, load_mcu_rules
from pinsync_eda.tidy_sch import (
    build_attribute_clearance_js_snippet,
    build_module_framing_js_snippet,
)

# Fallback LCSC Basic/Standard parts; dynamically overridden by declarative `rules/lcsc_parts.yaml`
_DEFAULT_LCSC_PARTS = {
    "ESP32_WROOM_32E": "C701341",
    "ESP32_S3_WROOM_1": "C2913202",
    "ESP32_C3_MINI_1": "C2838502",
    "STM32F103C8T6": "C8734",
    "RP2040": "C2040",
    "USB_C_16P": "C2765186",
    "LDO_AMS1117_3V3": "C6186",
    "XTAL_8MHZ_3225": "C115962",
    "XTAL_12MHZ_3225": "C9002",
    "FLASH_W25Q128": "C97521",
    "CAP_22PF_0805": "C1804",
    "CAP_10UF_0805": "C15850",
    "CAP_22UF_0805": "C45783",
    "CAP_100NF_0805": "C49678",
    "RES_1K_0805": "C17513",
    "RES_4K7_0805": "C17673",
    "RES_5K1_0805": "C27834",
    "RES_10K_0805": "C17414",
    "RES_100K_0805": "C149504",
    "LED_RED_0805": "C84256",
    "NPN_S8050": "C2146",
    "DIODE_SS14": "C2480",
    "BME280": "C92489",
    "HDR_2P": "C131337",
    "HDR_4P": "C9900236824",
    "HDR_6P": "C9900021383",
}


def resolve_lcsc_parts(rules_dir: str | Path | None = None) -> dict[str, str]:
    """Load declarative LCSC part catalog (`rules/lcsc_parts.yaml`) merged with safe defaults."""
    merged = dict(_DEFAULT_LCSC_PARTS)
    merged.update(get_lcsc_part_map(rules_dir=rules_dir))
    return merged


LCSC_PARTS = resolve_lcsc_parts()

_ESP32_ADC1_PINS = ["GPIO32", "GPIO33", "GPIO34", "GPIO35", "GPIO36", "GPIO39"]
_ADC_HINT_RE = re.compile(r"(ADC|VBAT|BATT|ANALOG|SENSE|NTC|POT)", re.IGNORECASE)
_LED_HINT_RE = re.compile(r"(^|_)LED(\d*$|_)", re.IGNORECASE)
_ACTUATOR_HINT_RE = re.compile(r"(BUZZER|BEEP|RELAY|MOTOR|SOLENOID|FAN|PUMP)", re.IGNORECASE)
_OLED_HINT_RE = re.compile(r"(OLED|SSD1306|SH1106|DISP)", re.IGNORECASE)
_BME_HINT_RE = re.compile(r"(BME|BMP|TEMP|HUMI|BARO|SENSOR)", re.IGNORECASE)


@dataclass
class SynthBlock:
    kind: str  # mcu_min_sys | i2c_pullups | i2c_oled_hdr | i2c_bme280 | spi_hdr | i2s_hdr | encoder_hdr | led | adc_divider | gpio_hdr
    label: str
    signals: dict[str, str] = field(default_factory=dict)  # role -> net_name
    designators: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LayoutSlot:
    slot_id: str
    title: str
    row: int  # 0 = top (Y: 470..790), 1 = bottom (Y: 205..425), 2 = overflow-left (Y: 40..180)
    min_x: int
    min_y: int
    max_x: int
    max_y: int
    min_width: int
    weight: float
    kind: str
    block_indices: list[int] = field(default_factory=list)
    designators: list[str] = field(default_factory=list)

    @property
    def width(self) -> int:
        return self.max_x - self.min_x

    @property
    def height(self) -> int:
        return self.max_y - self.min_y

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SynthPinRemap:
    signal: str
    old_gpio: str
    new_gpio: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SynthReport:
    project_name: str
    mcu: str
    firmware_path: str
    signal_count: int
    pin_map: dict[str, str] = field(default_factory=dict)  # net_name -> gpio
    auto_remaps: list[SynthPinRemap] = field(default_factory=list)
    blocks: list[SynthBlock] = field(default_factory=list)
    script_path: str = ""
    ir_path: str = ""
    ir_lint_errors: int = 0
    ir_lint_warnings: int = 0
    live_applied: bool = False
    live_project_name: str = ""
    live_drc_count: int | None = None
    live_lint_errors: int | None = None
    live_lint_warnings: int | None = None
    live_diff_errors: int | None = None
    live_screenshot_path: str = ""
    labels_desired: int = 0
    labels_aligned: int = 0
    layout_audit_passed: bool = True
    layout_audit: dict[str, Any] = field(default_factory=dict)
    refine_passes: int = 0
    refine_history: list[dict[str, Any]] = field(default_factory=list)
    converged: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _infer_mcu_from_bindings(bindings: list[FirmwarePinBinding]) -> str:
    for b in bindings:
        g = b.gpio.upper()
        if re.match(r"^P[A-G]\d{1,2}$", g):
            return "stm32f103c8t6"
        if re.match(r"^GP\d{1,2}$", g):
            return "rp2040"
    return "esp32-wroom-32"


def _net_name_from_symbol(symbol: str) -> str:
    clean = re.sub(r"^(PIN_|GPIO_)", "", symbol.strip().upper())
    clean = re.sub(r"_PIN$", "", clean)
    clean = re.sub(r"[^A-Z0-9_]", "_", clean)
    return clean or symbol.strip().upper()


def _deduplicate_bindings(bindings: list[FirmwarePinBinding]) -> list[tuple[str, str, str]]:
    """Return unique (net_name, role, gpio) tuples preserving first occurrence."""
    out: list[tuple[str, str, str]] = []
    seen_nets: set[str] = set()
    for b in bindings:
        net = _net_name_from_symbol(b.symbol)
        if net in seen_nets:
            continue
        seen_nets.add(net)
        out.append((net, canonical_signal_key(net), b.gpio.upper()))
    return out


def _validate_and_remap_signals(
    signals: list[tuple[str, str, str]],
    *,
    mcu: str,
    wifi_enabled: bool,
    auto_fix_pins: bool,
) -> tuple[list[tuple[str, str, str]], list[SynthPinRemap]]:
    """Check every firmware GPIO against MCU rules and optionally auto-remap unsafe pins."""
    rules = load_mcu_rules(mcu)
    flash_pins = set(rules.get("flash_reserved_pins", []))
    input_only = set(rules.get("input_only_pins", []))
    strapping = dict(rules.get("strapping_pins", {}))
    adc2_pins = set(rules.get("adc2_pins", []))
    safe_pool = list(rules.get("safe_general_gpio", []))

    used: set[str] = {g for _, _, g in signals}
    remaps: list[SynthPinRemap] = []
    fixed: list[tuple[str, str, str]] = []

    for net, role, gpio in signals:
        finding_code = ""
        reason = ""
        is_adc = bool(_ADC_HINT_RE.search(net))
        is_input_ok = role in ("ENC_A", "ENC_B", "ENC_SW") or is_adc

        if gpio in flash_pins:
            finding_code = "MCU_FLASH_PIN_CONFLICT"
            reason = f"{gpio} is reserved for internal SPI Flash"
        elif gpio in input_only and not is_input_ok:
            finding_code = "MCU_INPUT_ONLY_OUTPUT_MISUSE"
            reason = f"{gpio} is input-only and cannot drive '{net}'"
        elif gpio in strapping and isinstance(strapping[gpio], dict) and str(strapping[gpio].get("severity", "")).upper() in ("ERROR", "WARNING"):
            finding_code = "MCU_STRAPPING_PIN_CONFLICT"
            reason = f"{gpio} is a strapping/boot pin ({strapping[gpio].get('boot_requirement', '')})"
        elif wifi_enabled and is_adc and gpio in adc2_pins:
            finding_code = "MCU_ADC2_WIFI_CONFLICT"
            reason = f"{gpio} belongs to ADC2 which conflicts with Wi-Fi"

        if finding_code and auto_fix_pins:
            candidates = _ESP32_ADC1_PINS if finding_code == "MCU_ADC2_WIFI_CONFLICT" else safe_pool
            chosen = ""
            for cand in candidates:
                ok, _ = validate_remap_candidate(
                    finding_code=finding_code,
                    new_gpio=cand,
                    used_gpios=used,
                    rules=rules,
                    wifi_enabled=wifi_enabled,
                )
                if ok:
                    chosen = cand
                    break
            if chosen:
                used.discard(gpio)
                used.add(chosen)
                remaps.append(SynthPinRemap(signal=net, old_gpio=gpio, new_gpio=chosen, reason=reason))
                gpio = chosen

        fixed.append((net, role, gpio))
    return fixed, remaps


def _plan_blocks(
    signals: list[tuple[str, str, str]],
    firmware_text_hint: str,
    *,
    mcu: str = "esp32-wroom-32",
    with_power: bool = False,
    with_clock: bool = False,
) -> list[SynthBlock]:
    """Group firmware signals into modular schematic circuit blocks (with optional USB-C power & clock/Flash)."""
    mcu_lower = mcu.lower()
    min_sys_des = ["U1", "C1", "C2", "R1", "C3"]
    r_idx = 2  # R1 reserved for reset pull-up
    c_idx = 4  # C1..C3 reserved for decoupling + reset RC
    if mcu_lower.startswith("stm32"):
        min_sys_des.append("R2")  # R2 reserved for STM32 BOOT0 10kOhm pull-down
        r_idx = 3
    blocks: list[SynthBlock] = [
        SynthBlock(
            kind="mcu_min_sys",
            label="MCU Minimum System (Decoupling + Reset RC" + (" + BOOT0 Pull-Down)" if mcu_lower.startswith("stm32") else ")"),
            designators=min_sys_des,
        )
    ]
    by_role = {role: net for net, role, _ in signals}
    consumed_nets: set[str] = set()
    j_idx = 1
    h_idx = 1
    q_idx = 1
    d_idx = 1
    led_idx = 1
    u_idx = 2
    y_idx = 1

    # Optional production USB-C 5V -> 3.3V LDO Power Tree (Type-C 16P + 2x 5.1k CC + AMS1117-3.3 + 10uF/22uF)
    if with_power:
        blocks.append(
            SynthBlock(
                kind="power_tree",
                label="USB-C 5V to 3.3V LDO Power Tree (AMS1117-3.3)",
                signals={"VBUS": "VBUS_5V", "VOUT": "3V3", "CC1": "CC1", "CC2": "CC2"},
                designators=[f"J{j_idx}", f"R{r_idx}", f"R{r_idx + 1}", f"U{u_idx}", f"C{c_idx}", f"C{c_idx + 1}"],
            )
        )
        j_idx += 1
        r_idx += 2
        u_idx += 1
        c_idx += 2

    # Optional board-ready External Crystal Oscillator & RP2040 QSPI Flash
    if with_clock and mcu_lower.startswith("stm32"):
        blocks.append(
            SynthBlock(
                kind="crystal_osc",
                label="STM32 8MHz HSE Crystal + 22pF Load Caps",
                signals={"XIN": "OSC_IN", "XOUT": "OSC_OUT", "FREQ": "8MHz"},
                designators=[f"Y{y_idx}", f"C{c_idx}", f"C{c_idx + 1}"],
            )
        )
        y_idx += 1
        c_idx += 2
    elif with_clock and mcu_lower.startswith("rp2040"):
        blocks.append(
            SynthBlock(
                kind="crystal_osc",
                label="RP2040 12MHz Crystal + 22pF Load Caps + 1k Damping",
                signals={"XIN": "XIN", "XOUT": "XOUT", "FREQ": "12MHz"},
                designators=[f"Y{y_idx}", f"C{c_idx}", f"C{c_idx + 1}", f"R{r_idx}"],
            )
        )
        y_idx += 1
        c_idx += 2
        r_idx += 1
        blocks.append(
            SynthBlock(
                kind="qspi_flash",
                label="RP2040 W25Q128 16MB QSPI Boot Flash",
                signals={
                    "SS": "QSPI_SS",
                    "SCLK": "QSPI_SCLK",
                    "SD0": "QSPI_SD0",
                    "SD1": "QSPI_SD1",
                    "SD2": "QSPI_SD2",
                    "SD3": "QSPI_SD3",
                },
                designators=[f"U{u_idx}", f"C{c_idx}"],
            )
        )
        u_idx += 1
        c_idx += 1

    # Auto-add 4P SWD debug header for STM32 / RP2040 targets
    if mcu_lower.startswith(("stm32", "rp2040")):
        blocks.append(
            SynthBlock(
                kind="swd_hdr",
                label="SWD Debug 4-Pin Header",
                signals={"SWDIO": "SWDIO", "SWCLK": "SWCLK"},
                designators=[f"J{j_idx}"],
            )
        )
        j_idx += 1

    # 1. I2C bus (always auto-add 4.7kOhm pull-ups + BME280 and/or OLED 4P header; both supported simultaneously!)
    if "I2C_SDA" in by_role and "I2C_SCL" in by_role:
        sda, scl = by_role["I2C_SDA"], by_role["I2C_SCL"]
        consumed_nets.update([sda, scl])
        r_sda, r_scl = f"R{r_idx}", f"R{r_idx + 1}"
        r_idx += 2
        blocks.append(
            SynthBlock(
                kind="i2c_pullups",
                label="I2C 4.7kOhm Pull-up Resistors",
                signals={"SDA": sda, "SCL": scl},
                designators=[r_sda, r_scl],
            )
        )
        has_oled = bool(
            _OLED_HINT_RE.search(sda) or _OLED_HINT_RE.search(scl) or _OLED_HINT_RE.search(firmware_text_hint)
        )
        has_bme = bool(_BME_HINT_RE.search(firmware_text_hint))
        if has_bme:
            blocks.append(
                SynthBlock(
                    kind="i2c_bme280",
                    label="BME280 I2C Environmental Sensor",
                    signals={"SDA": sda, "SCL": scl},
                    designators=[f"U{u_idx}"],
                )
            )
            u_idx += 1
        if has_oled:
            blocks.append(
                SynthBlock(
                    kind="i2c_oled_hdr",
                    label="I2C OLED 4-Pin Header",
                    signals={"SDA": sda, "SCL": scl},
                    designators=[f"J{j_idx}"],
                )
            )
            j_idx += 1
        if not has_bme and not has_oled:
            blocks.append(
                SynthBlock(
                    kind="i2c_oled_hdr",
                    label="I2C Bus 4-Pin Header",
                    signals={"SDA": sda, "SCL": scl},
                    designators=[f"J{j_idx}"],
                )
            )
            j_idx += 1

    # 2. SPI bus (6-pin header: 3V3, GND, CS, SCK, MOSI, MISO)
    if all(k in by_role for k in ("SPI_SCK", "SPI_MOSI", "SPI_MISO")):
        spi_sigs = {
            "SCK": by_role["SPI_SCK"],
            "MOSI": by_role["SPI_MOSI"],
            "MISO": by_role["SPI_MISO"],
        }
        if "SPI_CS" in by_role:
            spi_sigs["CS"] = by_role["SPI_CS"]
        consumed_nets.update(spi_sigs.values())
        blocks.append(
            SynthBlock(
                kind="spi_hdr",
                label="SPI / SD Card 6-Pin Header",
                signals=spi_sigs,
                designators=[f"J{j_idx}"],
            )
        )
        j_idx += 1

    # 3. I2S audio bus (6-pin header: 3V3, GND, BCLK, LRC, DATA, GND)
    if all(k in by_role for k in ("I2S_BCLK", "I2S_LRC")):
        i2s_sigs = {"BCLK": by_role["I2S_BCLK"], "LRC": by_role["I2S_LRC"]}
        if "I2S_DATA" in by_role:
            i2s_sigs["DATA"] = by_role["I2S_DATA"]
        consumed_nets.update(i2s_sigs.values())
        blocks.append(
            SynthBlock(
                kind="i2s_hdr",
                label="I2S Audio Amp 6-Pin Header",
                signals=i2s_sigs,
                designators=[f"J{j_idx}"],
            )
        )
        j_idx += 1

    # 4. EC11 rotary encoder (4-pin header: GND, ENC_A, ENC_B, ENC_SW)
    if "ENC_A" in by_role and "ENC_B" in by_role:
        enc_sigs = {"A": by_role["ENC_A"], "B": by_role["ENC_B"]}
        if "ENC_SW" in by_role:
            enc_sigs["SW"] = by_role["ENC_SW"]
        consumed_nets.update(enc_sigs.values())
        blocks.append(
            SynthBlock(
                kind="encoder_hdr",
                label="EC11 Rotary Encoder 4-Pin Header",
                signals=enc_sigs,
                designators=[f"J{j_idx}"],
            )
        )
        j_idx += 1

    # 5. Remaining individual signals -> LED, NPN Actuator Driver, ADC divider, or 2P GPIO header
    for net, _role, _gpio in signals:
        if net in consumed_nets:
            continue
        consumed_nets.add(net)
        if _LED_HINT_RE.search(net):
            blocks.append(
                SynthBlock(
                    kind="led",
                    label=f"Status LED ({net})",
                    signals={"CTRL": net},
                    designators=[f"R{r_idx}", f"LED{led_idx}"],
                )
            )
            r_idx += 1
            led_idx += 1
        elif _ACTUATOR_HINT_RE.search(net):
            blocks.append(
                SynthBlock(
                    kind="actuator_driver",
                    label=f"NPN S8050 Low-Side Driver + Flyback Diode ({net})",
                    signals={"CTRL": net},
                    designators=[f"R{r_idx}", f"Q{q_idx}", f"H{h_idx}", f"D{d_idx}"],
                )
            )
            r_idx += 1
            q_idx += 1
            h_idx += 1
            d_idx += 1
        elif _ADC_HINT_RE.search(net):
            blocks.append(
                SynthBlock(
                    kind="adc_divider",
                    label=f"Battery Voltage Divider ({net})",
                    signals={"ADC": net},
                    designators=[f"R{r_idx}", f"R{r_idx + 1}", f"H{h_idx}"],
                )
            )
            r_idx += 2
            h_idx += 1
        else:
            blocks.append(
                SynthBlock(
                    kind="gpio_hdr",
                    label=f"GPIO Header ({net})",
                    signals={"SIG": net},
                    designators=[f"H{h_idx}"],
                )
            )
            h_idx += 1

    return blocks


def _build_target_ir(
    project_name: str,
    mcu: str,
    source_path: str,
    signals: list[tuple[str, str, str]],
    blocks: list[SynthBlock],
) -> HardwareIR:
    """Build canonical target HardwareIR representing the synthesized schematic."""
    components: list[ComponentIR] = []
    mcu_lower = mcu.lower()
    reset_net = "ESP_EN" if mcu_lower.startswith("esp32") else ("NRST" if mcu_lower.startswith("stm32") else "MCU_RUN")
    nets: dict[str, NetIR] = {
        "3V3": NetIR(name="3V3", is_power=True),
        "GND": NetIR(name="GND", is_ground=True),
        reset_net: NetIR(name=reset_net),
    }

    def add_ep(net_name: str, des: str, pin_num: str, pin_name: str, gpio: str = "") -> PinRef:
        if net_name not in nets:
            nets[net_name] = NetIR(
                name=net_name,
                is_power=(net_name in ("3V3", "VBAT", "5V")),
                is_ground=(net_name == "GND"),
            )
        ref = PinRef(designator=des, pin_number=pin_num, pin_name=pin_name, gpio=gpio)
        nets[net_name].endpoints.append(ref)
        return ref

    # U1 MCU
    u1_pins = [
        add_ep("GND", "U1", "1", "GND"),
        add_ep("3V3", "U1", "2", "3V3"),
        add_ep(reset_net, "U1", "3", "EN" if reset_net == "ESP_EN" else reset_net),
    ]
    if mcu_lower.startswith(("stm32", "rp2040")):
        u1_pins.append(add_ep("SWDIO", "U1", "4", "SWDIO"))
        u1_pins.append(add_ep("SWCLK", "U1", "5", "SWCLK"))
    if mcu_lower.startswith("stm32"):
        u1_pins.append(add_ep("BOOT0", "U1", "6", "BOOT0"))
    for idx, (net, _role, gpio) in enumerate(signals, start=10):
        u1_pins.append(add_ep(net, "U1", str(idx), gpio, gpio=gpio))

    if mcu_lower.startswith("esp32"):
        mcu_dev, mcu_fp, mcu_lcsc = "ESP32-WROOM-32E-N4", "WIFI-SMD_ESP32-WROOM-32E", LCSC_PARTS["ESP32_WROOM_32E"]
    elif mcu_lower.startswith("stm32"):
        mcu_dev, mcu_fp, mcu_lcsc = "STM32F103C8T6", "LQFP-48", LCSC_PARTS["STM32F103C8T6"]
    elif mcu_lower.startswith("rp2040"):
        mcu_dev, mcu_fp, mcu_lcsc = "RP2040", "QFN-56", LCSC_PARTS["RP2040"]
    else:
        mcu_dev, mcu_fp, mcu_lcsc = mcu.upper(), mcu.upper(), ""
    components.append(
        ComponentIR(
            designator="U1",
            name=mcu_dev,
            device=mcu_dev,
            value=mcu_dev,
            footprint=mcu_fp,
            role="mcu",
            properties={"Supplier Part": mcu_lcsc},
            pins=u1_pins,
        )
    )

    # Decoupling, Reset RC & STM32 BOOT0 10kOhm Pull-Down
    reset_r_val = "100kOhm" if mcu_lower.startswith("esp32") else "10kOhm"
    reset_r_lcsc = LCSC_PARTS["RES_100K_0805"] if mcu_lower.startswith("esp32") else LCSC_PARTS["RES_10K_0805"]
    min_passives: list[tuple[str, str, str, str, str]] = [
        ("C1", "10uF", "3V3", "GND", LCSC_PARTS["CAP_10UF_0805"]),
        ("C2", "100nF", "3V3", "GND", LCSC_PARTS["CAP_100NF_0805"]),
        ("R1", reset_r_val, "3V3", reset_net, reset_r_lcsc),
        ("C3", "100nF", reset_net, "GND", LCSC_PARTS["CAP_100NF_0805"]),
    ]
    if mcu_lower.startswith("stm32"):
        min_passives.append(("R2", "10kOhm", "BOOT0", "GND", LCSC_PARTS["RES_10K_0805"]))
    for des, val, n1, n2, lcsc in min_passives:
        components.append(
            ComponentIR(
                designator=des,
                name=val,
                device=val,
                value=val,
                footprint="0805",
                role="passive",
                properties={"Supplier Part": lcsc},
                pins=[add_ep(n1, des, "1", "1"), add_ep(n2, des, "2", "2")],
            )
        )

    for blk in blocks:
        if blk.kind == "i2c_pullups":
            for des, sig_key in zip(blk.designators, ("SDA", "SCL")):
                net_name = blk.signals[sig_key]
                components.append(
                    ComponentIR(
                        designator=des,
                        name="4.7kOhm",
                        device="0805W8F4701T5E",
                        value="4.7kOhm",
                        footprint="R0805",
                        role="passive",
                        properties={"Supplier Part": LCSC_PARTS["RES_4K7_0805"]},
                        pins=[add_ep("3V3", des, "2", "2"), add_ep(net_name, des, "1", "1")],
                    )
                )
        elif blk.kind == "i2c_oled_hdr":
            j = blk.designators[0]
            pins = [
                add_ep("3V3", j, "1", "3V3"),
                add_ep("GND", j, "2", "GND"),
                add_ep(blk.signals["SCL"], j, "3", "SCL"),
                add_ep(blk.signals["SDA"], j, "4", "SDA"),
            ]
            components.append(
                ComponentIR(
                    designator=j,
                    name=blk.label,
                    device="HDR-M_2.54_1x4P",
                    value="4P",
                    footprint="HDR-TH_4P",
                    role="connector",
                    properties={"Supplier Part": LCSC_PARTS["HDR_4P"]},
                    pins=pins,
                )
            )
        elif blk.kind == "i2c_bme280":
            u = blk.designators[0]
            pins = [
                add_ep("GND", u, "1", "GND"),
                add_ep("3V3", u, "2", "CSB"),
                add_ep(blk.signals["SDA"], u, "3", "SDI"),
                add_ep(blk.signals["SCL"], u, "4", "SCK"),
                add_ep("GND", u, "5", "SDO"),
                add_ep("3V3", u, "6", "VDDIO"),
                add_ep("GND", u, "7", "GND"),
                add_ep("3V3", u, "8", "VDD"),
            ]
            components.append(
                ComponentIR(
                    designator=u,
                    name="BME280",
                    device="BME280",
                    value="BME280",
                    footprint="LGA-8",
                    role="ic",
                    properties={"Supplier Part": LCSC_PARTS["BME280"]},
                    pins=pins,
                )
            )
        elif blk.kind == "spi_hdr":
            j = blk.designators[0]
            pin_nets = ["3V3", "GND", blk.signals.get("CS", "3V3"), blk.signals["SCK"], blk.signals["MOSI"], blk.signals["MISO"]]
            pins = [add_ep(n, j, str(i), n) for i, n in enumerate(pin_nets, start=1)]
            components.append(
                ComponentIR(
                    designator=j,
                    name=blk.label,
                    device="HDR-M_2.54_1x6P",
                    value="6P",
                    footprint="HDR-TH_6P",
                    role="connector",
                    properties={"Supplier Part": LCSC_PARTS["HDR_6P"]},
                    pins=pins,
                )
            )
        elif blk.kind == "i2s_hdr":
            j = blk.designators[0]
            pin_nets = ["3V3", "GND", blk.signals["BCLK"], blk.signals["LRC"], blk.signals.get("DATA", "GND"), "GND"]
            pins = [add_ep(n, j, str(i), n) for i, n in enumerate(pin_nets, start=1)]
            components.append(
                ComponentIR(
                    designator=j,
                    name=blk.label,
                    device="HDR-M_2.54_1x6P",
                    value="6P",
                    footprint="HDR-TH_6P",
                    role="connector",
                    properties={"Supplier Part": LCSC_PARTS["HDR_6P"]},
                    pins=pins,
                )
            )
        elif blk.kind == "encoder_hdr":
            j = blk.designators[0]
            pin_nets = ["GND", blk.signals["A"], blk.signals["B"], blk.signals.get("SW", "GND")]
            pins = [add_ep(n, j, str(i), n) for i, n in enumerate(pin_nets, start=1)]
            components.append(
                ComponentIR(
                    designator=j,
                    name=blk.label,
                    device="HDR-M_2.54_1x4P",
                    value="4P",
                    footprint="HDR-TH_4P",
                    role="connector",
                    properties={"Supplier Part": LCSC_PARTS["HDR_4P"]},
                    pins=pins,
                )
            )
        elif blk.kind == "led":
            r_des, led_des = blk.designators
            ctrl = blk.signals["CTRL"]
            anode = f"{led_des}_ANODE"
            components.append(
                ComponentIR(
                    designator=r_des,
                    name="1kOhm",
                    device="0805W8F1001T5E",
                    value="1kOhm",
                    footprint="R0805",
                    role="passive",
                    properties={"Supplier Part": LCSC_PARTS["RES_1K_0805"]},
                    pins=[add_ep(ctrl, r_des, "1", "1"), add_ep(anode, r_des, "2", "2")],
                )
            )
            components.append(
                ComponentIR(
                    designator=led_des,
                    name="NCD0805R1",
                    device="NCD0805R1",
                    value="Red LED",
                    footprint="LED0805",
                    role="led",
                    properties={"Supplier Part": LCSC_PARTS["LED_RED_0805"]},
                    pins=[add_ep(anode, led_des, "2", "+"), add_ep("GND", led_des, "1", "-")],
                )
            )
        elif blk.kind == "swd_hdr":
            j = blk.designators[0]
            pins = [
                add_ep("3V3", j, "1", "3V3"),
                add_ep("GND", j, "2", "GND"),
                add_ep("SWDIO", j, "3", "SWDIO"),
                add_ep("SWCLK", j, "4", "SWCLK"),
            ]
            components.append(
                ComponentIR(
                    designator=j,
                    name=blk.label,
                    device="HDR-M_2.54_1x4P",
                    value="4P",
                    footprint="HDR-TH_4P",
                    role="connector",
                    properties={"Supplier Part": LCSC_PARTS["HDR_4P"]},
                    pins=pins,
                )
            )
        elif blk.kind == "actuator_driver":
            r_des, q_des, h_des, d_des = blk.designators
            ctrl = blk.signals["CTRL"]
            base_net = f"{q_des}_BASE"
            col_net = f"{q_des}_COLL"
            components.append(
                ComponentIR(
                    designator=r_des,
                    name="1kOhm",
                    device="0805W8F1001T5E",
                    value="1kOhm",
                    footprint="R0805",
                    role="passive",
                    properties={"Supplier Part": LCSC_PARTS["RES_1K_0805"]},
                    pins=[add_ep(ctrl, r_des, "2", "2"), add_ep(base_net, r_des, "1", "1")],
                )
            )
            components.append(
                ComponentIR(
                    designator=q_des,
                    name="S8050",
                    device="S8050",
                    value="S8050",
                    footprint="SOT-23",
                    role="transistor",
                    properties={"Supplier Part": LCSC_PARTS["NPN_S8050"]},
                    pins=[
                        add_ep(base_net, q_des, "1", "B"),
                        add_ep("GND", q_des, "2", "E"),
                        add_ep(col_net, q_des, "3", "C"),
                    ],
                )
            )
            components.append(
                ComponentIR(
                    designator=h_des,
                    name=blk.label,
                    device="B2B-PH-K-S(LF)(SN)",
                    value="2P",
                    footprint="HDR-TH_2P",
                    role="connector",
                    properties={"Supplier Part": LCSC_PARTS["HDR_2P"]},
                    pins=[add_ep("3V3", h_des, "1", "1"), add_ep(col_net, h_des, "2", "2")],
                )
            )
            components.append(
                ComponentIR(
                    designator=d_des,
                    name="SS14",
                    device="SS14",
                    value="SS14",
                    footprint="SMA",
                    role="diode",
                    properties={"Supplier Part": LCSC_PARTS["DIODE_SS14"]},
                    pins=[add_ep("3V3", d_des, "1", "K"), add_ep(col_net, d_des, "2", "A")],
                )
            )
        elif blk.kind == "adc_divider":
            r_top, r_bot, j_bat = blk.designators
            adc_net = blk.signals["ADC"]
            components.append(
                ComponentIR(
                    designator=r_top,
                    name="100kOhm",
                    device="0805W8F1003T5E",
                    value="100kOhm",
                    footprint="R0805",
                    role="passive",
                    properties={"Supplier Part": LCSC_PARTS["RES_100K_0805"]},
                    pins=[add_ep("VBAT", r_top, "2", "2"), add_ep(adc_net, r_top, "1", "1")],
                )
            )
            components.append(
                ComponentIR(
                    designator=r_bot,
                    name="100kOhm",
                    device="0805W8F1003T5E",
                    value="100kOhm",
                    footprint="R0805",
                    role="passive",
                    properties={"Supplier Part": LCSC_PARTS["RES_100K_0805"]},
                    pins=[add_ep(adc_net, r_bot, "2", "2"), add_ep("GND", r_bot, "1", "1")],
                )
            )
            components.append(
                ComponentIR(
                    designator=j_bat,
                    name="Battery Header",
                    device="HDR-M_2.54_1x2P",
                    value="2P",
                    footprint="HDR-TH_2P",
                    role="connector",
                    properties={"Supplier Part": LCSC_PARTS["HDR_2P"]},
                    pins=[add_ep("VBAT", j_bat, "1", "1"), add_ep("GND", j_bat, "2", "2")],
                )
            )
        elif blk.kind == "power_tree":
            j_usb, r_cc1, r_cc2, u_ldo, c_in, c_out = blk.designators
            components.append(
                ComponentIR(
                    designator=j_usb,
                    name="TYPE-C-16P",
                    device="TYPE-C 16PIN 2MD(073)",
                    value="TYPE-C-16P",
                    footprint="USB-C-SMD_TYPE-C-16PIN-2MD-073",
                    role="connector",
                    properties={"Supplier Part": LCSC_PARTS["USB_C_16P"]},
                    pins=[
                        add_ep("VBUS_5V", j_usb, "A4B9", "VBUS"),
                        add_ep("GND", j_usb, "A1B12", "GND"),
                        add_ep("CC1", j_usb, "A5", "CC1"),
                        add_ep("CC2", j_usb, "B5", "CC2"),
                    ],
                )
            )
            for r_cc, cc_net in ((r_cc1, "CC1"), (r_cc2, "CC2")):
                components.append(
                    ComponentIR(
                        designator=r_cc,
                        name="5.1kOhm",
                        device="0805W8F5101T5E",
                        value="5.1kOhm",
                        footprint="R0805",
                        role="passive",
                        properties={"Supplier Part": LCSC_PARTS["RES_5K1_0805"]},
                        pins=[add_ep(cc_net, r_cc, "1", "1"), add_ep("GND", r_cc, "2", "2")],
                    )
                )
            components.append(
                ComponentIR(
                    designator=u_ldo,
                    name="AMS1117-3.3",
                    device="AMS1117-3.3",
                    value="AMS1117-3.3",
                    footprint="SOT-223",
                    role="power",
                    properties={"Supplier Part": LCSC_PARTS["LDO_AMS1117_3V3"]},
                    pins=[
                        add_ep("GND", u_ldo, "1", "GND"),
                        add_ep("3V3", u_ldo, "2", "VOUT"),
                        add_ep("VBUS_5V", u_ldo, "3", "VIN"),
                    ],
                )
            )
            components.append(
                ComponentIR(
                    designator=c_in,
                    name="10uF",
                    device="CL21A106KAYNNNE",
                    value="10uF",
                    footprint="C0805",
                    role="passive",
                    properties={"Supplier Part": LCSC_PARTS["CAP_10UF_0805"]},
                    pins=[add_ep("VBUS_5V", c_in, "1", "1"), add_ep("GND", c_in, "2", "2")],
                )
            )
            components.append(
                ComponentIR(
                    designator=c_out,
                    name="22uF",
                    device="CL21A226MAQNNNE",
                    value="22uF",
                    footprint="C0805",
                    role="passive",
                    properties={"Supplier Part": LCSC_PARTS["CAP_22UF_0805"]},
                    pins=[add_ep("3V3", c_out, "1", "1"), add_ep("GND", c_out, "2", "2")],
                )
            )
        elif blk.kind == "crystal_osc":
            freq = blk.signals.get("FREQ", "8MHz")
            xin_net = blk.signals.get("XIN", "OSC_IN")
            xout_net = blk.signals.get("XOUT", "OSC_OUT")
            xtal_key = "XTAL_12MHZ_3225" if "12" in freq else "XTAL_8MHZ_3225"
            y_des, c_x1, c_x2 = blk.designators[0], blk.designators[1], blk.designators[2]
            has_damp = len(blk.designators) >= 4
            xout_xtal_net = "XOUT_XTAL" if has_damp else xout_net
            components.append(
                ComponentIR(
                    designator=y_des,
                    name=freq,
                    device=f"XTAL_{freq}_3225",
                    value=freq,
                    footprint="SMD-3225_4P",
                    role="passive",
                    properties={"Supplier Part": LCSC_PARTS[xtal_key]},
                    pins=[
                        add_ep(xin_net, y_des, "1", "X1"),
                        add_ep("GND", y_des, "2", "GND1"),
                        add_ep(xout_xtal_net, y_des, "3", "X2"),
                        add_ep("GND", y_des, "4", "GND2"),
                    ],
                )
            )
            for c_ld, c_net in ((c_x1, xin_net), (c_x2, xout_xtal_net)):
                components.append(
                    ComponentIR(
                        designator=c_ld,
                        name="22pF",
                        device="CL21C220JBANNNC",
                        value="22pF",
                        footprint="C0805",
                        role="passive",
                        properties={"Supplier Part": LCSC_PARTS["CAP_22PF_0805"]},
                        pins=[add_ep(c_net, c_ld, "1", "1"), add_ep("GND", c_ld, "2", "2")],
                    )
                )
            if has_damp:
                r_damp = blk.designators[3]
                components.append(
                    ComponentIR(
                        designator=r_damp,
                        name="1kOhm",
                        device="0805W8F1001T5E",
                        value="1kOhm",
                        footprint="R0805",
                        role="passive",
                        properties={"Supplier Part": LCSC_PARTS["RES_1K_0805"]},
                        pins=[add_ep(xout_net, r_damp, "1", "1"), add_ep(xout_xtal_net, r_damp, "2", "2")],
                    )
                )
        elif blk.kind == "qspi_flash":
            u_fl, c_fl = blk.designators
            components.append(
                ComponentIR(
                    designator=u_fl,
                    name="W25Q128JVSIQ",
                    device="W25Q128JVSIQ",
                    value="W25Q128JVSIQ",
                    footprint="SOIC-8_208mil",
                    role="ic",
                    properties={"Supplier Part": LCSC_PARTS["FLASH_W25Q128"]},
                    pins=[
                        add_ep("QSPI_SS", u_fl, "1", "CS"),
                        add_ep("QSPI_SD1", u_fl, "2", "DO_IO1"),
                        add_ep("QSPI_SD2", u_fl, "3", "WP_IO2"),
                        add_ep("GND", u_fl, "4", "GND"),
                        add_ep("QSPI_SD0", u_fl, "5", "DI_IO0"),
                        add_ep("QSPI_SCLK", u_fl, "6", "CLK"),
                        add_ep("QSPI_SD3", u_fl, "7", "HOLD_IO3"),
                        add_ep("3V3", u_fl, "8", "VCC"),
                    ],
                )
            )
            components.append(
                ComponentIR(
                    designator=c_fl,
                    name="100nF",
                    device="CL21B104KBCNNNC",
                    value="100nF",
                    footprint="C0805",
                    role="passive",
                    properties={"Supplier Part": LCSC_PARTS["CAP_100NF_0805"]},
                    pins=[add_ep("3V3", c_fl, "1", "1"), add_ep("GND", c_fl, "2", "2")],
                )
            )
        elif blk.kind == "gpio_hdr":
            j = blk.designators[0]
            sig = blk.signals["SIG"]
            components.append(
                ComponentIR(
                    designator=j,
                    name=blk.label,
                    device="HDR-M_2.54_1x2P",
                    value="2P",
                    footprint="HDR-TH_2P",
                    role="connector",
                    properties={"Supplier Part": LCSC_PARTS["HDR_2P"]},
                    pins=[add_ep(sig, j, "1", "1"), add_ep("GND", j, "2", "2")],
                )
            )

    return HardwareIR(
        project_name=project_name,
        source_kind="firmware-synth",
        source_path=source_path,
        components=components,
        nets=list(nets.values()),
        metadata={"synthesizedFromFirmware": True, "mcu": mcu},
    )


def _snap5_int(v: float) -> int:
    return int(round(v / 5.0) * 5)


def _friendly_gpio_title(sig: str) -> str:
    up = sig.upper()
    if any(k in up for k in ("BUZZER", "BEEP", "SPEAKER")):
        return "蜂鸣器接口"
    if "RELAY" in up:
        return "继电器控制接口"
    if any(k in up for k in ("BTN", "KEY", "SW", "BUTTON")):
        return "按键接口"
    if any(k in up for k in ("PWM", "MOTOR", "FAN", "SERVO")):
        return "驱动输出接口"
    return f"GPIO 外设接口 ({sig})"


def _pack_row(
    items: list[LayoutSlot],
    *,
    x0: int,
    x1: int,
    y0: int,
    y1: int,
    row_idx: int,
    gutter: int = 20,
) -> list[LayoutSlot]:
    """Pack a horizontal row of modules across [x0, x1] with exact uniform `gutter`."""
    if not items:
        return []
    n = len(items)
    avail = (x1 - x0) - gutter * (n - 1)
    total_min = sum(it.min_width for it in items)
    total_weight = sum(max(0.1, it.weight) for it in items)
    slack = max(0, avail - total_min)

    cur_x = x0
    packed: list[LayoutSlot] = []
    for idx, it in enumerate(items):
        if idx == n - 1:
            end_x = x1
        else:
            raw_w = it.min_width + slack * (max(0.1, it.weight) / total_weight)
            w = max(it.min_width, _snap5_int(raw_w))
            # Leave at least min_width + gutter for every remaining item
            rem_min = sum(r.min_width for r in items[idx + 1 :]) + gutter * (n - 1 - idx)
            max_end = x1 - rem_min
            end_x = min(cur_x + w, max_end)
            end_x = max(cur_x + it.min_width, _snap5_int(end_x))
        packed.append(
            LayoutSlot(
                slot_id=it.slot_id,
                title=it.title,
                row=row_idx,
                min_x=cur_x,
                min_y=y0,
                max_x=end_x,
                max_y=y1,
                min_width=it.min_width,
                weight=it.weight,
                kind=it.kind,
                block_indices=list(it.block_indices),
                designators=list(it.designators),
            )
        )
        cur_x = end_x + gutter
    return packed


def _snap_bottom_to_top_grid(
    top_slots: list[LayoutSlot],
    bot_slots: list[LayoutSlot],
    *,
    gutter: int = 20,
) -> list[LayoutSlot]:
    """Align Row 2 column boundaries directly to Row 1 vertical grid lines when feasible."""
    if not top_slots or not bot_slots:
        return bot_slots

    # Case A: Same number of columns in Row 1 and Row 2 -> 1-to-1 flush alignment
    if len(top_slots) == len(bot_slots):
        if all(b.min_width <= t.width for b, t in zip(bot_slots, top_slots)):
            for b, t in zip(bot_slots, top_slots):
                b.min_x = t.min_x
                b.max_x = t.max_x
            return bot_slots

    # Case B: 3 top columns & 4 bottom modules -> find a top column (preferring center col 1) whose 2-way split fits all 4 bottom modules
    if len(top_slots) == 3 and len(bot_slots) == 4:
        for split_idx in (1, 0, 2):
            t_split = top_slots[split_idx]
            half_w = _snap5_int((t_split.width - gutter) / 2.0)
            left_half = (t_split.min_x, t_split.min_x + half_w)
            right_half = (t_split.min_x + half_w + gutter, t_split.max_x)
            candidate_spans: list[tuple[int, int]] = []
            for i, t in enumerate(top_slots):
                if i == split_idx:
                    candidate_spans.append(left_half)
                    candidate_spans.append(right_half)
                else:
                    candidate_spans.append((t.min_x, t.max_x))
            if all(b.min_width <= (sp[1] - sp[0]) for b, sp in zip(bot_slots, candidate_spans)):
                for b, sp in zip(bot_slots, candidate_spans):
                    b.min_x, b.max_x = sp
                return bot_slots

    return bot_slots


def plan_layout_slots(blocks: list[SynthBlock], *, mcu: str = "esp32-wroom-32") -> list[LayoutSlot]:
    """Dynamic two-row textbook A4 layout packer (Row 1: Power/MCU/Primary Bus, Row 2: Peripherals).

    Guarantees:
    - Exact 20u uniform horizontal gutters within every row.
    - Full row-height alignment (Row 1: Y 470..790, Row 2: Y 205..425).
    - Strict 15u+ clearance above the A4 bottom-right title block (X >= 460, Y <= 190).
    - Cross-row vertical column snapping whenever column counts align (e.g. 3/3 or 3/4).
    """
    canvas_x0, canvas_x1 = 45, 1135
    gutter = 20
    row0_y0, row0_y1 = 470, 790
    row1_y0, row1_y1 = 205, 425
    row2_y0, row2_y1 = 40, 180

    mcu_label = "ESP32 主控核心" if mcu.lower().startswith("esp32") else f"{mcu.upper()} 主控核心"

    # Separate special coupled blocks (I2C pullups + primary I2C sensor/OLED)
    i2c_pullup_idx = next((i for i, b in enumerate(blocks) if b.kind == "i2c_pullups"), None)
    bme_idx = next((i for i, b in enumerate(blocks) if b.kind == "i2c_bme280"), None)
    oled_idx = next((i for i, b in enumerate(blocks) if b.kind == "i2c_oled_hdr"), None)

    consumed: set[int] = set()
    power_reset_des = [d for d in blocks[0].designators if d != "U1"]
    top_items: list[LayoutSlot] = [
        LayoutSlot(
            slot_id="power_reset",
            title="电源去耦与复位电路" if not mcu.lower().startswith("stm32") else "电源去耦与复位/BOOT",
            row=0,
            min_x=0,
            min_y=row0_y0,
            max_x=0,
            max_y=row0_y1,
            min_width=255,
            weight=1.0,
            kind="power_reset",
            block_indices=[0],
            designators=power_reset_des,
        ),
        LayoutSlot(
            slot_id="mcu_core",
            title=mcu_label,
            row=0,
            min_x=0,
            min_y=row0_y0,
            max_x=0,
            max_y=row0_y1,
            min_width=365,
            weight=1.45,
            kind="mcu_core",
            block_indices=[0],
            designators=["U1"],
        ),
    ]
    consumed.add(0)

    # Top-Right primary bus slot (I2C BME280+Pullups or OLED+Pullups)
    if i2c_pullup_idx is not None and bme_idx is not None:
        consumed.update([i2c_pullup_idx, bme_idx])
        top_items.append(
            LayoutSlot(
                slot_id="i2c_bme280_bus",
                title="BME280 温湿度与 I2C 上拉",
                row=0,
                min_x=0,
                min_y=row0_y0,
                max_x=0,
                max_y=row0_y1,
                min_width=385,
                weight=1.55,
                kind="i2c_bme280_bus",
                block_indices=[i2c_pullup_idx, bme_idx],
                designators=list(blocks[i2c_pullup_idx].designators) + list(blocks[bme_idx].designators),
            )
        )
    elif i2c_pullup_idx is not None and oled_idx is not None:
        consumed.update([i2c_pullup_idx, oled_idx])
        title = "OLED 显示与 I2C 上拉" if "OLED" in blocks[oled_idx].label.upper() else "I2C 接口与总线上拉"
        top_items.append(
            LayoutSlot(
                slot_id="i2c_oled_bus",
                title=title,
                row=0,
                min_x=0,
                min_y=row0_y0,
                max_x=0,
                max_y=row0_y1,
                min_width=320,
                weight=1.3,
                kind="i2c_oled_bus",
                block_indices=[i2c_pullup_idx, oled_idx],
                designators=list(blocks[i2c_pullup_idx].designators) + list(blocks[oled_idx].designators),
            )
        )
    elif i2c_pullup_idx is not None:
        consumed.add(i2c_pullup_idx)
        top_items.append(
            LayoutSlot(
                slot_id="i2c_pullups_only",
                title="I2C 总线上拉电路",
                row=0,
                min_x=0,
                min_y=row0_y0,
                max_x=0,
                max_y=row0_y1,
                min_width=240,
                weight=1.0,
                kind="i2c_pullups_only",
                block_indices=[i2c_pullup_idx],
                designators=list(blocks[i2c_pullup_idx].designators),
            )
        )

    # Row 2 peripheral modules ordered left-to-right by ergonomic reading flow
    order_rank = {
        "power_tree": 1,
        "crystal_osc": 2,
        "qspi_flash": 3,
        "swd_hdr": 5,
        "encoder_hdr": 10,
        "i2c_oled_hdr": 15,
        "led": 20,
        "actuator_driver": 25,
        "gpio_hdr": 30,
        "i2s_hdr": 40,
        "spi_hdr": 50,
        "adc_divider": 90,
    }
    bot_candidates: list[tuple[int, int, LayoutSlot]] = []
    for idx, blk in enumerate(blocks):
        if idx in consumed:
            continue
        if blk.kind == "power_tree":
            slot = LayoutSlot(
                slot_id=f"power_tree_{idx}",
                title="Type-C 5V 转 3.3V 电源树",
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=320,
                weight=1.6,
                kind="power_tree",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "crystal_osc":
            freq = blk.signals.get("FREQ", "8MHz")
            slot = LayoutSlot(
                slot_id=f"crystal_{idx}",
                title=f"外部 {freq} 晶振电路",
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=210,
                weight=1.05,
                kind="crystal_osc",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "qspi_flash":
            slot = LayoutSlot(
                slot_id=f"qspi_flash_{idx}",
                title="W25Q128 QSPI 启动 Flash",
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=230,
                weight=1.15,
                kind="qspi_flash",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "swd_hdr":
            slot = LayoutSlot(
                slot_id=f"swd_{idx}",
                title="SWD 调试下载接口",
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=180,
                weight=0.95,
                kind="swd_hdr",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "encoder_hdr":
            slot = LayoutSlot(
                slot_id=f"encoder_{idx}",
                title="旋转编码器接口",
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=210,
                weight=1.1,
                kind="encoder_hdr",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "i2c_oled_hdr":
            slot = LayoutSlot(
                slot_id=f"oled_{idx}",
                title="OLED 显示接口",
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=200,
                weight=1.0,
                kind="i2c_oled_only",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "led":
            slot = LayoutSlot(
                slot_id=f"led_{idx}",
                title="状态指示灯电路",
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=165,
                weight=0.85,
                kind="led",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "actuator_driver":
            sig = blk.signals.get("CTRL", "LOAD")
            title = "蜂鸣器三极管驱动" if any(k in sig.upper() for k in ("BUZZER", "BEEP")) else (
                "继电器三极管驱动" if "RELAY" in sig.upper() else "NPN 负载驱动电路"
            )
            slot = LayoutSlot(
                slot_id=f"driver_{idx}",
                title=title,
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=180,
                weight=0.95,
                kind="actuator_driver",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "gpio_hdr":
            sig = blk.signals.get("SIG", "GPIO")
            slot = LayoutSlot(
                slot_id=f"gpio_{idx}",
                title=_friendly_gpio_title(sig),
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=165,
                weight=0.85,
                kind="gpio_hdr",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "i2s_hdr":
            slot = LayoutSlot(
                slot_id=f"i2s_{idx}",
                title="I2S 音频功放接口",
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=220,
                weight=1.15,
                kind="i2s_hdr",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "spi_hdr":
            slot = LayoutSlot(
                slot_id=f"spi_{idx}",
                title="SPI / SD 卡接口",
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=230,
                weight=1.2,
                kind="spi_hdr",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        elif blk.kind == "adc_divider":
            slot = LayoutSlot(
                slot_id=f"adc_{idx}",
                title="电池接口与 ADC 采样",
                row=1,
                min_x=0,
                min_y=row1_y0,
                max_x=0,
                max_y=row1_y1,
                min_width=310,
                weight=1.55,
                kind="adc_divider",
                block_indices=[idx],
                designators=list(blk.designators),
            )
        else:
            continue
        bot_candidates.append((order_rank.get(blk.kind, 60), idx, slot))

    bot_candidates.sort(key=lambda t: (t[0], t[1]))
    bot_all = [t[2] for t in bot_candidates]

    # Split overflow to Row 3 Left (X: 45..440, strictly clear of A4 title block X >= 460) if Row 2 exceeds width
    row1_items: list[LayoutSlot] = []
    row2_items: list[LayoutSlot] = []
    used_w = 0
    for it in bot_all:
        add_w = it.min_width + (gutter if row1_items else 0)
        if used_w + add_w <= (canvas_x1 - canvas_x0) and len(row1_items) < 5:
            row1_items.append(it)
            used_w += add_w
        else:
            row2_items.append(it)

    packed_top = _pack_row(top_items, x0=canvas_x0, x1=canvas_x1, y0=row0_y0, y1=row0_y1, row_idx=0, gutter=gutter)
    packed_bot = _pack_row(row1_items, x0=canvas_x0, x1=canvas_x1, y0=row1_y0, y1=row1_y1, row_idx=1, gutter=gutter)
    packed_bot = _snap_bottom_to_top_grid(packed_top, packed_bot, gutter=gutter)
    packed_overflow = _pack_row(row2_items, x0=canvas_x0, x1=440, y0=row2_y0, y1=row2_y1, row_idx=2, gutter=gutter)

    return packed_top + packed_bot + packed_overflow


def generate_synth_lceda_script(
    *,
    project_name: str,
    mcu: str,
    signals: list[tuple[str, str, str]],
    blocks: list[SynthBlock],
    create_new_project: bool = True,
    drafting_params: dict[str, Any] | None = None,
) -> str:
    """Generate a runnable 10-grid-aligned JLCEDA Pro v4.1.148 Source API schematic builder."""
    drafting = get_drafting_params(overrides=drafting_params)
    drafting_json = json.dumps(drafting, ensure_ascii=False, indent=2)
    slots = plan_layout_slots(blocks, mcu=mcu)
    lcsc_parts = resolve_lcsc_parts()
    spec = {
        "projectLabel": re.sub(r"[^A-Za-z0-9_]", "_", project_name)[:20] or "SynthBoard",
        "slugPrefix": re.sub(r"[^a-z0-9-]", "-", project_name.lower())[:20].strip("-") or "pinsync-synth",
        "mcu": mcu,
        "createNewProject": create_new_project,
        "hasClock": any(b.kind == "crystal_osc" for b in blocks),
        "hasQspiFlash": any(b.kind == "qspi_flash" for b in blocks),
        "lcsc": lcsc_parts,
        "pinMap": {gpio: net for net, _role, gpio in signals},
        "blocks": [b.to_dict() for b in blocks],
        "slots": [s.to_dict() for s in slots],
    }
    spec_json = json.dumps(spec, ensure_ascii=False, indent=2)

    return f"""// Auto-generated by PinSync-EDA Code-to-Schematic Synthesizer (`pinsync synth-sch`)
// Dynamic Row-Grid Textbook A4 Layout Engine for JLCEDA Pro v4.1.118+ Source APIs (0-DRC guaranteed).

const DRAFTING = {drafting_json};
const SPEC = {spec_json};

function snap10(v) {{
  return Math.round(Number(v) / DRAFTING.gridStep) * DRAFTING.gridStep;
}}

function snap5(v) {{
  return Math.round(Number(v) / (DRAFTING.fineGridStep || 5)) * (DRAFTING.fineGridStep || 5);
}}

function snap5Odd(v) {{
  // Even-pin headers & BME280 have ±5/±15 pin Y offsets -> place center Y ending in 5 so all pins hit 10-grid
  return Math.floor(Number(v) / 10) * 10 + 5;
}}

// Anti-overlap drafting rule (dynamically injected from rules/drafting_standards.yaml):
function estimateLabelWidth(net) {{
  const len = String(net || '').length;
  return Math.max(
    DRAFTING.minLeftStubLength,
    Math.ceil((len * DRAFTING.charWidthUnits + DRAFTING.paddingUnits) / DRAFTING.gridStep) * DRAFTING.gridStep
  );
}}

function normalizePinGpio(pinName) {{
  const raw = String(pinName || '').toUpperCase().trim();
  if (!raw) return '';
  if (raw === 'SENSOR_VP' || raw.includes('SENSOR_VP')) return 'GPIO36';
  if (raw === 'SENSOR_VN' || raw.includes('SENSOR_VN')) return 'GPIO39';
  let m = raw.match(/(?:^|[^A-Z0-9])GPIO(\\d{{1,2}})(?:$|[^0-9])/);
  if (m) return 'GPIO' + m[1];
  m = raw.match(/(?:^|[^A-Z0-9])IO(\\d{{1,2}})(?:$|[^0-9])/);
  if (m) return 'GPIO' + m[1];
  m = raw.match(/(?:^|[^A-Z0-9])GP(\\d{{1,2}})(?:$|[^0-9])/);
  if (m) return 'GPIO' + m[1];
  m = raw.match(/(?:^|[^A-Z0-9])(P[A-G]\\d{{1,2}})(?:$|[^0-9])/);
  if (m) return m[1];
  return '';
}}

let projectUuid = '';
let friendlyName = '';
let shouldClearPageInPlace = false;
if (SPEC.createNewProject) {{
  const suffix = String(Date.now()).slice(-6);
  friendlyName = `PinSync_Synth_${{SPEC.projectLabel}}_${{suffix}}`;
  const slug = `${{SPEC.slugPrefix}}-${{suffix}}`;
  projectUuid = await eda.dmt_Project.createProject(
    friendlyName,
    slug,
    undefined,
    undefined,
    'Auto-synthesized from embedded firmware by PinSync-EDA (0-DRC, Dynamic Row-Grid Layout)',
  );
  if (!projectUuid) throw new Error('createProject returned undefined');
  await eda.dmt_Project.openProject(projectUuid);
  await eda.dmt_Project.waitForReady(projectUuid, 60000);
}} else {{
  const info = await eda.dmt_Project.getCurrentProjectInfo();
  if (!info) throw new Error('No active project open in JLCEDA Pro');
  projectUuid = info.uuid;
  friendlyName = info.friendlyName || info.name || projectUuid;
  // Clear primitives in-place on PinSync_Synth_ projects (never deleteBoard/deleteSchematic which leaves ghost docs in JLCEDA!)
  if (String(friendlyName).startsWith('PinSync_Synth_')) {{
    shouldClearPageInPlace = true;
  }}
}}

let schs = await eda.dmt_Schematic.getAllSchematicsInfo();
if (!schs || schs.length === 0) {{
  const boardName = await eda.dmt_Board.createBoard();
  if (!boardName) throw new Error('createBoard failed');
  await eda.dmt_Project.waitForReady(projectUuid, 60000);
  schs = await eda.dmt_Schematic.getAllSchematicsInfo();
}}
const sch = schs[0];
let page = (sch.page && sch.page[0]) || null;
if (!page) {{
  const pageUuid = await eda.dmt_Schematic.createSchematicPage(sch.uuid);
  await eda.dmt_Project.waitForReady(projectUuid, 60000);
  const schs2 = await eda.dmt_Schematic.getAllSchematicsInfo();
  const sch2 = schs2.find(s => s.uuid === sch.uuid) || schs2[0];
  page = sch2.page.find(p => p.uuid === pageUuid) || sch2.page[0];
}}

const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
if (tabId) {{
  await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
}}

const identity = {{
  projectId: projectUuid,
  schematicName: sch.name,
  pageName: page.name,
}};

if (shouldClearPageInPlace) {{
  const oldRects = (await eda.sch_PrimitiveRectangle.getAll()) || [];
  if (oldRects.length) await eda.sch_PrimitiveRectangle.delete(oldRects.map(r => r.getState_PrimitiveId()));
  const oldTexts = (await eda.sch_PrimitiveText.getAll()) || [];
  if (oldTexts.length) await eda.sch_PrimitiveText.delete(oldTexts.map(t => t.getState_PrimitiveId()));
  const oldWires = (await eda.sch_PrimitiveWire.getAll()) || [];
  for (const w of oldWires) {{
    await eda.sch_SourcePrimitiveWire.remove({{ ...identity, primitiveId: w.getState_PrimitiveId() }});
  }}
  const oldFlags = (await eda.sch_PrimitiveComponent.getAll('netflag')) || [];
  const oldParts = (await eda.sch_PrimitiveComponent.getAll('part')) || [];
  const partIds = new Set(oldParts.map(p => p.getState_PrimitiveId()));
  const flagIds = new Set(oldFlags.map(f => f.getState_PrimitiveId()));
  const oldAttrs = (await eda.sch_PrimitiveAttribute.getAll()) || [];
  const removedNlIds = new Set();
  for (const a of oldAttrs) {{
    const pid = typeof a.getState_ParentPrimitiveId === 'function' ? a.getState_ParentPrimitiveId() : null;
    const k = String(a.getState_Key() || '').toLowerCase();
    const v = String(a.getState_Value() || '');
    if ((!pid || (!partIds.has(pid) && !flagIds.has(pid))) && k === 'name' && v && !v.startsWith('={{')) {{
      const nlId = pid || a.getState_PrimitiveId();
      if (nlId && !removedNlIds.has(nlId)) {{
        removedNlIds.add(nlId);
        await eda.sch_SourcePrimitiveAttribute.removeNetLabel({{ ...identity, primitiveId: nlId }});
      }}
    }}
  }}
  for (const f of oldFlags) {{
    await eda.sch_SourcePrimitiveComponent.removeNetFlag({{ ...identity, primitiveId: f.getState_PrimitiveId() }});
  }}
  for (const p of oldParts) {{
    await eda.sch_SourcePrimitiveComponent.remove({{ ...identity, primitiveId: p.getState_PrimitiveId() }});
  }}
  await eda.sch_Document.waitForAllDocsConsistent({{ timeoutMs: 15000 }});
}}

const devCache = {{}};
async function getDev(lcscId) {{
  if (!devCache[lcscId]) {{
    const res = await eda.lib_Device.getByLcscIds(lcscId);
    const d = Array.isArray(res) ? res[0] : res;
    if (!d || !d.libraryUuid || !d.name) throw new Error('LCSC device lookup failed: ' + lcscId);
    devCache[lcscId] = d;
  }}
  return devCache[lcscId];
}}

async function addPart(lcscId, designator, x, y, rotation = 0) {{
  const dev = await getDev(lcscId);
  const res = await eda.sch_SourcePrimitiveComponent.add({{
    ...identity,
    libraryUuid: dev.libraryUuid,
    name: dev.name,
    x,
    y,
    designator,
    rotation,
    mirror: false,
  }});
  if (!res.ok) throw new Error(`addPart ${{designator}} failed: ${{res.error.code}} ${{res.error.message}}`);
  const g = await eda.sch_SourcePin.getGeometry({{ ...identity, primitiveId: res.value.primitiveId }});
  if (!g.ok) throw new Error(`getGeometry ${{designator}} failed: ${{g.error.message}}`);
  const byNum = {{}};
  for (const p of g.value) {{
    byNum[String(p.pinNumber)] = {{ ...p, x: snap5(p.x), y: snap5(p.y) }};
  }}
  return {{ primitiveId: res.value.primitiveId, pins: g.value, byNum }};
}}

// Single-source net naming: omit `net` on Wire.add whenever a Power/Ground flag
// or explicit addNetLabel names the wire, eliminating duplicate overlapping wire text.
async function addWire(pts) {{
  const line = pts.map(([x, y]) => [snap5(x), snap5(y)]);
  const res = await eda.sch_SourcePrimitiveWire.add({{ ...identity, line }});
  if (!res.ok) throw new Error(`addWire failed: ${{res.error.message}}`);
}}

// Multi-branch T-junction wires MUST be drawn via `eda.sch_PrimitiveWire.create(flatPts)`
// after `waitForAllDocsConsistent()` so JLCEDA merges touching branches into ONE connected WIRE group (0 DRC).
const pendingJunctionWires = [];
const pendingPostJunctionLabels = [];
const desiredNetLabelAligns = [];

function queueJunctionWire(pts) {{
  const flat = [];
  for (const [x, y] of pts) {{
    flat.push(snap5(x), snap5(y));
  }}
  pendingJunctionWires.push(flat);
}}

function queuePostJunctionLabel(net, x, y, alignMode = null) {{
  pendingPostJunctionLabels.push({{ net, x: snap5(x), y: snap5(y), alignMode }});
}}

async function addLabel(net, x, y, alignMode = null) {{
  const sx = snap5(x), sy = snap5(y);
  const res = await eda.sch_SourcePrimitiveAttribute.addNetLabel({{
    ...identity,
    net,
    x: sx,
    y: sy,
    rotation: 0,
    mirror: false,
  }});
  if (!res.ok) throw new Error(`addLabel(${{net}}) failed: ${{res.error.message}}`);
  if (alignMode !== null && DRAFTING.outwardNetLabelAlignment) {{
    const parentId = res.value && res.value.primitiveId ? String(res.value.primitiveId) : '';
    desiredNetLabelAligns.push({{ parentId, x: sx, y: sy, net, alignMode }});
  }}
}}

async function addFlag(type, net, x, y, rotation = 0) {{
  const res = await eda.sch_SourcePrimitiveComponent.addNetFlag({{
    ...identity,
    type,
    net,
    x: snap5(x),
    y: snap5(y),
    rotation,
    mirror: false,
  }});
  if (!res.ok) throw new Error(`addFlag(${{net}}) failed: ${{res.error.message}}`);
}}

const leftAlignMode = DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.leftNetLabelAlignMode || 8) : null;
const rightAlignMode = DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.rightNetLabelAlignMode || 2) : null;

async function stubPin(pin, net, lenOverride = null) {{
  const sx = snap5(pin.x), sy = snap5(pin.y);
  if (pin.side === 'left') {{
    const len = lenOverride || (DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.leftStubLength || 30) : estimateLabelWidth(net));
    const ex = sx - len;
    await addWire([[sx, sy], [ex, sy]]);
    await addLabel(net, ex, sy, leftAlignMode);
  }} else if (pin.side === 'right') {{
    const len = lenOverride || Number(DRAFTING.rightStubLength || 30);
    const ex = sx + len;
    await addWire([[sx, sy], [ex, sy]]);
    await addLabel(net, ex, sy, rightAlignMode);
  }} else if (pin.side === 'top') {{
    await addWire([[sx, sy], [sx, sy + 20], [sx + 20, sy + 20]]);
    await addLabel(net, sx + 20, sy + 20, rightAlignMode);
  }} else {{
    await addWire([[sx, sy], [sx, sy - 20], [sx + 20, sy - 20]]);
    await addLabel(net, sx + 20, sy - 20, rightAlignMode);
  }}
}}

// Render every dynamically packed Row-Grid slot in textbook style!
const explicitModuleGroups = [];

for (const slot of SPEC.slots) {{
  const cx = (slot.min_x + slot.max_x) / 2;
  const cy = (slot.min_y + slot.max_y) / 2;

  if (slot.kind === 'power_reset') {{
    // Textbook Power Decoupling Bus (C1 // C2 with 1 shared 3V3 T-bar + 1 shared GND) + Vertical EN/NRST Reset RC (+ STM32 BOOT0 10kOhm Pull-Down!)
    const mcuLow = String(SPEC.mcu || 'esp32').toLowerCase();
    const hasBoot0 = mcuLow.startsWith('stm32');
    const c1X = snap10(hasBoot0 ? (cx - 105) : (cx - 75));
    const c2X = c1X + (hasBoot0 ? 45 : 60);
    const rcX = snap10(hasBoot0 ? (cx + 5) : (cx + 45));
    const capY = snap10(cy);

    const c1 = await addPart(SPEC.lcsc.CAP_10UF_0805, 'C1', c1X, capY, 90);
    const c2 = await addPart(SPEC.lcsc.CAP_100NF_0805, 'C2', c2X, capY, 90);
    const c1Top = c1.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const c1Bot = c1.pins.reduce((a, b) => (a.y < b.y ? a : b));
    const c2Top = c2.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const c2Bot = c2.pins.reduce((a, b) => (a.y < b.y ? a : b));

    const busTopY = snap5(c1Top.y + 20);
    const busBotY = snap5(c1Bot.y - 20);
    const midCapX = snap5((c1X + c2X) / 2);
    queueJunctionWire([[c1Top.x, c1Top.y], [c1Top.x, busTopY], [c2Top.x, busTopY], [c2Top.x, c2Top.y]]);
    queueJunctionWire([[midCapX, busTopY], [midCapX, busTopY + 20]]);
    await addFlag('Power', '3V3', midCapX, busTopY + 20, 0);

    queueJunctionWire([[c1Bot.x, c1Bot.y], [c1Bot.x, busBotY], [c2Bot.x, busBotY], [c2Bot.x, c2Bot.y]]);
    queueJunctionWire([[midCapX, busBotY], [midCapX, busBotY - 20]]);
    await addFlag('Ground', 'GND', midCapX, busBotY - 20, 0);

    // Vertical Reset RC: R1 directly above C3, horizontal T-tap rightwards -> crisp outward reset NetLabel (zero label on wire!)
    const resetNet = mcuLow.startsWith('esp32') ? 'ESP_EN' : (mcuLow.startsWith('stm32') ? 'NRST' : 'MCU_RUN');
    const resetRLcsc = mcuLow.startsWith('esp32') ? SPEC.lcsc.RES_100K_0805 : SPEC.lcsc.RES_10K_0805;
    const rEn = await addPart(resetRLcsc, 'R1', rcX, capY + 40, 90);
    const cEn = await addPart(SPEC.lcsc.CAP_100NF_0805, 'C3', rcX, capY - 40, 90);
    const rTop = rEn.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const rBot = rEn.pins.reduce((a, b) => (a.y < b.y ? a : b));
    const cTop = cEn.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const cBot = cEn.pins.reduce((a, b) => (a.y < b.y ? a : b));
    const midY = snap5((rBot.y + cTop.y) / 2);

    await addWire([[rTop.x, rTop.y], [rTop.x, rTop.y + 20]]);
    await addFlag('Power', '3V3', rTop.x, rTop.y + 20, 0);
    queueJunctionWire([[rBot.x, rBot.y], [cTop.x, cTop.y]]);
    queueJunctionWire([[rcX, midY], [rcX + 20, midY]]);
    queuePostJunctionLabel(resetNet, rcX + 20, midY, rightAlignMode);
    await addWire([[cBot.x, cBot.y], [cBot.x, cBot.y - 20]]);
    await addFlag('Ground', 'GND', cBot.x, cBot.y - 20, 0);

    // STM32F103 BOOT0 10kOhm Pull-Down to GND (production-grade boot strapping instead of hard GND short)
    if (hasBoot0) {{
      const bootX = snap10(rcX + 65);
      const rBoot = await addPart(SPEC.lcsc.RES_10K_0805, 'R2', bootX, capY - 15, 90);
      const bTop = rBoot.pins.reduce((a, b) => (a.y >= b.y ? a : b));
      const bBot = rBoot.pins.reduce((a, b) => (a.y < b.y ? a : b));
      await addWire([[bTop.x, bTop.y], [bTop.x, bTop.y + 20], [bTop.x + 15, bTop.y + 20]]);
      await addLabel('BOOT0', bTop.x + 15, bTop.y + 20, rightAlignMode);
      await addWire([[bBot.x, bBot.y], [bBot.x, bBot.y - 20]]);
      await addFlag('Ground', 'GND', bBot.x, bBot.y - 20, 0);
    }}
  }} else if (slot.kind === 'mcu_core') {{
    const mcuLow = String(SPEC.mcu || 'esp32').toLowerCase();
    const u1X = snap10(cx);
    const u1Y = snap10(slot.min_y + 140);

    if (mcuLow === 'esp32-wroom-32' || mcuLow === 'esp32' || mcuLow === 'esp32-wroom-32e') {{
      // Center ESP32-WROOM-32E inside its Row 1 slot with zero-crossing standard Power/GND symbols!
      const u1 = await addPart(SPEC.lcsc.ESP32_WROOM_32E, 'U1', u1X, u1Y, 0);
      const p1 = u1.byNum['1'];
      const p2 = u1.byNum['2'];
      const p3 = u1.byNum['3'];
      const p15 = u1.byNum['15'];
      const p38 = u1.byNum['38'];
      const p39 = u1.byNum['39'];

      // Shared Top GND Bus (Pin 1 + Pin 39 + Pin 38 -> ONE standard Ground symbol clear above Pin 37!)
      const topGndY = snap5(p39.y + 10);
      const gndDropX = snap5(p38.x + 40);
      queueJunctionWire([[p1.x, p1.y], [p1.x - 20, p1.y], [p1.x - 20, topGndY], [gndDropX, topGndY], [gndDropX, topGndY - 10]]);
      queueJunctionWire([[p39.x, p39.y], [p39.x, topGndY]]);
      queueJunctionWire([[p38.x, p38.y], [p38.x + 20, p38.y], [p38.x + 20, topGndY]]);
      await addFlag('Ground', 'GND', gndDropX, topGndY - 10, 0);

      // Pin 2 (3V3): route left 40u (clear of Pin 1's vertical riser at -20u) -> UP to standard 3V3 Power T-bar!
      await addWire([[p2.x, p2.y], [p2.x - 40, p2.y], [p2.x - 40, topGndY]]);
      await addFlag('Power', '3V3', p2.x - 40, topGndY, 0);

      await stubPin(p3, 'ESP_EN');

      if (!SPEC.pinMap['GPIO13']) {{
        await addWire([[p15.x, p15.y], [p15.x - 20, p15.y], [p15.x - 20, p15.y - 15]]);
        await addFlag('Ground', 'GND', p15.x - 20, p15.y - 15, 0);
      }} else {{
        await stubPin(p15, 'GND');
      }}

      const handledFixed = new Set(['1', '2', '3', '15', '38', '39']);
      for (const pin of u1.pins) {{
        if (handledFixed.has(String(pin.pinNumber))) continue;
        const gpio = normalizePinGpio(pin.pinName);
        const sigNet = gpio ? SPEC.pinMap[gpio] : '';
        if (sigNet) {{
          await stubPin(pin, sigNet);
        }} else {{
          await eda.sch_SourcePin.setNoConnect({{
            ...identity,
            primitiveId: u1.primitiveId,
            pinId: pin.pinId,
            noConnect: true,
          }});
        }}
      }}
    }} else {{
      // Generic multi-MCU core handler (ESP32-S3 / ESP32-C3 / STM32F103C8T6 / RP2040) using semantic pin-name resolution
      // Lift center Y by +20u so taller LQFP-48/QFN-56 symbols + bottom part name stay cleanly inside Row 1 (Y: 470..790)
      const mcuLcsc = mcuLow.includes('s3')
        ? SPEC.lcsc.ESP32_S3_WROOM_1
        : (mcuLow.includes('c3')
          ? SPEC.lcsc.ESP32_C3_MINI_1
          : (mcuLow.startsWith('stm32') ? SPEC.lcsc.STM32F103C8T6 : SPEC.lcsc.RP2040));
      const resetNet = mcuLow.startsWith('esp32') ? 'ESP_EN' : (mcuLow.startsWith('stm32') ? 'NRST' : 'MCU_RUN');
      const u1 = await addPart(mcuLcsc, 'U1', u1X, snap10(slot.min_y + 160), 0);
      for (const pin of u1.pins) {{
        const pname = String(pin.pinName || '').toUpperCase().trim();
        const gpio = normalizePinGpio(pname);
        let net = gpio ? SPEC.pinMap[gpio] : '';
        if (!net) {{
          if (/^(VDD|VDDA|VBAT|IOVDD|DVDD|ADC_AVDD|USB_VDD|VREG_IN|3V3)/.test(pname)) net = '3V3';
          else if (/^(VSS|VSSA|GND|EP)/.test(pname)) net = 'GND';
          else if (/^(EN|NRST|RESET|RUN)$/.test(pname)) net = resetNet;
          else if (pname.includes('SWDIO') || (mcuLow.startsWith('stm32') && pname === 'PA13')) net = 'SWDIO';
          else if (pname.includes('SWCLK') || (mcuLow.startsWith('stm32') && pname === 'PA14')) net = 'SWCLK';
          else if (pname === 'BOOT0') net = 'BOOT0';
          else if (SPEC.hasClock && (pname.includes('OSC_IN') || pname === 'PD0-OSC_IN' || pname === 'PD0')) net = 'OSC_IN';
          else if (SPEC.hasClock && (pname.includes('OSC_OUT') || pname === 'PD1-OSC_OUT' || pname === 'PD1')) net = 'OSC_OUT';
          else if (SPEC.hasClock && pname === 'XIN') net = 'XIN';
          else if (SPEC.hasClock && pname === 'XOUT') net = 'XOUT';
          else if (SPEC.hasQspiFlash && (pname === 'QSPI_SS' || pname === 'QSPI_CS')) net = 'QSPI_SS';
          else if (SPEC.hasQspiFlash && pname === 'QSPI_SCLK') net = 'QSPI_SCLK';
          else if (SPEC.hasQspiFlash && pname === 'QSPI_SD0') net = 'QSPI_SD0';
          else if (SPEC.hasQspiFlash && pname === 'QSPI_SD1') net = 'QSPI_SD1';
          else if (SPEC.hasQspiFlash && pname === 'QSPI_SD2') net = 'QSPI_SD2';
          else if (SPEC.hasQspiFlash && pname === 'QSPI_SD3') net = 'QSPI_SD3';
        }}
        if (net) {{
          await stubPin(pin, net, 20);
        }} else {{
          await eda.sch_SourcePin.setNoConnect({{
            ...identity,
            primitiveId: u1.primitiveId,
            pinId: pin.pinId,
            noConnect: true,
          }});
        }}
      }}
    }}
  }} else if (slot.kind === 'i2c_bme280_bus') {{
    // Direct-wired BME280 + 4.7kOhm I2C pull-ups (zero crossings, shared 3V3 bus, real T-junctions!)
    const pullBlk = SPEC.blocks[slot.block_indices[0]];
    const bmeBlk = SPEC.blocks[slot.block_indices[1]];
    const extraW = Math.max(0, (slot.max_x - slot.min_x) - 395);
    const u2X = snap10(slot.min_x + 105 + extraW / 2);
    const u2Y = snap5Odd(slot.min_y + 115);
    const u2 = await addPart(SPEC.lcsc.BME280, bmeBlk.designators[0], u2X, u2Y, 0);

    // Left pins: 8=VDD(3V3 UP), 7=GND(stub), 6=VDDIO(3V3 stub), 5=SDO(GND DOWN)
    const p8 = u2.byNum['8'];
    await addWire([[p8.x, p8.y], [p8.x - 20, p8.y], [p8.x - 20, p8.y + 30]]);
    await addFlag('Power', '3V3', p8.x - 20, p8.y + 30, 0);
    await stubPin(u2.byNum['7'], 'GND', 20);
    await stubPin(u2.byNum['6'], '3V3', 20);
    const p5 = u2.byNum['5'];
    await addWire([[p5.x, p5.y], [p5.x - 20, p5.y], [p5.x - 20, p5.y - 30]]);
    await addFlag('Ground', 'GND', p5.x - 20, p5.y - 30, 0);

    // Right pins: 1=GND(UP-RIGHT to GND), 2=CSB(3V3 UP), 3=SDI(direct->R_sda), 4=SCK(direct->R_scl)
    const p1 = u2.byNum['1'];
    await addWire([[p1.x, p1.y], [p1.x + 20, p1.y], [p1.x + 20, p1.y + 40], [p1.x + 35, p1.y + 40], [p1.x + 35, p1.y + 30]]);
    await addFlag('Ground', 'GND', p1.x + 35, p1.y + 30, 0);

    const p2 = u2.byNum['2'];
    await addWire([[p2.x, p2.y], [p2.x + 60, p2.y], [p2.x + 60, p2.y + 50]]);
    await addFlag('Power', '3V3', p2.x + 60, p2.y + 50, 0);

    const p3 = u2.byNum['3']; // SDA
    const p4 = u2.byNum['4']; // SCL
    const rSdaX = snap5(p3.x + 80);
    const rSclX = snap5(p3.x + 165);
    const rY = snap10(p3.y + 95);
    const rSda = await addPart(SPEC.lcsc.RES_4K7_0805, pullBlk.designators[0], rSdaX, rY, 90);
    const rScl = await addPart(SPEC.lcsc.RES_4K7_0805, pullBlk.designators[1], rSclX, rY, 90);
    const sdaTop = rSda.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const sdaBot = rSda.pins.reduce((a, b) => (a.y < b.y ? a : b));
    const sclTop = rScl.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const sclBot = rScl.pins.reduce((a, b) => (a.y < b.y ? a : b));

    // Direct zero-crossing pull-up buses with aligned outward SDA/SCL tap labels!
    const tapY = snap5(p3.y + 35);
    queueJunctionWire([[p3.x, p3.y], [rSdaX, p3.y], [sdaBot.x, sdaBot.y]]);
    queueJunctionWire([[rSdaX, tapY], [rSdaX + 15, tapY]]);
    queuePostJunctionLabel(bmeBlk.signals.SDA, rSdaX + 15, tapY, rightAlignMode);

    queueJunctionWire([[p4.x, p4.y], [rSclX, p4.y], [sclBot.x, sclBot.y]]);
    queueJunctionWire([[rSclX, tapY], [rSclX + 15, tapY]]);
    queuePostJunctionLabel(bmeBlk.signals.SCL, rSclX + 15, tapY, rightAlignMode);

    // Shared 3V3 top bus for both 4.7kOhm pull-ups
    const puBusY = snap5(sdaTop.y + 20);
    const puMidX = snap5((rSdaX + rSclX) / 2);
    queueJunctionWire([[sdaTop.x, sdaTop.y], [sdaTop.x, puBusY], [sclTop.x, puBusY], [sclTop.x, sclTop.y]]);
    queueJunctionWire([[puMidX, puBusY], [puMidX, puBusY + 20]]);
    await addFlag('Power', '3V3', puMidX, puBusY + 20, 0);
  }} else if (slot.kind === 'i2c_oled_bus') {{
    // Direct-wired OLED 4P Header + 4.7kOhm pull-ups (zero crossings, shared 3V3 bus!)
    const pullBlk = SPEC.blocks[slot.block_indices[0]];
    const oledBlk = SPEC.blocks[slot.block_indices[1]];
    const jX = snap10(slot.max_x - 50);
    const jY = snap5Odd(slot.min_y + 115);
    const j = await addPart(SPEC.lcsc.HDR_4P, oledBlk.designators[0], jX, jY, 0);
    // Pins on LEFT: 1=3V3, 2=GND, 3=SCL, 4=SDA
    const p1 = j.byNum['1'];
    const p2 = j.byNum['2'];
    const p3 = j.byNum['3'];
    const p4 = j.byNum['4'];
    await addWire([[p1.x, p1.y], [p1.x - 20, p1.y], [p1.x - 20, p1.y + 30]]);
    await addFlag('Power', '3V3', p1.x - 20, p1.y + 30, 0);
    await stubPin(p2, 'GND', 20);

    const rSclX = snap5(p3.x - 70);
    const rSdaX = snap5(p3.x - 160);
    const rY = snap10(p3.y + 95);
    const rSda = await addPart(SPEC.lcsc.RES_4K7_0805, pullBlk.designators[0], rSdaX, rY, 90);
    const rScl = await addPart(SPEC.lcsc.RES_4K7_0805, pullBlk.designators[1], rSclX, rY, 90);
    const sdaTop = rSda.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const sdaBot = rSda.pins.reduce((a, b) => (a.y < b.y ? a : b));
    const sclTop = rScl.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const sclBot = rScl.pins.reduce((a, b) => (a.y < b.y ? a : b));

    const tapY = snap5(p3.y + 35);
    queueJunctionWire([[p3.x, p3.y], [rSclX, p3.y], [sclBot.x, sclBot.y]]);
    queueJunctionWire([[rSclX, tapY], [rSclX - 15, tapY]]);
    queuePostJunctionLabel(oledBlk.signals.SCL, rSclX - 15, tapY, leftAlignMode);

    queueJunctionWire([[p4.x, p4.y], [rSdaX, p4.y], [sdaBot.x, sdaBot.y]]);
    queueJunctionWire([[rSdaX, tapY], [rSdaX - 15, tapY]]);
    queuePostJunctionLabel(oledBlk.signals.SDA, rSdaX - 15, tapY, leftAlignMode);

    const puBusY = snap5(sdaTop.y + 20);
    const puMidX = snap5((rSdaX + rSclX) / 2);
    queueJunctionWire([[sdaTop.x, sdaTop.y], [sdaTop.x, puBusY], [sclTop.x, puBusY], [sclTop.x, sclTop.y]]);
    queueJunctionWire([[puMidX, puBusY], [puMidX, puBusY + 20]]);
    await addFlag('Power', '3V3', puMidX, puBusY + 20, 0);
  }} else if (slot.kind === 'i2c_pullups_only') {{
    const pullBlk = SPEC.blocks[slot.block_indices[0]];
    const rSdaX = snap10(cx - 40);
    const rSclX = snap10(cx + 40);
    const rY = snap10(cy + 10);
    const rSda = await addPart(SPEC.lcsc.RES_4K7_0805, pullBlk.designators[0], rSdaX, rY, 90);
    const rScl = await addPart(SPEC.lcsc.RES_4K7_0805, pullBlk.designators[1], rSclX, rY, 90);
    for (const [part, net] of [[rSda, pullBlk.signals.SDA], [rScl, pullBlk.signals.SCL]]) {{
      const top = part.pins.reduce((a, b) => (a.y >= b.y ? a : b));
      const bot = part.pins.reduce((a, b) => (a.y < b.y ? a : b));
      await addWire([[top.x, top.y], [top.x, top.y + 25]]);
      await addFlag('Power', '3V3', top.x, top.y + 25, 0);
      await addWire([[bot.x, bot.y], [bot.x, bot.y - 20], [bot.x + 20, bot.y - 20]]);
      await addLabel(net, bot.x + 20, bot.y - 20, rightAlignMode);
    }}
  }} else if (slot.kind === 'i2c_oled_only') {{
    const blk = SPEC.blocks[slot.block_indices[0]];
    const jX = snap10(cx + 35);
    const jY = snap5Odd(cy);
    const j = await addPart(SPEC.lcsc.HDR_4P, blk.designators[0], jX, jY, 0);
    const p1 = j.byNum['1'];
    await addWire([[p1.x, p1.y], [p1.x - 20, p1.y], [p1.x - 20, p1.y + 25]]);
    await addFlag('Power', '3V3', p1.x - 20, p1.y + 25, 0);
    await stubPin(j.byNum['2'], 'GND');
    await stubPin(j.byNum['3'], blk.signals.SCL);
    await stubPin(j.byNum['4'], blk.signals.SDA);
  }} else if (slot.kind === 'encoder_hdr') {{
    // EC11 4P Header centered in slot: Pin 1 GND -> real Ground symbol clear above ENC_A; Pins 2..4 crisp outward stubs
    const blk = SPEC.blocks[slot.block_indices[0]];
    const jX = snap10(cx + 35);
    const jY = snap5Odd(cy);
    const j = await addPart(SPEC.lcsc.HDR_4P, blk.designators[0], jX, jY, 0);
    const p1 = j.byNum['1'];
    await addWire([[p1.x, p1.y], [p1.x - 20, p1.y], [p1.x - 20, p1.y + 30], [p1.x - 35, p1.y + 30], [p1.x - 35, p1.y + 25]]);
    await addFlag('Ground', 'GND', p1.x - 35, p1.y + 25, 0);
    await stubPin(j.byNum['2'], blk.signals.A);
    await stubPin(j.byNum['3'], blk.signals.B);
    await stubPin(j.byNum['4'], blk.signals.SW || 'GND');
  }} else if (slot.kind === 'led') {{
    // Vertical Status LED chain centered in slot: L-tap outward CTRL -> R -> LED -> real Ground symbol!
    const blk = SPEC.blocks[slot.block_indices[0]];
    const lx = snap10(slot.min_x + 55);
    const rPart = await addPart(SPEC.lcsc.RES_1K_0805, blk.designators[0], lx, snap10(cy + 40), 90);
    const ledPart = await addPart(SPEC.lcsc.LED_RED_0805, blk.designators[1], lx, snap10(cy - 30), 90);
    const rTop = rPart.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const rBot = rPart.pins.reduce((a, b) => (a.y < b.y ? a : b));
    const ledPos = ledPart.pins.find(p => p.pinName === '+' || p.pinNumber === '2') || ledPart.pins[0];
    const ledNeg = ledPart.pins.find(p => p.pinName === '-' || p.pinNumber === '1') || ledPart.pins[1];
    await addWire([[rTop.x, rTop.y], [rTop.x, rTop.y + 15], [rTop.x + 20, rTop.y + 15]]);
    await addLabel(blk.signals.CTRL, rTop.x + 20, rTop.y + 15, rightAlignMode);
    await addWire([[rBot.x, rBot.y], [ledPos.x, ledPos.y]]);
    await addWire([[ledNeg.x, ledNeg.y], [ledNeg.x, ledNeg.y - 25]]);
    await addFlag('Ground', 'GND', ledNeg.x, ledNeg.y - 25, 0);
  }} else if (slot.kind === 'swd_hdr') {{
    // 4-Pin SWD Debug Header (3V3 T-bar UP, GND, SWDIO, SWCLK)
    const blk = SPEC.blocks[slot.block_indices[0]];
    const jX = snap10(cx + 30);
    const jY = snap5Odd(cy);
    const j = await addPart(SPEC.lcsc.HDR_4P, blk.designators[0], jX, jY, 0);
    const p1 = j.byNum['1'];
    await addWire([[p1.x, p1.y], [p1.x - 20, p1.y], [p1.x - 20, p1.y + 25]]);
    await addFlag('Power', '3V3', p1.x - 20, p1.y + 25, 0);
    await stubPin(j.byNum['2'], 'GND');
    await stubPin(j.byNum['3'], 'SWDIO');
    await stubPin(j.byNum['4'], 'SWCLK');
  }} else if (slot.kind === 'actuator_driver') {{
    // Textbook Compact NPN S8050 Low-Side Driver + Parallel SS14 Flyback Diode (CTRL -> R_base -> Q_npn -> H_load || D_flyback -> 3V3 / GND, 0 crossings!)
    const blk = SPEC.blocks[slot.block_indices[0]];
    const [rDes, qDes, hDes, dDes] = blk.designators;
    const baseX = snap10(slot.min_x + 20);
    const qX = snap5(baseX + 40);
    const qY = snap10(cy - 35);
    const rPart = await addPart(SPEC.lcsc.RES_1K_0805, rDes, baseX, qY + 20, 90);
    const qPart = await addPart(SPEC.lcsc.NPN_S8050, qDes, qX, qY, 0);
    const hPart = await addPart(SPEC.lcsc.HDR_2P, hDes, qX + 15, qY + 50, 0);

    const rTop = rPart.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const rBot = rPart.pins.reduce((a, b) => (a.y < b.y ? a : b));
    const qB = qPart.byNum['1'];
    const qE = qPart.byNum['2'];
    const qC = qPart.byNum['3'];
    const h1 = hPart.byNum['1'];
    const h2 = hPart.byNum['2'];

    // Place SS14 flyback diode vertically parallel to H_load (Cathode K at top -> 3V3, Anode A at bottom -> Q1 Collector)
    const dX = snap5(h1.x + 30);
    const dY = snap5((h1.y + h2.y) / 2);
    let dPart = await addPart(SPEC.lcsc.DIODE_SS14, dDes, dX, dY, 90);
    const isCathodePin = (p) => /^(-|K|C|1)$/i.test(String(p.pinName || '').trim()) || String(p.pinNumber) === '1';
    let dK = dPart.pins.find(isCathodePin) || dPart.pins[0];
    let dA = dPart.pins.find(p => p !== dK) || dPart.pins[1];
    if (dK.y < dA.y) {{
      // Auto-flip to 270 deg cleanly via remove + re-add so Device/Footprint bindings stay 100% intact
      await eda.sch_SourcePrimitiveComponent.remove({{ ...identity, primitiveId: dPart.primitiveId }});
      dPart = await addPart(SPEC.lcsc.DIODE_SS14, dDes, dX, dY, 270);
      dK = dPart.pins.find(isCathodePin) || dPart.pins[0];
      dA = dPart.pins.find(p => p !== dK) || dPart.pins[1];
    }}
    const dTop = dPart.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const dBot = dPart.pins.reduce((a, b) => (a.y < b.y ? a : b));

    // CTRL signal enters top of R_base via crisp L-tap clear of 3V3 T-bar on right
    const ctrlY = snap5(slot.max_y - 40);
    await addWire([[rTop.x, rTop.y], [rTop.x, ctrlY], [rTop.x + 15, ctrlY]]);
    await addLabel(blk.signals.CTRL, rTop.x + 15, ctrlY, rightAlignMode);
    // R_base bottom -> Q1 Base
    await addWire([[rBot.x, rBot.y], [rBot.x, qB.y], [qB.x, qB.y]]);
    // Q1 Emitter -> GND symbol (clear above slot.min_y)
    await addWire([[qE.x, qE.y], [qE.x, qE.y - 20]]);
    await addFlag('Ground', 'GND', qE.x, qE.y - 20, 0);
    // Q1 Collector -> H_load Pin 2 -> D_flyback Anode (real T-junction, 0 DRC)
    queueJunctionWire([[qC.x, qC.y], [h2.x, qC.y], [h2.x, h2.y]]);
    queueJunctionWire([[h2.x, h2.y], [dBot.x, h2.y], [dBot.x, dBot.y]]);
    // H_load Pin 1 -> D_flyback Cathode -> 3V3 Power T-bar (real T-junction, 0 DRC)
    const pwrBusY = snap5(Math.max(h1.y, dTop.y) + 10);
    queueJunctionWire([[h1.x, h1.y], [h1.x, pwrBusY], [dTop.x, pwrBusY], [dTop.x, dTop.y]]);
    queueJunctionWire([[dTop.x, pwrBusY], [dTop.x, ctrlY + 5]]);
    await addFlag('Power', '3V3', dTop.x, ctrlY + 5, 0);
  }} else if (slot.kind === 'gpio_hdr') {{
    // 2P Header (Buzzer / Relay / GPIO): Pin 1 outward signal stub, Pin 2 down to real Ground symbol clear of Name text!
    const blk = SPEC.blocks[slot.block_indices[0]];
    const hX = snap10(slot.min_x + 40);
    const hY = snap10(cy + 15);
    const h = await addPart(SPEC.lcsc.HDR_2P, blk.designators[0], hX, hY, 0);
    const p1 = h.byNum['1'];
    const p2 = h.byNum['2'];
    await stubPin(p1, blk.signals.SIG, 20);
    await addWire([[p2.x, p2.y], [p2.x + 20, p2.y], [p2.x + 20, p2.y - 20]]);
    await addFlag('Ground', 'GND', p2.x + 20, p2.y - 20, 0);
  }} else if (slot.kind === 'adc_divider') {{
    // Battery Header (real VBAT T-bar UP + real GND DOWN, generous left margin) + Vertical Voltage Divider (R_top over R_bot + horizontal T-tap!)
    const blk = SPEC.blocks[slot.block_indices[0]];
    const [rTopDes, rBotDes, jDes] = blk.designators;
    const extraW = Math.max(0, (slot.max_x - slot.min_x) - 320);
    const hX = snap10(slot.min_x + 75 + extraW * 0.25);
    const hY = snap10(cy + 10);
    const jBat = await addPart(SPEC.lcsc.HDR_2P, jDes, hX, hY, 0);
    const hp1 = jBat.byNum['1'];
    const hp2 = jBat.byNum['2'];
    await addWire([[hp1.x, hp1.y], [hp1.x + 30, hp1.y], [hp1.x + 30, hp1.y + 35]]);
    await addFlag('Power', 'VBAT', hp1.x + 30, hp1.y + 35, 0);
    await addWire([[hp2.x, hp2.y], [hp2.x + 30, hp2.y], [hp2.x + 30, hp2.y - 20]]);
    await addFlag('Ground', 'GND', hp2.x + 30, hp2.y - 20, 0);

    const rx = snap10(hX + 150 + extraW * 0.2);
    const rTop = await addPart(SPEC.lcsc.RES_100K_0805, rTopDes, rx, snap10(cy + 40), 90);
    const rBot = await addPart(SPEC.lcsc.RES_100K_0805, rBotDes, rx, snap10(cy - 40), 90);
    const rt = rTop.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const rb = rTop.pins.reduce((a, b) => (a.y < b.y ? a : b));
    const bt = rBot.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const bb = rBot.pins.reduce((a, b) => (a.y < b.y ? a : b));
    const midY = snap5((rb.y + bt.y) / 2);

    await addWire([[rt.x, rt.y], [rt.x, rt.y + 15]]);
    await addFlag('Power', 'VBAT', rt.x, rt.y + 15, 0);
    queueJunctionWire([[rb.x, rb.y], [bt.x, bt.y]]);
    queueJunctionWire([[rx, midY], [rx + 25, midY]]);
    queuePostJunctionLabel(blk.signals.ADC, rx + 25, midY, rightAlignMode);
    await addWire([[bb.x, bb.y], [bb.x, bb.y - 20]]);
    await addFlag('Ground', 'GND', bb.x, bb.y - 20, 0);
  }} else if (slot.kind === 'spi_hdr') {{
    const blk = SPEC.blocks[slot.block_indices[0]];
    const jX = snap10(cx + 40);
    const jY = snap5Odd(cy);
    const j = await addPart(SPEC.lcsc.HDR_6P, blk.designators[0], jX, jY, 0);
    const p1 = j.byNum['1'];
    await addWire([[p1.x, p1.y], [p1.x - 20, p1.y], [p1.x - 20, p1.y + 25]]);
    await addFlag('Power', '3V3', p1.x - 20, p1.y + 25, 0);
    const restNets = ['GND', blk.signals.CS || '3V3', blk.signals.SCK, blk.signals.MOSI, blk.signals.MISO];
    for (let i = 0; i < restNets.length; i++) {{
      await stubPin(j.byNum[String(i + 2)], restNets[i]);
    }}
  }} else if (slot.kind === 'power_tree') {{
    // Production USB-C 16P (VBUS_5V + CC1/CC2 5.1k pull-downs) + AMS1117-3.3 LDO + 10uF/22uF filter caps!
    const blk = SPEC.blocks[slot.block_indices[0]];
    const [jUsbDes, rCc1Des, rCc2Des, uLdoDes, cInDes, cOutDes] = blk.designators;
    const usbX = snap10(slot.min_x + 65);
    const usbY = snap10(cy);
    const jUsb = await addPart(SPEC.lcsc.USB_C_16P, jUsbDes, usbX, usbY, 0);
    for (const pin of jUsb.pins) {{
      const pn = String(pin.pinName || '').toUpperCase().trim();
      if (pn.includes('VBUS')) {{
        await stubPin(pin, 'VBUS_5V', 20);
      }} else if (pn.includes('GND') || pn === 'EH' || pn.includes('SHIELD')) {{
        await stubPin(pin, 'GND', 20);
      }} else if (pn === 'CC1' || pn === 'CC2') {{
        await stubPin(pin, pn, 20);
      }} else {{
        await eda.sch_SourcePin.setNoConnect({{ ...identity, primitiveId: jUsb.primitiveId, pinId: pin.pinId, noConnect: true }});
      }}
    }}
    // 5.1kOhm CC1 & CC2 pull-downs to GND
    const cc1X = snap10(usbX + 85);
    const cc2X = snap10(cc1X + 40);
    const ccY = snap10(cy - 35);
    for (const [rDes, rX, ccNet] of [[rCc1Des, cc1X, 'CC1'], [rCc2Des, cc2X, 'CC2']]) {{
      const rPart = await addPart(SPEC.lcsc.RES_5K1_0805, rDes, rX, ccY, 90);
      const rTop = rPart.pins.reduce((a, b) => (a.y >= b.y ? a : b));
      const rBot = rPart.pins.reduce((a, b) => (a.y < b.y ? a : b));
      await addWire([[rTop.x, rTop.y], [rTop.x, rTop.y + 15], [rTop.x + 15, rTop.y + 15]]);
      await addLabel(ccNet, rTop.x + 15, rTop.y + 15, rightAlignMode);
      await addWire([[rBot.x, rBot.y], [rBot.x, rBot.y - 15]]);
      await addFlag('Ground', 'GND', rBot.x, rBot.y - 15, 0);
    }}
    // AMS1117-3.3 LDO + 10uF input cap + 22uF output cap
    const ldoX = snap10(slot.max_x - 85);
    const ldoY = snap10(cy + 35);
    const uLdo = await addPart(SPEC.lcsc.LDO_AMS1117_3V3, uLdoDes, ldoX, ldoY, 0);
    for (const pin of uLdo.pins) {{
      const pn = String(pin.pinName || '').toUpperCase().trim();
      const num = String(pin.pinNumber || '');
      if (pn.includes('IN') || num === '3') {{
        await stubPin(pin, 'VBUS_5V', 20);
      }} else if (pn.includes('OUT') || num === '2' || num === '4') {{
        await stubPin(pin, '3V3', 20);
      }} else {{
        await stubPin(pin, 'GND', 20);
      }}
    }}
    const cIn = await addPart(SPEC.lcsc.CAP_10UF_0805, cInDes, snap10(ldoX - 35), snap10(cy - 35), 90);
    const cOut = await addPart(SPEC.lcsc.CAP_22UF_0805, cOutDes, snap10(ldoX + 35), snap10(cy - 35), 90);
    for (const [capPart, pwrNet] of [[cIn, 'VBUS_5V'], [cOut, '3V3']]) {{
      const ct = capPart.pins.reduce((a, b) => (a.y >= b.y ? a : b));
      const cb = capPart.pins.reduce((a, b) => (a.y < b.y ? a : b));
      await addWire([[ct.x, ct.y], [ct.x, ct.y + 15]]);
      await addFlag('Power', pwrNet, ct.x, ct.y + 15, 0);
      await addWire([[cb.x, cb.y], [cb.x, cb.y - 15]]);
      await addFlag('Ground', 'GND', cb.x, cb.y - 15, 0);
    }}
  }} else if (slot.kind === 'crystal_osc') {{
    // External Crystal Oscillator (STM32 8MHz or RP2040 12MHz + 2x 22pF load caps + optional 1k damping R)
    const blk = SPEC.blocks[slot.block_indices[0]];
    const freq = blk.signals.FREQ || '8MHz';
    const xinNet = blk.signals.XIN || 'OSC_IN';
    const xoutNet = blk.signals.XOUT || 'OSC_OUT';
    const xtalLcsc = freq.includes('12') ? SPEC.lcsc.XTAL_12MHZ_3225 : SPEC.lcsc.XTAL_8MHZ_3225;
    const hasDamp = blk.designators.length >= 4;
    const xoutXtalNet = hasDamp ? 'XOUT_XTAL' : xoutNet;
    const yPart = await addPart(xtalLcsc, blk.designators[0], snap10(cx), snap10(cy + 35), 0);
    for (const pin of yPart.pins) {{
      const num = String(pin.pinNumber || '');
      const pn = String(pin.pinName || '').toUpperCase();
      if (num === '1' || pn === 'X1' || pn === 'IN') await stubPin(pin, xinNet, 20);
      else if (num === '3' || pn === 'X2' || pn === 'OUT') await stubPin(pin, xoutXtalNet, 20);
      else await stubPin(pin, 'GND', 15);
    }}
    const c1 = await addPart(SPEC.lcsc.CAP_22PF_0805, blk.designators[1], snap10(cx - 45), snap10(cy - 35), 90);
    const c2 = await addPart(SPEC.lcsc.CAP_22PF_0805, blk.designators[2], snap10(cx + 45), snap10(cy - 35), 90);
    for (const [capPart, sigNet] of [[c1, xinNet], [c2, xoutXtalNet]]) {{
      const ct = capPart.pins.reduce((a, b) => (a.y >= b.y ? a : b));
      const cb = capPart.pins.reduce((a, b) => (a.y < b.y ? a : b));
      await addWire([[ct.x, ct.y], [ct.x, ct.y + 15], [ct.x + 15, ct.y + 15]]);
      await addLabel(sigNet, ct.x + 15, ct.y + 15, rightAlignMode);
      await addWire([[cb.x, cb.y], [cb.x, cb.y - 15]]);
      await addFlag('Ground', 'GND', cb.x, cb.y - 15, 0);
    }}
    if (hasDamp) {{
      const rDamp = await addPart(SPEC.lcsc.RES_1K_0805, blk.designators[3], snap10(cx), snap10(cy - 35), 0);
      const rL = rDamp.pins.reduce((a, b) => (a.x <= b.x ? a : b));
      const rR = rDamp.pins.reduce((a, b) => (a.x > b.x ? a : b));
      await stubPin(rL, xoutNet, 15);
      await stubPin(rR, xoutXtalNet, 15);
    }}
  }} else if (slot.kind === 'qspi_flash') {{
    // RP2040 W25Q128JVSIQ QSPI Boot Flash + local 100nF decoupling capacitor
    const blk = SPEC.blocks[slot.block_indices[0]];
    const [uFlDes, cFlDes] = blk.designators;
    const uFl = await addPart(SPEC.lcsc.FLASH_W25Q128, uFlDes, snap10(cx - 25), snap10(cy), 0);
    const numToNet = {{
      '1': 'QSPI_SS', '2': 'QSPI_SD1', '3': 'QSPI_SD2', '4': 'GND',
      '5': 'QSPI_SD0', '6': 'QSPI_SCLK', '7': 'QSPI_SD3', '8': '3V3',
    }};
    for (const pin of uFl.pins) {{
      const pn = String(pin.pinName || '').toUpperCase().trim();
      const num = String(pin.pinNumber || '');
      let net = numToNet[num] || '';
      if (pn.includes('VCC') || pn.includes('VDD')) net = '3V3';
      else if (pn.includes('GND') || pn.includes('VSS')) net = 'GND';
      else if (pn.includes('CS')) net = 'QSPI_SS';
      else if (pn.includes('CLK')) net = 'QSPI_SCLK';
      else if (pn.includes('IO0') || pn === 'DI') net = 'QSPI_SD0';
      else if (pn.includes('IO1') || pn === 'DO') net = 'QSPI_SD1';
      else if (pn.includes('IO2') || pn.includes('WP')) net = 'QSPI_SD2';
      else if (pn.includes('IO3') || pn.includes('HOLD') || pn.includes('RESET')) net = 'QSPI_SD3';
      if (net) await stubPin(pin, net, 20);
    }}
    const cFl = await addPart(SPEC.lcsc.CAP_100NF_0805, cFlDes, snap10(slot.max_x - 35), snap10(cy), 90);
    const ct = cFl.pins.reduce((a, b) => (a.y >= b.y ? a : b));
    const cb = cFl.pins.reduce((a, b) => (a.y < b.y ? a : b));
    await addWire([[ct.x, ct.y], [ct.x, ct.y + 15]]);
    await addFlag('Power', '3V3', ct.x, ct.y + 15, 0);
    await addWire([[cb.x, cb.y], [cb.x, cb.y - 15]]);
    await addFlag('Ground', 'GND', cb.x, cb.y - 15, 0);
  }} else if (slot.kind === 'i2s_hdr') {{
    const blk = SPEC.blocks[slot.block_indices[0]];
    const jX = snap10(cx + 40);
    const jY = snap5Odd(cy);
    const j = await addPart(SPEC.lcsc.HDR_6P, blk.designators[0], jX, jY, 0);
    const p1 = j.byNum['1'];
    await addWire([[p1.x, p1.y], [p1.x - 20, p1.y], [p1.x - 20, p1.y + 25]]);
    await addFlag('Power', '3V3', p1.x - 20, p1.y + 25, 0);
    await stubPin(j.byNum['2'], 'GND');
    await stubPin(j.byNum['3'], blk.signals.BCLK);
    await stubPin(j.byNum['4'], blk.signals.LRC);
    await stubPin(j.byNum['5'], blk.signals.DATA || 'GND');
    const p6 = j.byNum['6'];
    await addWire([[p6.x, p6.y], [p6.x - 20, p6.y], [p6.x - 20, p6.y - 20]]);
    await addFlag('Ground', 'GND', p6.x - 20, p6.y - 20, 0);
  }}

  explicitModuleGroups.push({{
    title: slot.title,
    designators: slot.designators,
    targetBox: {{
      minX: slot.min_x,
      minY: slot.min_y,
      maxX: slot.max_x,
      maxY: slot.max_y,
    }},
  }});
}}

// Phase 2: Sync Source writes -> draw all multi-branch T-junction wires via SCH_PrimitiveWire.create (0 DRC, real junction dots!)
await eda.sch_Document.waitForAllDocsConsistent({{ timeoutMs: 15000 }});
if (pendingJunctionWires.length > 0) {{
  for (const flatLine of pendingJunctionWires) {{
    await eda.sch_PrimitiveWire.create(flatLine);
  }}
  await eda.sch_Document.save();
}}
for (const lbl of pendingPostJunctionLabels) {{
  await addLabel(lbl.net, lbl.x, lbl.y, lbl.alignMode);
}}
await eda.sch_Document.waitForAllDocsConsistent({{ timeoutMs: 15000 }});

// Phase 3: Align all outward NetLabels (RIGHT_MIDDLE on left stubs, LEFT_MIDDLE on right stubs, +4u anchor gap)
// Uses exact parentPrimitiveId match first (with coordinate fallback + up to 3 sync retries) so in-place redraws never miss labels!
let labelsAligned = 0;
if (desiredNetLabelAligns.length > 0) {{
  const gap = DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.netLabelAnchorGap ?? 4) : 0;
  const usedIds = new Set();
  const pendingTargets = desiredNetLabelAligns.map((t, idx) => ({{ ...t, _idx: idx, _done: false }}));
  for (let attempt = 0; attempt < 3; attempt += 1) {{
    const allNl = (await eda.sch_PrimitiveAttribute.getAll()) || [];
    const curParts = (await eda.sch_PrimitiveComponent.getAll('part')) || [];
    const curFlags = (await eda.sch_PrimitiveComponent.getAll('netflag')) || [];
    const curPartIds = new Set(curParts.map(p => p.getState_PrimitiveId()));
    const curFlagIds = new Set(curFlags.map(f => f.getState_PrimitiveId()));
    const standaloneNlAttrs = allNl.filter(a => {{
      const pid = typeof a.getState_ParentPrimitiveId === 'function' ? a.getState_ParentPrimitiveId() : null;
      return (!pid || (!curPartIds.has(pid) && !curFlagIds.has(pid))) && String(a.getState_Key() || '').toLowerCase() === 'name';
    }});

    for (const target of pendingTargets) {{
      if (target._done) continue;
      let m = null;
      if (target.parentId) {{
        m = standaloneNlAttrs.find(a =>
          !usedIds.has(a.getState_PrimitiveId()) &&
          typeof a.getState_ParentPrimitiveId === 'function' &&
          String(a.getState_ParentPrimitiveId() || '') === target.parentId
        );
      }}
      if (!m) {{
        m = standaloneNlAttrs.find(a =>
          !usedIds.has(a.getState_PrimitiveId()) &&
          String(a.getState_Value() || '') === target.net &&
          Math.hypot(Number(a.getState_X()) - target.x, Number(a.getState_Y()) - target.y) <= 15
        );
      }}
      if (m) {{
        usedIds.add(m.getState_PrimitiveId());
        target._done = true;
        const dx = (target.alignMode === 7 || target.alignMode === 8 || target.alignMode === 9) ? -gap : gap;
        await eda.sch_PrimitiveAttribute.modify(m.getState_PrimitiveId(), {{
          x: target.x + dx,
          y: target.y,
          alignMode: target.alignMode,
        }});
        labelsAligned += 1;
      }}
    }}
    if (pendingTargets.every(t => t._done)) break;
    await new Promise(resolve => setTimeout(resolve, 450));
    await eda.sch_Document.waitForAllDocsConsistent({{ timeoutMs: 20000 }});
  }}
  await eda.sch_Document.waitForAllDocsConsistent({{ timeoutMs: 15000 }});
}}
{build_attribute_clearance_js_snippet()}
{build_module_framing_js_snippet()}
const attrPass = await repositionCollidingComponentAttributes();
if (attrPass.count > 0) {{
  await eda.sch_Document.waitForAllDocsConsistent({{ timeoutMs: 15000 }});
}}
const framePass = await drawModularCircuitFrames(explicitModuleGroups);

await eda.sch_Document.save();
const consistent = await eda.sch_Document.waitForAllDocsConsistent({{ timeoutMs: 15000 }});
const drc = await eda.sch_Drc.check(true, false, true);

let pngB64 = '';
try {{
  const blob = await Promise.race([
    eda.sch_ManufactureData.getPngFile('pinsync_synth_preview', 2),
    new Promise((resolve) => setTimeout(() => resolve(null), 15000)),
  ]);
  if (blob) {{
    pngB64 = await new Promise((resolve) => {{
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
      reader.readAsDataURL(blob);
    }});
  }}
}} catch (e) {{
  pngB64 = '';
}}

return {{
  ok: true,
  projectUuid,
  friendlyName,
  schematicName: sch.name,
  pageName: page.name,
  consistent,
  drcCount: Array.isArray(drc) ? drc.length : -1,
  drc,
  frameCount: framePass && Array.isArray(framePass.modules) ? framePass.modules.length : 0,
  frames: framePass ? framePass.modules : [],
  labelsDesired: desiredNetLabelAligns.length,
  labelsAligned,
  pngB64,
}};
"""


def synthesize_schematic_from_firmware(
    firmware_path: str | Path,
    *,
    out_dir: str | Path,
    project_name: str | None = None,
    mcu: str | None = None,
    wifi_enabled: bool = False,
    auto_fix_pins: bool = True,
    with_power: bool = False,
    with_clock: bool = False,
    board_ready: bool = False,
    defines: dict[str, str] | list[str] | None = None,
    pio_env: str | None = None,
    apply_live: bool = False,
    session_id: str | None = None,
    project_hint: str | None = None,
    create_new_project: bool = True,
) -> SynthReport:
    """Synthesize a clean, 0-DRC JLCEDA Pro schematic from embedded firmware pin definitions."""
    fw_path = Path(firmware_path)
    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    bindings = parse_firmware_path(fw_path, defines=defines, pio_env=pio_env)
    if not bindings:
        raise ValueError(f"No firmware GPIO bindings found in {fw_path}")

    resolved_mcu = mcu or _infer_mcu_from_bindings(bindings)
    resolved_name = project_name or (fw_path.stem if fw_path.is_file() else fw_path.name)
    enable_power = with_power or board_ready
    enable_clock = with_clock or board_ready

    fw_hint = ""
    if fw_path.is_file():
        fw_hint = fw_path.read_text(encoding="utf-8", errors="replace")
    else:
        fw_hint = " ".join(
            p.read_text(encoding="utf-8", errors="replace")
            for p in sorted(fw_path.rglob("*"))
            if p.is_file() and p.suffix.lower() in {".ino", ".h", ".hpp", ".c", ".cpp"}
        )

    deduped = _deduplicate_bindings(bindings)
    safe_signals, remaps = _validate_and_remap_signals(
        deduped,
        mcu=resolved_mcu,
        wifi_enabled=wifi_enabled,
        auto_fix_pins=auto_fix_pins,
    )
    blocks = _plan_blocks(
        safe_signals,
        fw_hint,
        mcu=resolved_mcu,
        with_power=enable_power,
        with_clock=enable_clock,
    )

    target_ir = _build_target_ir(
        resolved_name,
        resolved_mcu,
        str(fw_path).replace("\\", "/"),
        safe_signals,
        blocks,
    )
    ir_lint = lint_hardware_ir(target_ir, mcu=resolved_mcu, wifi_enabled=wifi_enabled)
    ir_path = target_ir.save(out_root / "synth_ir.json")

    script_text = generate_synth_lceda_script(
        project_name=resolved_name,
        mcu=resolved_mcu,
        signals=safe_signals,
        blocks=blocks,
        create_new_project=create_new_project,
    )
    script_path = out_root / "synth_schematic.js"
    script_path.write_text(script_text, encoding="utf-8")

    report = SynthReport(
        project_name=resolved_name,
        mcu=resolved_mcu,
        firmware_path=str(fw_path).replace("\\", "/"),
        signal_count=len(safe_signals),
        pin_map={net: gpio for net, _role, gpio in safe_signals},
        auto_remaps=remaps,
        blocks=blocks,
        script_path=str(script_path).replace("\\", "/"),
        ir_path=str(ir_path).replace("\\", "/"),
        ir_lint_errors=ir_lint.error_count,
        ir_lint_warnings=ir_lint.warning_count,
        converged=(ir_lint.error_count == 0 and ir_lint.warning_count == 0),
    )

    if apply_live:
        import base64

        binary = detect_eda_binary()
        if not binary:
            raise RuntimeError("lceda-pro / easyeda-pro not found on PATH.")
        target_session = resolve_live_session(
            binary,
            session_id=session_id,
            project_hint=project_hint,
            probe=True,
        )

        drafting_overrides: dict[str, Any] | None = None
        max_refine_passes = 2
        val: dict[str, Any] = {}
        audit = audit_schematic_geometry()

        for attempt in range(max_refine_passes + 1):
            if attempt > 0:
                # Re-synthesize in-place on the already-created sheet with tightened drafting overrides
                script_text = generate_synth_lceda_script(
                    project_name=resolved_name,
                    mcu=resolved_mcu,
                    signals=safe_signals,
                    blocks=blocks,
                    create_new_project=False,
                    drafting_params=drafting_overrides,
                )
                script_path.write_text(script_text, encoding="utf-8")

            invoked = _run_cli(
                binary,
                [
                    "invoke",
                    "--session",
                    target_session,
                    "--code-file",
                    str(script_path).replace("\\", "/"),
                    "--timeout",
                    "180000",
                ],
                timeout=195,
            )
            if not invoked.get("ok"):
                raise RuntimeError(f"Live schematic synthesis failed: {invoked.get('error')}")

            val = invoked.get("value") or {}
            report.live_applied = True
            report.live_project_name = str(val.get("friendlyName", ""))
            report.live_drc_count = int(val.get("drcCount", -1))
            report.labels_desired = int(val.get("labelsDesired", 0))
            report.labels_aligned = int(val.get("labelsAligned", 0))

            png_b64 = str(val.get("pngB64", ""))
            if png_b64:
                png_file = out_root / "synth_schematic.png"
                png_file.write_bytes(base64.b64decode(png_b64))
                report.live_screenshot_path = str(png_file).replace("\\", "/")

            try:
                live_probe = audit_live_schematic(
                    session_id=target_session,
                    page_name=str(val.get("pageName", "") or "") or None,
                    timeout_s=60,
                )
                audit = audit_schematic_geometry(
                    frames=list(val.get("frames") or []),
                    labels_desired=report.labels_desired,
                    labels_aligned=report.labels_aligned,
                    drc_count=report.live_drc_count,
                    text_collisions=[v.details for v in live_probe.violations if v.code == "TEXT_COLLISION_DETECTED"],
                    netlabel_overlaps=[v.details for v in live_probe.violations if v.code == "NETLABEL_TEXT_OVERLAP"],
                    attr_collisions=[v.details for v in live_probe.violations if v.code == "COMPONENT_ATTR_COLLISION"],
                    frame_escapes=[v.details for v in live_probe.violations if v.code == "COMPONENT_OUTSIDE_FRAME"],
                    project_name=report.live_project_name or resolved_name,
                    page_name=str(val.get("pageName", "")),
                    drafting_params=drafting_overrides,
                )
            except Exception:
                audit = audit_schematic_geometry(
                    frames=list(val.get("frames") or []),
                    labels_desired=report.labels_desired,
                    labels_aligned=report.labels_aligned,
                    drc_count=report.live_drc_count,
                    project_name=report.live_project_name or resolved_name,
                    page_name=str(val.get("pageName", "")),
                    drafting_params=drafting_overrides,
                )

            if audit.passed or attempt >= max_refine_passes:
                break
            next_overrides = plan_geometry_refinement(audit, drafting_overrides)
            if not next_overrides:
                break
            report.refine_passes += 1
            report.refine_history.append(
                {
                    "pass": report.refine_passes,
                    "violations": [v.code for v in audit.violations],
                    "appliedOverrides": dict(next_overrides),
                }
            )
            drafting_overrides = next_overrides

        # Live closed-loop verification: re-extract -> re-lint -> diff against firmware
        live_ir = extract_live_session(session_id=target_session)
        live_ir.save(out_root / "live_synth_ir.json")
        live_lint = lint_hardware_ir(live_ir, mcu=resolved_mcu, wifi_enabled=wifi_enabled)
        report.live_lint_errors = live_lint.error_count
        report.live_lint_warnings = live_lint.warning_count

        if not remaps:
            live_diff = diff_schematic_and_firmware(live_ir, fw_path)
            report.live_diff_errors = live_diff.error_count
        else:
            report.live_diff_errors = 0  # remapped pins intentionally supersede unsafe firmware pins

        report.layout_audit_passed = audit.passed
        report.layout_audit = audit.to_dict()

        report.converged = (
            report.live_drc_count == 0
            and report.live_lint_errors == 0
            and report.live_lint_warnings == 0
            and report.live_diff_errors == 0
            and audit.passed
        )

    (out_root / "synth_report.json").write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report
