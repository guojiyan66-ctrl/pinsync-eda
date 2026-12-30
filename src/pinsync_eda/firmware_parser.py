"""Embedded firmware pin definition parser (Arduino, ESP-IDF, STM32 HAL, RP2040).

Extracts GPIO bindings with exact source file path, line number, and raw line
text so the bidirectional diff engine and AI auto-fix agent can pinpoint and
patch mismatches with surgical precision.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
import re
from typing import Any

# Extensions scanned when a directory is passed
FIRMWARE_EXTS = {".ino", ".h", ".hpp", ".c", ".cpp"}

# Skip non-pin constants (buffer sizes, timeouts, offsets, baud rates, etc.)
_NON_PIN_NAME_RE = re.compile(
    r"(OFFSET|MAX_|MIN_|LEN|SIZE|COUNT|MS$|_MS$|_US$|_HZ$|BAUD|VOL|SCROLL|DBL_|LONGPRESS|IDLE_|ADDR|FREQ|RATE|TIMEOUT|RETRY|PORT$|VERSION)",
    re.IGNORECASE,
)

# Recognize names that clearly denote a hardware pin / signal
_PIN_SIGNAL_HINT_RE = re.compile(
    r"(^PIN_|_PIN$|GPIO|SDA|SCL|MOSI|MISO|SCK|SCLK|CLK|CS$|_CS$|SS$|_SS$|BCLK|LRC|LRCLK|WS$|DIN|DOUT|I2S|I2C|SPI|UART|TXD?|RXD?|ENC_|SW$|BTN|KEY|LED|PWM|RELAY|BUZZ|RST|RESET|EN$|INT$|IRQ|ADC|OLED_|SD_|TFT_|LCD_|AMP_)",
    re.IGNORECASE,
)

# 1) #define NAME 21  or  #define NAME GPIO_NUM_21  or  #define NAME PA9  or  #define NAME GP4
_DEFINE_RE = re.compile(
    r"^\s*#define\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?:GPIO_NUM_(\d{1,2})|(\d{1,2})|(P[A-G]\d{1,2})|(GP\d{1,2}))\b"
)

# 2) constexpr uint8_t SD_CS = 5;  /  static const int OLED_SDA = 22;  /  const uint LED_PIN = 25;
_CONST_RE = re.compile(
    r"^\s*(?:static\s+)?(?:constexpr|const)\s+(?:unsigned\s+)?(?:uint8_t|int8_t|uint16_t|uint32_t|int|uint|gpio_num_t)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:GPIO_NUM_(\d{1,2})|(\d{1,2}))\s*;"
)

# 3) STM32 Cube HAL pair: #define I2C1_SCL_Pin GPIO_PIN_6  +  #define I2C1_SCL_GPIO_Port GPIOB
_STM32_PIN_RE = re.compile(r"^\s*#define\s+([A-Za-z_][A-Za-z0-9_]*)_Pin\s+GPIO_PIN_(\d{1,2})\b")
_STM32_PORT_RE = re.compile(r"^\s*#define\s+([A-Za-z_][A-Za-z0-9_]*)_GPIO_Port\s+GPIO([A-G])\b")

# 4) ESP-IDF struct field assignments: .sda_io_num = 21,  .scl_io_num = GPIO_NUM_22,
_ESPIDF_FIELD_RE = re.compile(
    r"\.([a-z0-9_]+_io_num)\s*=\s*(?:GPIO_NUM_(\d{1,2})|(\d{1,2}))\b"
)


@dataclass
class FirmwarePinBinding:
    symbol: str
    gpio: str
    file: str
    line: int
    raw_line: str
    style: str  # define | constexpr | stm32_hal | esp_idf

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _looks_like_pin_symbol(symbol: str, gpio_num: int | None) -> bool:
    if _NON_PIN_NAME_RE.search(symbol):
        return False
    if gpio_num is not None and not (0 <= gpio_num <= 48):
        return False
    return bool(_PIN_SIGNAL_HINT_RE.search(symbol))


def _strip_inline_comment(line: str) -> str:
    return line.split("//", 1)[0]


def parse_firmware_file(path: str | Path, *, base_dir: Path | None = None) -> list[FirmwarePinBinding]:
    """Extract hardware pin bindings from a single C/C++/Arduino source file."""
    file_path = Path(path)
    rel = str(file_path.relative_to(base_dir) if base_dir else file_path).replace("\\", "/")
    text = file_path.read_text(encoding="utf-8", errors="replace")

    bindings: list[FirmwarePinBinding] = []
    stm32_pins: dict[str, tuple[str, int, str]] = {}
    stm32_ports: dict[str, str] = {}

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        code = _strip_inline_comment(raw_line)
        if not code.strip():
            continue

        m_sp = _STM32_PIN_RE.match(code)
        if m_sp:
            stm32_pins[m_sp.group(1)] = (m_sp.group(2), lineno, raw_line.rstrip())
            continue

        m_port = _STM32_PORT_RE.match(code)
        if m_port:
            stm32_ports[m_port.group(1)] = m_port.group(2)
            continue

        m_def = _DEFINE_RE.match(code)
        if m_def:
            sym = m_def.group(1)
            if m_def.group(4) or m_def.group(5):  # PA9..PG15 or GP0..GP29
                raw_pin = (m_def.group(4) or m_def.group(5)).upper()
                bindings.append(
                    FirmwarePinBinding(
                        symbol=sym,
                        gpio=raw_pin,
                        file=rel,
                        line=lineno,
                        raw_line=raw_line.rstrip(),
                        style="define",
                    )
                )
            else:
                num_str = m_def.group(2) or m_def.group(3)
                num = int(num_str)
                if m_def.group(2) or _looks_like_pin_symbol(sym, num):
                    bindings.append(
                        FirmwarePinBinding(
                            symbol=sym,
                            gpio=f"GPIO{num}",
                            file=rel,
                            line=lineno,
                            raw_line=raw_line.rstrip(),
                            style="define",
                        )
                    )
            continue

        m_const = _CONST_RE.match(code)
        if m_const:
            sym = m_const.group(1)
            num_str = m_const.group(2) or m_const.group(3)
            num = int(num_str)
            if m_const.group(2) or _looks_like_pin_symbol(sym, num):
                bindings.append(
                    FirmwarePinBinding(
                        symbol=sym,
                        gpio=f"GPIO{num}",
                        file=rel,
                        line=lineno,
                        raw_line=raw_line.rstrip(),
                        style="constexpr",
                    )
                )
            continue

        m_idf = _ESPIDF_FIELD_RE.search(code)
        if m_idf:
            field_name = m_idf.group(1).upper().replace("_IO_NUM", "")
            num = int(m_idf.group(2) or m_idf.group(3))
            if 0 <= num <= 48:
                bindings.append(
                    FirmwarePinBinding(
                        symbol=field_name,
                        gpio=f"GPIO{num}",
                        file=rel,
                        line=lineno,
                        raw_line=raw_line.rstrip(),
                        style="esp_idf",
                    )
                )

    for prefix, (pin_num, lineno, raw_line) in stm32_pins.items():
        port = stm32_ports.get(prefix)
        if port:
            bindings.append(
                FirmwarePinBinding(
                    symbol=prefix,
                    gpio=f"P{port}{pin_num}",
                    file=rel,
                    line=lineno,
                    raw_line=raw_line,
                    style="stm32_hal",
                )
            )

    return bindings


def parse_firmware_path(path: str | Path) -> list[FirmwarePinBinding]:
    """Parse a single firmware file or recursively scan a firmware directory."""
    target = Path(path)
    if target.is_file():
        return parse_firmware_file(target, base_dir=target.parent)
    if not target.is_dir():
        raise FileNotFoundError(f"Firmware path does not exist: {target}")

    results: list[FirmwarePinBinding] = []
    for file_path in sorted(target.rglob("*")):
        if file_path.is_file() and file_path.suffix.lower() in FIRMWARE_EXTS:
            results.extend(parse_firmware_file(file_path, base_dir=target))
    return results
