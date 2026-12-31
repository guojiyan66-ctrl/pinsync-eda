"""Preprocessor-aware embedded firmware pin parser (Arduino, ESP-IDF, STM32 HAL, RP2040, PlatformIO).

Inspired by `ned14/pcpp` and `lubomilko/neatcpp` while staying 100% zero-dependency
and preserving exact original source line numbers for deterministic `--fix` patching:
- Evaluates `#ifdef` / `#ifndef` / `#if` / `#elif` / `#else` / `#endif` branches
  and `#undef` using CLI `--define` overrides + auto-detected `platformio.ini` `build_flags`.
- Strips multi-line `/* ... */` and single-line `//` comments without shifting line numbers.
- Resolves chained `#define` macro aliases (`#define OLED_SDA I2C_SDA` -> `GPIO21`)
  and parenthesized constants (`#define PIN_LED (14)`).
- Parses C/C++ `enum` / `enum class` pin bindings, `constexpr`/`const`, STM32 Cube HAL
  `_Pin` + `_GPIO_Port` pairs, and ESP-IDF `.xxx_io_num` struct fields.
"""

from __future__ import annotations

import configparser
from dataclasses import asdict, dataclass
from pathlib import Path
import re
import shlex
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

# Preprocessor directive matchers
_PP_IFDEF_RE = re.compile(r"^\s*#\s*ifdef\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_PP_IFNDEF_RE = re.compile(r"^\s*#\s*ifndef\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_PP_IF_RE = re.compile(r"^\s*#\s*if\s+(.+)$")
_PP_ELIF_RE = re.compile(r"^\s*#\s*elif\s+(.+)$")
_PP_ELSE_RE = re.compile(r"^\s*#\s*else\b")
_PP_ENDIF_RE = re.compile(r"^\s*#\s*endif\b")
_PP_UNDEF_RE = re.compile(r"^\s*#\s*undef\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_PP_DEFINE_RAW_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s+(.*))?$")

# Pin value matchers (including optional parentheses like `(21)` or `(GPIO_NUM_21)`)
_DIRECT_PIN_VAL_RE = re.compile(
    r"^\s*\(?\s*(?:GPIO_NUM_(\d{1,2})|(\d{1,2})|(P[A-G]\d{1,2})|(GP\d{1,2}))\s*\)?\s*$"
)
_IDENT_RE = re.compile(r"^\s*\(?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)?\s*$")

# 2) constexpr uint8_t SD_CS = 5;  /  static const int OLED_SDA = I2C_SDA;
_CONST_RE = re.compile(
    r"^\s*(?:static\s+)?(?:constexpr|const)\s+(?:unsigned\s+)?(?:uint8_t|int8_t|uint16_t|uint32_t|int|uint|gpio_num_t)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^;]+?)\s*;"
)

# 3) STM32 Cube HAL pair: #define I2C1_SCL_Pin GPIO_PIN_6  +  #define I2C1_SCL_GPIO_Port GPIOB
_STM32_PIN_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)_Pin\s+GPIO_PIN_(\d{1,2})\b")
_STM32_PORT_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)_GPIO_Port\s+GPIO([A-G])\b")

# 4) ESP-IDF struct field assignments: .sda_io_num = 21,  .scl_io_num = OLED_SCL,
_ESPIDF_FIELD_RE = re.compile(r"\.([a-z0-9_]+_io_num)\s*=\s*([^,;}\s]+)")

# 5) C/C++ enum entry: PIN_SDA = 21, / PIN_LED = GPIO_NUM_14
_ENUM_START_RE = re.compile(r"\benum(?:\s+class)?(?:\s+[A-Za-z_][A-Za-z0-9_]*)?(?:\s*:\s*[A-Za-z0-9_:\s]+)?\s*\{")
_ENUM_ITEM_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^,}]+)")


@dataclass
class FirmwarePinBinding:
    symbol: str
    gpio: str
    file: str
    line: int
    raw_line: str
    style: str  # define | constexpr | stm32_hal | esp_idf | enum

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_define_flags(flags: list[str] | dict[str, str] | None) -> dict[str, str]:
    """Normalize CLI `--define KEY[=VAL]` strings or dicts into a macro table."""
    if not flags:
        return {}
    if isinstance(flags, dict):
        return {str(k).strip(): str(v).strip() for k, v in flags.items() if str(k).strip()}
    out: dict[str, str] = {}
    for raw in flags:
        item = str(raw).strip()
        if item.startswith("-D"):
            item = item[2:].strip()
        if not item:
            continue
        if "=" in item:
            k, v = item.split("=", 1)
            out[k.strip()] = v.strip()
        else:
            out[item] = "1"
    return out


def load_platformio_defines(project_dir: str | Path, env_name: str | None = None) -> dict[str, str]:
    """Extract `-D` macro definitions from `platformio.ini` `build_flags` (zero-dep stdlib)."""
    root = Path(project_dir)
    ini_path = root / "platformio.ini"
    if not ini_path.is_file() and root.parent != root:
        ini_path = root.parent / "platformio.ini"
    if not ini_path.is_file():
        return {}

    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(ini_path, encoding="utf-8")
    except (configparser.Error, OSError):
        return {}

    sections: list[str] = []
    if cp.has_section("env"):
        sections.append("env")
    if env_name and cp.has_section(f"env:{env_name}"):
        sections.append(f"env:{env_name}")
    else:
        default_envs: list[str] = []
        if cp.has_section("platformio") and cp.has_option("platformio", "default_envs"):
            default_envs = [e.strip() for e in re.split(r"[,\s]+", cp.get("platformio", "default_envs")) if e.strip()]
        if default_envs:
            for e in default_envs:
                if cp.has_section(f"env:{e}"):
                    sections.append(f"env:{e}")
                    break
        else:
            env_secs = [s for s in cp.sections() if s.startswith("env:")]
            if len(env_secs) == 1:
                sections.append(env_secs[0])

    defines: dict[str, str] = {}
    for sec in sections:
        raw_flags = cp.get(sec, "build_flags", fallback="")
        if not raw_flags.strip():
            continue
        try:
            tokens = shlex.split(raw_flags, comments=True)
        except ValueError:
            tokens = raw_flags.split()
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "-D" and idx + 1 < len(tokens):
                defines.update(parse_define_flags([tokens[idx + 1]]))
                idx += 2
            elif tok.startswith("-D") and len(tok) > 2:
                defines.update(parse_define_flags([tok[2:]]))
                idx += 1
            else:
                idx += 1
    return defines


def _looks_like_pin_symbol(symbol: str, gpio_num: int | None) -> bool:
    if _NON_PIN_NAME_RE.search(symbol):
        return False
    if gpio_num is not None and not (0 <= gpio_num <= 48):
        return False
    return bool(_PIN_SIGNAL_HINT_RE.search(symbol))


def _strip_comments_preserving_lines(text: str) -> list[str]:
    """Remove `/* ... */` and `// ...` comments while keeping 1:1 original line numbers."""
    out_chars: list[str] = []
    i = 0
    n = len(text)
    in_block = False
    in_line = False
    in_str: str | None = None

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
                i += 2
                continue
            if ch == "\n":
                out_chars.append("\n")
            i += 1
            continue
        if in_line:
            if ch == "\n":
                in_line = False
                out_chars.append("\n")
            i += 1
            continue
        if in_str:
            out_chars.append(ch)
            if ch == "\\" and nxt:
                out_chars.append(nxt)
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue

        if ch in ('"', "'"):
            in_str = ch
            out_chars.append(ch)
            i += 1
        elif ch == "/" and nxt == "*":
            in_block = True
            i += 2
        elif ch == "/" and nxt == "/":
            in_line = True
            i += 2
        else:
            out_chars.append(ch)
            i += 1

    return "".join(out_chars).splitlines()


def _eval_cpp_if_expr(expr: str, macros: dict[str, str]) -> bool:
    """Safely evaluate lightweight C preprocessor `#if` / `#elif` constant expressions."""
    # 1. Replace `defined(NAME)` and `defined NAME`
    def _repl_defined(m: re.Match[str]) -> str:
        ident = m.group(1) or m.group(2)
        return "1" if ident in macros else "0"

    work = re.sub(r"\bdefined\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)|\bdefined\s+([A-Za-z_][A-Za-z0-9_]*)", _repl_defined, expr)

    # 2. Expand identifiers recursively (up to 6 hops); undefined identifiers evaluate to 0 per C99
    for _ in range(6):
        changed = False

        def _repl_ident(m: re.Match[str]) -> str:
            nonlocal changed
            tok = m.group(0)
            if tok in ("and", "or", "not"):
                return tok
            if tok in macros:
                val = macros[tok].strip()
                changed = True
                return val if val else "1"
            return "0"

        work_next = re.sub(r"\b[A-Za-z_][A-Za-z0-9_]*\b", _repl_ident, work)
        work = work_next
        if not changed:
            break

    # 3. Convert C logical operators to Python operators safely
    work = work.replace("&&", " and ").replace("||", " or ")
    work = re.sub(r"!(?!=)", " not ", work)

    # Whitelist check: only digits, hex, parens, whitespace, comparison/arithmetic/boolean ops
    if not re.fullmatch(r"[0-9a-fA-FxX\s()+\-*/%<>=!&|^~andort]+", work):
        return False
    try:
        return bool(eval(work, {"__builtins__": {}}, {}))  # noqa: S307 - strictly whitelisted constant expression
    except Exception:
        return False


def _resolve_pin_value(raw_expr: str, macros: dict[str, str], max_depth: int = 8) -> tuple[str | None, bool, int | None]:
    """Resolve direct pin literal or chained macro alias into canonical GPIO name.

    Returns `(gpio_str_or_none, explicit_gpio_token, numeric_pin_or_none)`.
    """
    cur = raw_expr.strip()
    seen: set[str] = set()
    for _ in range(max_depth):
        m_dir = _DIRECT_PIN_VAL_RE.match(cur)
        if m_dir:
            if m_dir.group(3) or m_dir.group(4):  # PA9..PG15 or GP0..GP29
                return (m_dir.group(3) or m_dir.group(4)).upper(), True, None
            if m_dir.group(1):  # GPIO_NUM_21
                num = int(m_dir.group(1))
                return (f"GPIO{num}" if 0 <= num <= 48 else None), True, num
            if m_dir.group(2):  # 21
                num = int(m_dir.group(2))
                return (f"GPIO{num}" if 0 <= num <= 48 else None), False, num
            return None, False, None

        m_id = _IDENT_RE.match(cur)
        if not m_id:
            return None, False, None
        ident = m_id.group(1)
        if ident in seen or ident not in macros:
            return None, False, None
        seen.add(ident)
        cur = macros[ident].strip()
    return None, False, None


def parse_firmware_file(
    path: str | Path,
    *,
    base_dir: Path | None = None,
    defines: dict[str, str] | list[str] | None = None,
) -> list[FirmwarePinBinding]:
    """Extract hardware pin bindings from a single C/C++/Arduino source file (preprocessor-aware)."""
    file_path = Path(path)
    rel = str(file_path.relative_to(base_dir) if base_dir else file_path).replace("\\", "/")
    text = file_path.read_text(encoding="utf-8", errors="replace")
    raw_lines = text.splitlines()
    clean_lines = _strip_comments_preserving_lines(text)

    macros: dict[str, str] = parse_define_flags(defines)
    # Stack entries: [parent_active, this_branch_active, any_branch_taken]
    cond_stack: list[list[bool]] = []

    def is_active() -> bool:
        return all(frame[1] for frame in cond_stack)

    bindings: list[FirmwarePinBinding] = []
    stm32_pins: dict[str, tuple[str, int, str]] = {}
    stm32_ports: dict[str, str] = {}
    in_enum = False

    for lineno, code in enumerate(clean_lines, start=1):
        raw_line = raw_lines[lineno - 1] if lineno - 1 < len(raw_lines) else code
        stripped = code.strip()
        if not stripped:
            continue

        # --- Preprocessor conditional directives ---
        m_ifdef = _PP_IFDEF_RE.match(code)
        if m_ifdef:
            parent_ok = is_active()
            cond = parent_ok and (m_ifdef.group(1) in macros)
            cond_stack.append([parent_ok, cond, cond])
            continue

        m_ifndef = _PP_IFNDEF_RE.match(code)
        if m_ifndef:
            parent_ok = is_active()
            cond = parent_ok and (m_ifndef.group(1) not in macros)
            cond_stack.append([parent_ok, cond, cond])
            continue

        m_if = _PP_IF_RE.match(code)
        if m_if:
            parent_ok = is_active()
            cond = parent_ok and _eval_cpp_if_expr(m_if.group(1), macros)
            cond_stack.append([parent_ok, cond, cond])
            continue

        m_elif = _PP_ELIF_RE.match(code)
        if m_elif and cond_stack:
            parent_ok, _cur_ok, already_taken = cond_stack[-1]
            cond = parent_ok and (not already_taken) and _eval_cpp_if_expr(m_elif.group(1), macros)
            cond_stack[-1] = [parent_ok, cond, already_taken or cond]
            continue

        if _PP_ELSE_RE.match(code) and cond_stack:
            parent_ok, _cur_ok, already_taken = cond_stack[-1]
            cond = parent_ok and (not already_taken)
            cond_stack[-1] = [parent_ok, cond, True]
            continue

        if _PP_ENDIF_RE.match(code):
            if cond_stack:
                cond_stack.pop()
            continue

        if not is_active():
            continue

        m_undef = _PP_UNDEF_RE.match(code)
        if m_undef:
            macros.pop(m_undef.group(1), None)
            continue

        # --- Active-branch pin definitions ---
        m_sp = _STM32_PIN_RE.match(code)
        if m_sp:
            stm32_pins[m_sp.group(1)] = (m_sp.group(2), lineno, raw_line.rstrip())
            continue

        m_port = _STM32_PORT_RE.match(code)
        if m_port:
            stm32_ports[m_port.group(1)] = m_port.group(2)
            continue

        m_def = _PP_DEFINE_RAW_RE.match(code)
        if m_def:
            sym = m_def.group(1)
            val = (m_def.group(2) or "").strip()
            macros[sym] = val if val else "1"
            if val:
                gpio, explicit, num = _resolve_pin_value(val, macros)
                if gpio and (explicit or _looks_like_pin_symbol(sym, num)):
                    bindings.append(
                        FirmwarePinBinding(
                            symbol=sym,
                            gpio=gpio,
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
            val = m_const.group(2).strip()
            macros[sym] = val
            gpio, explicit, num = _resolve_pin_value(val, macros)
            if gpio and (explicit or _looks_like_pin_symbol(sym, num)):
                bindings.append(
                    FirmwarePinBinding(
                        symbol=sym,
                        gpio=gpio,
                        file=rel,
                        line=lineno,
                        raw_line=raw_line.rstrip(),
                        style="constexpr",
                    )
                )
            continue

        # C/C++ enum block parsing (supports single-line & multi-line enums)
        enum_segment = ""
        if _ENUM_START_RE.search(code):
            in_enum = True
            enum_segment = code.split("{", 1)[1]
            if "}" in enum_segment:
                enum_segment = enum_segment.split("}", 1)[0]
                in_enum = False
        elif in_enum:
            if "}" in code:
                enum_segment = code.split("}", 1)[0]
                in_enum = False
            else:
                enum_segment = code

        if enum_segment:
            for m_ei in _ENUM_ITEM_RE.finditer(enum_segment):
                sym = m_ei.group(1)
                val = m_ei.group(2).strip()
                macros[sym] = val
                gpio, explicit, num = _resolve_pin_value(val, macros)
                if gpio and (explicit or _looks_like_pin_symbol(sym, num)):
                    bindings.append(
                        FirmwarePinBinding(
                            symbol=sym,
                            gpio=gpio,
                            file=rel,
                            line=lineno,
                            raw_line=raw_line.rstrip(),
                            style="enum",
                        )
                    )
            continue

        m_idf = _ESPIDF_FIELD_RE.search(code)
        if m_idf:
            field_name = m_idf.group(1).upper().replace("_IO_NUM", "")
            val = m_idf.group(2).strip()
            gpio, _explicit, num = _resolve_pin_value(val, macros)
            if gpio and (num is None or 0 <= num <= 48):
                bindings.append(
                    FirmwarePinBinding(
                        symbol=field_name,
                        gpio=gpio,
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


def parse_firmware_path(
    path: str | Path,
    *,
    defines: dict[str, str] | list[str] | None = None,
    pio_env: str | None = None,
) -> list[FirmwarePinBinding]:
    """Parse a single firmware file or recursively scan a firmware directory.

    Automatically picks up `-D` macros from `platformio.ini` (when present) and
    lets explicit `defines` override them.
    """
    target = Path(path)
    if target.is_file():
        merged = load_platformio_defines(target.parent, env_name=pio_env)
        merged.update(parse_define_flags(defines))
        return parse_firmware_file(target, base_dir=target.parent, defines=merged)
    if not target.is_dir():
        raise FileNotFoundError(f"Firmware path does not exist: {target}")

    merged = load_platformio_defines(target, env_name=pio_env)
    merged.update(parse_define_flags(defines))

    # Parse headers first so shared project-wide macros can also be visible when scanning dirs
    files = [fp for fp in sorted(target.rglob("*")) if fp.is_file() and fp.suffix.lower() in FIRMWARE_EXTS]
    results: list[FirmwarePinBinding] = []
    for file_path in files:
        results.extend(parse_firmware_file(file_path, base_dir=target, defines=merged))
    return results
