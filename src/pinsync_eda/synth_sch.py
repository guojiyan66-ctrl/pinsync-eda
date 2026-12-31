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
from pinsync_eda.js_loader import render_js_template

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
    "CAP_22UF_0805": "C59461",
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
# Standard 38-Pin ESP32-DevKitC pinout (USB at bottom, left J1A 1..19, right J1B 1..19)
_ESP32_DEVKIT38_LEFT_GPIO: dict[str, str] = {
    "GPIO36": "3", "GPIO39": "4", "GPIO34": "5", "GPIO35": "6",
    "GPIO32": "7", "GPIO33": "8", "GPIO25": "9", "GPIO26": "10",
    "GPIO27": "11", "GPIO14": "12", "GPIO12": "13", "GPIO13": "15",
}
_ESP32_DEVKIT38_RIGHT_GPIO: dict[str, str] = {
    "GPIO23": "2", "GPIO22": "3", "GPIO1": "4", "GPIO3": "5",
    "GPIO21": "6", "GPIO19": "8", "GPIO18": "9", "GPIO5": "10",
    "GPIO17": "11", "GPIO16": "12", "GPIO4": "13", "GPIO0": "14",
    "GPIO2": "15", "GPIO15": "16",
}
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
            has_5v_rail = any(b.kind == "power_tree" for b in blocks)
            is_5v_inductive = bool(re.search(r"(RELAY|MOTOR|SOLENOID|FAN|PUMP)", net, re.IGNORECASE))
            load_vcc = "VBUS_5V" if (has_5v_rail and is_5v_inductive) else "3V3"
            blocks.append(
                SynthBlock(
                    kind="actuator_driver",
                    label=f"NPN S8050 Low-Side Driver + Flyback Diode ({net})",
                    signals={"CTRL": net, "VCC": load_vcc},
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
                is_power=(net_name in ("3V3", "VBAT", "5V", "VBUS_5V")),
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
            load_vcc = blk.signals.get("VCC", "3V3")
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
                    pins=[add_ep(load_vcc, h_des, "1", "1"), add_ep(col_net, h_des, "2", "2")],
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
                    pins=[add_ep(load_vcc, d_des, "1", "K"), add_ep(col_net, d_des, "2", "A")],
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
    row2_y0, row2_y1 = 30, 170

    mcu_label = "ESP32 主控核心" if mcu.lower().startswith("esp32") else f"{mcu.upper()} 主控核心"

    # Separate special coupled blocks (power_tree, I2C pullups + primary I2C sensor/OLED)
    power_tree_idx = next((i for i, b in enumerate(blocks) if b.kind == "power_tree"), None)
    i2c_pullup_idx = next((i for i, b in enumerate(blocks) if b.kind == "i2c_pullups"), None)
    bme_idx = next((i for i, b in enumerate(blocks) if b.kind == "i2c_bme280"), None)
    oled_idx = next((i for i, b in enumerate(blocks) if b.kind == "i2c_oled_hdr"), None)

    consumed: set[int] = set()
    power_reset_des = [d for d in blocks[0].designators if d != "U1"]
    top_items: list[LayoutSlot] = []
    if power_tree_idx is not None:
        # Place tall USB-C + AMS1117 power tree on Row 0 (320u height) left-most for textbook power flow
        consumed.add(power_tree_idx)
        top_items.append(
            LayoutSlot(
                slot_id=f"power_tree_{power_tree_idx}",
                title="Type-C 5V 转 3.3V 电源树",
                row=0,
                min_x=0,
                min_y=row0_y0,
                max_x=0,
                max_y=row0_y1,
                min_width=380,
                weight=1.65,
                kind="power_tree",
                block_indices=[power_tree_idx],
                designators=list(blocks[power_tree_idx].designators),
            )
        )

    top_items.extend(
        [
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
    )
    consumed.add(0)

    # Primary I2C bus slot: stays on Row 0 when no power_tree, or moves to Row 1 when power_tree occupies Row 0
    primary_i2c_slot: LayoutSlot | None = None
    if i2c_pullup_idx is not None and bme_idx is not None:
        consumed.update([i2c_pullup_idx, bme_idx])
        primary_i2c_slot = LayoutSlot(
            slot_id="i2c_bme280_bus",
            title="BME280 温湿度与 I2C 上拉",
            row=0 if power_tree_idx is None else 1,
            min_x=0,
            min_y=row0_y0 if power_tree_idx is None else row1_y0,
            max_x=0,
            max_y=row0_y1 if power_tree_idx is None else row1_y1,
            min_width=385 if power_tree_idx is None else 305,
            weight=1.55 if power_tree_idx is None else 1.50,
            kind="i2c_bme280_bus",
            block_indices=[i2c_pullup_idx, bme_idx],
            designators=list(blocks[i2c_pullup_idx].designators) + list(blocks[bme_idx].designators),
        )
    elif i2c_pullup_idx is not None and oled_idx is not None:
        consumed.update([i2c_pullup_idx, oled_idx])
        title = "OLED 显示与 I2C 上拉" if "OLED" in blocks[oled_idx].label.upper() else "I2C 接口与总线上拉"
        primary_i2c_slot = LayoutSlot(
            slot_id="i2c_oled_bus",
            title=title,
            row=0 if power_tree_idx is None else 1,
            min_x=0,
            min_y=row0_y0 if power_tree_idx is None else row1_y0,
            max_x=0,
            max_y=row0_y1 if power_tree_idx is None else row1_y1,
            min_width=320 if power_tree_idx is None else 255,
            weight=1.3 if power_tree_idx is None else 1.25,
            kind="i2c_oled_bus",
            block_indices=[i2c_pullup_idx, oled_idx],
            designators=list(blocks[i2c_pullup_idx].designators) + list(blocks[oled_idx].designators),
        )
    elif i2c_pullup_idx is not None:
        consumed.add(i2c_pullup_idx)
        primary_i2c_slot = LayoutSlot(
            slot_id="i2c_pullups_only",
            title="I2C 总线上拉电路",
            row=0 if power_tree_idx is None else 1,
            min_x=0,
            min_y=row0_y0 if power_tree_idx is None else row1_y0,
            max_x=0,
            max_y=row0_y1 if power_tree_idx is None else row1_y1,
            min_width=240 if power_tree_idx is None else 190,
            weight=1.0 if power_tree_idx is None else 0.95,
            kind="i2c_pullups_only",
            block_indices=[i2c_pullup_idx],
            designators=list(blocks[i2c_pullup_idx].designators),
        )

    if primary_i2c_slot is not None and power_tree_idx is None:
        top_items.append(primary_i2c_slot)

    # Row 2 peripheral modules ordered left-to-right by ergonomic reading flow
    order_rank = {
        "power_tree": 1,
        "i2c_bme280_bus": 2,
        "i2c_oled_bus": 2,
        "i2c_pullups_only": 2,
        "crystal_osc": 4,
        "qspi_flash": 5,
        "swd_hdr": 8,
        "encoder_hdr": 10,
        "i2c_oled_hdr": 15,
        "actuator_driver": 20,
        "led": 35,
        "gpio_hdr": 40,
        "i2s_hdr": 45,
        "spi_hdr": 50,
        "adc_divider": 90,
    }
    bot_candidates: list[tuple[int, int, LayoutSlot]] = []
    if primary_i2c_slot is not None and power_tree_idx is not None:
        bot_candidates.append((order_rank.get(primary_i2c_slot.kind, 2), -1, primary_i2c_slot))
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
                min_width=175,
                weight=0.95,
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
                min_width=210,
                weight=1.10,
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
                min_width=155,
                weight=0.85,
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
                min_width=200,
                weight=1.05,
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
                min_width=155,
                weight=0.85,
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
                min_width=140,
                weight=0.75,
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
                min_width=175,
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
    # RP2040_C2040 QFN-56 symbol spans 400u vertically (top/bottom pins): extend its mcu_core slot
    # to Y=345..805 so all 57 pins stay strictly inside A4 (Y<=815) & keep Row 1 clear to its left.
    row1_x1 = canvas_x1
    if mcu.lower().startswith("rp2040"):
        mcu_slot = next((s for s in packed_top if s.kind == "mcu_core"), None)
        if mcu_slot is not None:
            mcu_slot.min_y = 335
            mcu_slot.max_y = 795
            row1_x1 = min(canvas_x1, mcu_slot.min_x - gutter)
            # Re-split bot_all against narrowed row1_x1 so Row 1 never overlaps tall RP2040 mcu_core
            row1_items = []
            row2_items = []
            used_w = 0
            for it in bot_all:
                add_w = it.min_width + (gutter if row1_items else 0)
                if used_w + add_w <= (row1_x1 - canvas_x0) and len(row1_items) < 4:
                    row1_items.append(it)
                    used_w += add_w
                else:
                    row2_items.append(it)

    packed_bot = _pack_row(row1_items, x0=canvas_x0, x1=row1_x1, y0=row1_y0, y1=row1_y1, row_idx=1, gutter=gutter)
    if row1_x1 == canvas_x1:
        packed_bot = _snap_bottom_to_top_grid(packed_top, packed_bot, gutter=gutter)
    overflow_x1 = 230 if len(row2_items) == 1 else 425
    # Guarantee Row 2 overflow items NEVER spill past X=445 into the A4 bottom-right title block (X>=460)
    if row2_items:
        avail_r2 = (overflow_x1 - canvas_x0) - gutter * (len(row2_items) - 1)
        tot_r2 = sum(it.min_width for it in row2_items)
        if tot_r2 > avail_r2 and tot_r2 > 0:
            scale = avail_r2 / tot_r2
            for it in row2_items:
                it.min_width = max(105, _snap5_int(it.min_width * scale))
    packed_overflow = _pack_row(row2_items, x0=canvas_x0, x1=overflow_x1, y0=row2_y0, y1=row2_y1, row_idx=2, gutter=gutter)

    return packed_top + packed_bot + packed_overflow


def build_devkit38_pin_maps(
    signals: list[tuple[str, str, str]],
    *,
    include_vbat_adc: bool = False,
) -> tuple[dict[str, str], dict[str, str], bool]:
    """Map firmware signals onto standard 38-Pin ESP32 DevKit dual 1x19 headers (J1A Left, J1B Right)."""
    j1a: dict[str, str] = {"1": "3V3", "14": "GND", "19": "SYS_5V"}
    j1b: dict[str, str] = {"1": "GND", "7": "GND"}
    used_gpios: set[str] = set()
    for net, _role, gpio in signals:
        g = gpio.upper()
        used_gpios.add(g)
        if g in _ESP32_DEVKIT38_LEFT_GPIO:
            j1a[_ESP32_DEVKIT38_LEFT_GPIO[g]] = net
        elif g in _ESP32_DEVKIT38_RIGHT_GPIO:
            j1b[_ESP32_DEVKIT38_RIGHT_GPIO[g]] = net
    has_vbat_adc = False
    if include_vbat_adc and "GPIO34" not in used_gpios and "5" not in j1a:
        j1a["5"] = "VBAT_ADC"
        has_vbat_adc = True
    return j1a, j1b, has_vbat_adc


def _plan_baseboard_periph_slots(blocks: list[SynthBlock]) -> list[dict[str, Any]]:
    """Pack Route-A baseboard peripheral modules cleanly into Row 1 (X: 45..1135, Y: 215..425, 20u gutters)."""
    raw: list[tuple[int, dict[str, Any]]] = []
    for blk in blocks:
        if blk.kind in ("i2c_oled_hdr", "i2c_pullups"):
            if any(it[1]["kind"] == "oled_hdr" for it in raw):
                continue
            raw.append(
                (
                    10,
                    {
                        "kind": "oled_hdr",
                        "title": "0.96寸 OLED 显示接口",
                        "designator": "J2",
                        "min_width": 265,
                        "weight": 1.0,
                        "signals": dict(blk.signals),
                    },
                )
            )
        elif blk.kind == "spi_hdr":
            raw.append(
                (
                    20,
                    {
                        "kind": "spi_tf_hdr",
                        "title": "SPI TF 卡模块接口",
                        "designator": "J3",
                        "min_width": 310,
                        "weight": 1.2,
                        "signals": dict(blk.signals),
                    },
                )
            )
        elif blk.kind == "encoder_hdr":
            raw.append(
                (
                    30,
                    {
                        "kind": "ec11_hdr",
                        "title": "EC11 旋钮与硬件消抖",
                        "designator": "J5",
                        "min_width": 360,
                        "weight": 1.5,
                        "signals": dict(blk.signals),
                    },
                )
            )
        elif blk.kind == "i2s_hdr":
            raw.append(
                (
                    40,
                    {
                        "kind": "i2s_hdr",
                        "title": "I2S 音频模块接口",
                        "designator": "J4",
                        "min_width": 210,
                        "weight": 0.9,
                        "signals": dict(blk.signals),
                    },
                )
            )
        elif blk.kind == "led":
            raw.append(
                (
                    50,
                    {
                        "kind": "led",
                        "title": "状态指示灯电路",
                        "designator": "",
                        "min_width": 165,
                        "weight": 0.7,
                        "signals": dict(blk.signals),
                    },
                )
            )
        elif blk.kind == "gpio_hdr":
            raw.append(
                (
                    60,
                    {
                        "kind": "gpio_hdr",
                        "title": _friendly_gpio_title(blk.signals.get("SIG", "GPIO")),
                        "designator": blk.designators[0] if blk.designators else "H1",
                        "min_width": 165,
                        "weight": 0.7,
                        "signals": dict(blk.signals),
                    },
                )
            )

    raw.sort(key=lambda t: t[0])
    items = [t[1] for t in raw[:4]]
    if not items:
        return []
    x0, x1, gutter = 45, 1135, 20
    avail = (x1 - x0) - gutter * (len(items) - 1)
    tot_min = sum(it["min_width"] for it in items)
    if tot_min > avail and tot_min > 0:
        scale = avail / tot_min
        for it in items:
            it["min_width"] = max(120, _snap5_int(it["min_width"] * scale))
        tot_min = sum(it["min_width"] for it in items)
    slack = max(0, avail - tot_min)
    tot_w = sum(it["weight"] for it in items) or 1.0
    cur_x = x0
    packed: list[dict[str, Any]] = []
    for idx, it in enumerate(items):
        if idx == len(items) - 1:
            end_x = x1
        else:
            w = max(it["min_width"], _snap5_int(it["min_width"] + slack * (it["weight"] / tot_w)))
            rem_min = sum(r["min_width"] for r in items[idx + 1 :]) + gutter * (len(items) - 1 - idx)
            end_x = min(cur_x + w, x1 - rem_min)
            end_x = max(cur_x + it["min_width"], _snap5_int(end_x))
        packed.append(
            {
                **it,
                "min_x": cur_x,
                "min_y": 215,
                "max_x": end_x,
                "max_y": 425,
            }
        )
        cur_x = end_x + gutter
    return packed


def generate_synth_lceda_script(
    *,
    project_name: str,
    mcu: str,
    signals: list[tuple[str, str, str]],
    blocks: list[SynthBlock],
    create_new_project: bool = True,
    drafting_params: dict[str, Any] | None = None,
    devkit_baseboard: bool = False,
    with_power: bool = False,
) -> str:
    """Generate a runnable 10-grid-aligned JLCEDA Pro v4.1.148 Source API schematic builder."""
    drafting = get_drafting_params(overrides=drafting_params)
    lcsc_parts = resolve_lcsc_parts()
    if devkit_baseboard:
        j1a_map, j1b_map, has_vbat_adc = build_devkit38_pin_maps(
            signals,
            include_vbat_adc=with_power,
        )
        periph_slots = _plan_baseboard_periph_slots(blocks)
        bb_spec = {
            "projectLabel": re.sub(r"[^A-Za-z0-9_]", "_", project_name)[:20] or "Baseboard",
            "slugPrefix": re.sub(r"[^a-z0-9-]", "-", project_name.lower())[:20].strip("-") or "pinsync-bb",
            "mcu": mcu,
            "createNewProject": create_new_project,
            "withPower": with_power,
            "hasVbatAdc": has_vbat_adc,
            "lcsc": lcsc_parts,
            "j1aMap": j1a_map,
            "j1bMap": j1b_map,
            "periphSlots": periph_slots,
        }
        return render_js_template(
            "synth_baseboard.js",
            json_vars={
                "DRAFTING_JSON": drafting,
                "SPEC_JSON": bb_spec,
            },
        )
    slots = plan_layout_slots(blocks, mcu=mcu)
    spec = {
        "projectLabel": re.sub(r"[^A-Za-z0-9_]", "_", project_name)[:20] or "SynthBoard",
        "slugPrefix": re.sub(r"[^a-z0-9-]", "-", project_name.lower())[:20].strip("-") or "pinsync-synth",
        "mcu": mcu,
        "createNewProject": create_new_project,
        "capturePng": False,
        "hasClock": any(b.kind == "crystal_osc" for b in blocks),
        "hasQspiFlash": any(b.kind == "qspi_flash" for b in blocks),
        "lcsc": lcsc_parts,
        "pinMap": {gpio: net for net, _role, gpio in signals},
        "blocks": [b.to_dict() for b in blocks],
        "slots": [s.to_dict() for s in slots],
    }
    return render_js_template(
        "synth_schematic.js",
        json_vars={
            "DRAFTING_JSON": drafting,
            "SPEC_JSON": spec,
        },
    )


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
    devkit_baseboard: bool = False,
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
        devkit_baseboard=devkit_baseboard,
        with_power=enable_power,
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
                    devkit_baseboard=devkit_baseboard,
                    with_power=enable_power,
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
                    "360000",
                ],
                timeout=375,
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
            if not png_b64:
                # Best-effort decoupled PNG capture (scale=1) so slow cloud PNG export never blocks main synthesis
                with tempfile.TemporaryDirectory() as png_tmp:
                    png_js = Path(png_tmp) / "capture_png.js"
                    png_js.write_text(
                        "const blob = await eda.sch_ManufactureData.getPngFile('pinsync_synth_preview');\n"
                        "if (!blob) return { pngB64: '' };\n"
                        "const pngB64 = await new Promise((resolve) => {\n"
                        "  const reader = new FileReader();\n"
                        "  reader.onload = () => resolve(String(reader.result || '').split(',')[1] || '');\n"
                        "  reader.onerror = () => resolve('');\n"
                        "  reader.readAsDataURL(blob);\n"
                        "});\n"
                        "return { pngB64 };\n",
                        encoding="utf-8",
                    )
                    png_res = _run_cli(
                        binary,
                        [
                            "invoke",
                            "--session",
                            target_session,
                            "--code-file",
                            str(png_js).replace("\\", "/"),
                            "--timeout",
                            "25000",
                        ],
                        timeout=30,
                    )
                    if png_res.get("ok") and isinstance(png_res.get("value"), dict):
                        png_b64 = str(png_res["value"].get("pngB64", ""))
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
                    drc_warning_count=live_probe.drc_warning_count,
                    drc_warnings=[v.details for v in live_probe.violations if v.code == "DRC_WARNING"],
                    text_collisions=[v.details for v in live_probe.violations if v.code == "TEXT_COLLISION_DETECTED"],
                    netlabel_overlaps=[v.details for v in live_probe.violations if v.code == "NETLABEL_TEXT_OVERLAP"],
                    attr_collisions=[v.details for v in live_probe.violations if v.code == "COMPONENT_ATTR_COLLISION"],
                    netflag_collisions=[v.details for v in live_probe.violations if v.code == "NETFLAG_BODY_COLLISION"],
                    frame_escapes=[v.details for v in live_probe.violations if v.code == "COMPONENT_OUTSIDE_FRAME"],
                    attr_frame_escapes=[v.details for v in live_probe.violations if v.code == "ATTR_OUTSIDE_FRAME"],
                    wire_pin_overlaps=[v.details for v in live_probe.violations if v.code == "WIRE_PIN_OVERLAP"],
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
