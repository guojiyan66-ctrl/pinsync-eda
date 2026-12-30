"""Declarative MCU ruleset loader with zero-dependency YAML fallback."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return ""
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(",")]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        pass
    return val


def _simple_yaml_load(text: str) -> dict[str, Any]:
    """Minimal indentation-based YAML parser for declarative rule files when PyYAML is absent."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]

    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        content = line.strip()

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if content.startswith("- "):
            item = _parse_scalar(content[2:])
            if isinstance(parent, list):
                parent.append(item)
            continue

        if ":" in content:
            key, rest = content.split(":", 1)
            key = key.strip()
            rest = rest.strip()
            if rest:
                parent[key] = _parse_scalar(rest)
            else:
                # Peek ahead is avoided by creating a list if next line starts with '- '
                parent[key] = {}
                stack.append((indent, parent[key]))

    # Re-pass to convert empty dicts followed by list lines properly using direct two-pass build
    return _two_pass_yaml(text)


def _two_pass_yaml(text: str) -> dict[str, Any]:
    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Remove inline comments outside quotes
        cleaned = raw_line
        in_quote = False
        for idx, ch in enumerate(raw_line):
            if ch in ('"', "'"):
                in_quote = not in_quote
            elif ch == "#" and not in_quote:
                cleaned = raw_line[:idx]
                break
        cleaned = cleaned.rstrip()
        if not cleaned.strip():
            continue
        lines.append((len(cleaned) - len(cleaned.lstrip(" ")), cleaned.strip()))

    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]

    for i, (indent, content) in enumerate(lines):
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if content.startswith("- "):
            item = _parse_scalar(content[2:])
            if isinstance(parent, list):
                parent.append(item)
            continue

        key, rest = content.split(":", 1)
        key = key.strip()
        rest = rest.strip()
        if rest:
            parent[key] = _parse_scalar(rest)
        else:
            next_is_list = i + 1 < len(lines) and lines[i + 1][0] > indent and lines[i + 1][1].startswith("- ")
            container: Any = [] if next_is_list else {}
            parent[key] = container
            stack.append((indent, container))

    return root


def default_rules_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "rules"


def load_mcu_rules(mcu_name: str, rules_dir: str | Path | None = None) -> dict[str, Any]:
    """Load declarative MCU rules by name (e.g., 'esp32-wroom-32', 'stm32f103c8t6', 'rp2040')."""
    base = Path(rules_dir) if rules_dir else default_rules_dir()
    normalized = mcu_name.strip().lower().replace("-", "_")
    aliases = {
        "esp32": "esp32_wroom_32",
        "esp32_wroom": "esp32_wroom_32",
        "esp32_wroom_32": "esp32_wroom_32",
        "stm32": "stm32f103c8t6",
        "stm32f103": "stm32f103c8t6",
        "stm32f103c8t6": "stm32f103c8t6",
        "rp2040": "rp2040",
    }
    stem = aliases.get(normalized, normalized)
    target = base / f"{stem}.yaml"
    if not target.is_file():
        available = sorted(p.stem for p in base.glob("*.yaml"))
        raise FileNotFoundError(f"Unknown MCU ruleset '{mcu_name}'. Available: {', '.join(available)}")

    text = target.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        return dict(yaml.safe_load(text))
    except ImportError:
        return _two_pass_yaml(text)


def load_drafting_standards(rules_dir: str | Path | None = None) -> dict[str, Any]:
    """Load declarative anti-overlap schematic drafting standards (`rules/drafting_standards.yaml`)."""
    base = Path(rules_dir) if rules_dir else default_rules_dir()
    target = base / "drafting_standards.yaml"
    if not target.is_file():
        return {}
    text = target.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        return dict(yaml.safe_load(text))
    except ImportError:
        return _two_pass_yaml(text)
