"""Declarative MCU ruleset loader with zero-dependency YAML fallback."""

from __future__ import annotations

import os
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
    env_dir = os.environ.get("PINSYNC_RULES_DIR", "").strip()
    if env_dir:
        p = Path(env_dir)
        if p.is_dir():
            return p
    # 1. Bundled inside installed package (wheel/site-packages install)
    pkg_rules = Path(__file__).resolve().parent / "rules"
    if pkg_rules.is_dir() and any(pkg_rules.glob("*.yaml")):
        return pkg_rules
    # 2. Editable / repository root checkout
    repo_rules = Path(__file__).resolve().parents[2] / "rules"
    if repo_rules.is_dir():
        return repo_rules
    # 3. Current working directory fallback
    cwd_rules = Path.cwd() / "rules"
    if cwd_rules.is_dir():
        return cwd_rules
    return repo_rules


def load_mcu_rules(mcu_name: str, rules_dir: str | Path | None = None) -> dict[str, Any]:
    """Load declarative MCU rules by name (e.g., 'esp32-wroom-32', 'stm32f103c8t6', 'rp2040')."""
    base = Path(rules_dir) if rules_dir else default_rules_dir()
    normalized = mcu_name.strip().lower().replace("-", "_")
    aliases = {
        "esp32": "esp32_wroom_32",
        "esp32_wroom": "esp32_wroom_32",
        "esp32_wroom_32": "esp32_wroom_32",
        "esp32_wroom_32e": "esp32_wroom_32",
        "esp32s3": "esp32_s3",
        "esp32_s3": "esp32_s3",
        "esp32_s3_wroom_1": "esp32_s3",
        "esp32c3": "esp32_c3",
        "esp32_c3": "esp32_c3",
        "esp32_c3_wroom": "esp32_c3",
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


def get_drafting_params(
    rules_dir: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized flat drafting parameters ready to inject into JLCEDA JS generators."""
    raw = load_drafting_standards(rules_dir=rules_dir)
    grid = raw.get("grid") if isinstance(raw.get("grid"), dict) else {}
    naming = raw.get("net_naming") if isinstance(raw.get("net_naming"), dict) else {}
    clearance = raw.get("label_clearance") if isinstance(raw.get("label_clearance"), dict) else {}
    wire_attr = (
        raw.get("wire_and_attribute_clearance")
        if isinstance(raw.get("wire_and_attribute_clearance"), dict)
        else {}
    )
    framing = (
        raw.get("module_framing")
        if isinstance(raw.get("module_framing"), dict)
        else {}
    )
    hygiene = raw.get("pin_hygiene") if isinstance(raw.get("pin_hygiene"), dict) else {}

    grid_step = int(grid.get("step", 10))
    params: dict[str, Any] = {
        "standardVersion": str(raw.get("standard_version", "1.0")),
        "gridStep": grid_step,
        "fineGridStep": max(1, grid_step // 2),
        "evenPinHeaderYOffset": int(grid.get("even_pin_header_y_offset", 5)),
        "singleSourceNaming": bool(naming.get("single_source_naming", True)),
        "omitWireNetWhenNamed": bool(naming.get("omit_wire_net_when_flag_or_label_present", True)),
        "charWidthUnits": float(clearance.get("char_width_units", 8.2)),
        "paddingUnits": float(clearance.get("padding_units", 20)),
        "outwardNetLabelAlignment": bool(clearance.get("outward_netlabel_alignment", True)),
        "leftNetLabelAlignMode": int(clearance.get("left_netlabel_align_mode", 8)),
        "rightNetLabelAlignMode": int(clearance.get("right_netlabel_align_mode", 2)),
        "netLabelAnchorGap": float(clearance.get("netlabel_anchor_gap", 4)),
        "leftStubLength": int(clearance.get("left_stub_length", 30)),
        "minLeftStubLength": int(clearance.get("min_left_stub_length", 50)),
        "rightStubLength": int(clearance.get("right_stub_length", 30)),
        "rightComponentMinGap": int(clearance.get("right_component_min_gap", 40)),
        "forbidTextWireOverlap": bool(wire_attr.get("forbid_text_wire_overlap", True)),
        "avoidWireCrossings": bool(wire_attr.get("avoid_wire_crossings", True)),
        "repositionCollidingComponentAttributes": bool(
            wire_attr.get("reposition_colliding_component_attributes", True)
        ),
        "wireClearanceMargin": float(wire_attr.get("wire_clearance_margin", 3)),
        "pinClearanceMargin": float(wire_attr.get("pin_clearance_margin", 5)),
        "powerFlagLabelOffset": int(wire_attr.get("power_flag_label_offset", 15)),
        "attributeCharWidthUnits": float(wire_attr.get("attribute_char_width_units", 7.4)),
        "attributeTextHeightUnits": float(wire_attr.get("attribute_text_height_units", 9)),
        "enableModuleFrames": bool(framing.get("enable_module_frames", True)),
        "frameLineType": int(framing.get("frame_line_type", 1)),
        "frameLineWidth": float(framing.get("frame_line_width", 1)),
        "frameCornerRadius": float(framing.get("frame_corner_radius", 6)),
        "frameColor": str(framing.get("frame_color", "#4A6B8A")),
        "frameFillColor": str(framing.get("frame_fill_color", "none")),
        "framePaddingX": float(framing.get("frame_padding_x", 12)),
        "framePaddingY": float(framing.get("frame_padding_y", 12)),
        "titleFontSize": float(framing.get("title_font_size", 14)),
        "titleColor": str(framing.get("title_color", "#1F4E79")),
        "titleBold": bool(framing.get("title_bold", True)),
        "titleOffsetY": float(framing.get("title_offset_y", 5)),
        "minFrameGutter": float(framing.get("min_frame_gutter", 15)),
        "targetFrameGutter": float(framing.get("target_frame_gutter", 20)),
        "equalizeRowGutters": bool(framing.get("equalize_row_gutters", True)),
        "titleBlockClearanceY": float(framing.get("title_block_clearance_y", 205)),
        "alignRowHeights": bool(framing.get("align_row_heights", True)),
        "markUnusedMcuPinsNoConnect": bool(hygiene.get("mark_unused_mcu_pins_no_connect", True)),
        "removeOrphanWiresOnEco": bool(hygiene.get("remove_orphan_wires_and_labels_on_eco", True)),
    }
    if overrides:
        params.update(overrides)
    return params


def load_lcsc_catalog(rules_dir: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """Load the declarative JLCPCB/LCSC parts catalog from `rules/lcsc_parts.yaml`."""
    base = Path(rules_dir) if rules_dir else default_rules_dir()
    target = base / "lcsc_parts.yaml"
    if not target.is_file():
        return {}
    text = target.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        raw = dict(yaml.safe_load(text) or {})
    except ImportError:
        raw = _two_pass_yaml(text)
    parts = raw.get("parts")
    if not isinstance(parts, dict):
        return {}
    return {str(k): dict(v) for k, v in parts.items() if isinstance(v, dict)}


def get_lcsc_part_map(rules_dir: str | Path | None = None) -> dict[str, str]:
    """Return flat `KEY -> LCSC_ID` dictionary loaded from `rules/lcsc_parts.yaml`."""
    catalog = load_lcsc_catalog(rules_dir=rules_dir)
    return {k: str(v.get("lcsc", "")).strip() for k, v in catalog.items() if v.get("lcsc")}


def search_lcsc_catalog(
    query: str,
    *,
    category: str | None = None,
    basic_only: bool = False,
    rules_dir: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Search the local declarative LCSC parts catalog by keyword, LCSC ID, or category."""
    catalog = load_lcsc_catalog(rules_dir=rules_dir)
    needle = query.strip().lower()
    cat_filter = (category or "").strip().lower()
    matches: list[dict[str, Any]] = []
    for key, info in catalog.items():
        if cat_filter and str(info.get("category", "")).lower() != cat_filter:
            continue
        if basic_only and not bool(info.get("jlcpcb_basic", False)):
            continue
        haystack = " ".join(
            [
                key,
                str(info.get("lcsc", "")),
                str(info.get("value", "")),
                str(info.get("footprint", "")),
                str(info.get("category", "")),
                str(info.get("description", "")),
            ]
        ).lower()
        if not needle or all(tok in haystack for tok in needle.split()):
            matches.append({"key": key, **info})
    return matches


def load_pcb_dfm_standards(rules_dir: str | Path | None = None) -> dict[str, Any]:
    """Load declarative JLCPCB/PCB DFM & placement rules (`rules/pcb_dfm_standards.yaml`)."""
    base = Path(rules_dir) if rules_dir else default_rules_dir()
    target = base / "pcb_dfm_standards.yaml"
    if not target.is_file():
        return {}
    text = target.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        return dict(yaml.safe_load(text) or {})
    except ImportError:
        return _two_pass_yaml(text)


def get_pcb_dfm_params(
    rules_dir: str | Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized flat PCB DFM & placement thresholds (all distances in mm)."""
    raw = load_pcb_dfm_standards(rules_dir=rules_dir)
    placement = raw.get("placement") if isinstance(raw.get("placement"), dict) else {}
    clearance = raw.get("clearance") if isinstance(raw.get("clearance"), dict) else {}
    fab = raw.get("fabrication") if isinstance(raw.get("fabrication"), dict) else {}
    routing = raw.get("routing") if isinstance(raw.get("routing"), dict) else {}

    params: dict[str, Any] = {
        "fabProfile": str(raw.get("fab_profile", "JLCPCB_STANDARD")),
        "decouplingWarnDistanceMm": float(placement.get("decoupling_warn_distance_mm", 5.0)),
        "decouplingErrorDistanceMm": float(placement.get("decoupling_error_distance_mm", 12.0)),
        "crystalWarnDistanceMm": float(placement.get("crystal_warn_distance_mm", 12.0)),
        "courtyardOverlapToleranceMm": float(placement.get("courtyard_overlap_tolerance_mm", 0.15)),
        "silkscreenToPadMinMm": float(clearance.get("silkscreen_to_pad_min_mm", 0.15)),
        "boardEdgeCopperMinMm": float(clearance.get("board_edge_copper_min_mm", 0.30)),
        "boardEdgeComponentMinMm": float(clearance.get("board_edge_component_min_mm", 0.50)),
        "minTraceWidthMm": float(fab.get("min_trace_width_mm", 0.127)),
        "powerTraceMinWidthMm": float(fab.get("power_trace_min_width_mm", 0.30)),
        "minViaDrillMm": float(fab.get("min_via_drill_mm", 0.30)),
        "minViaAnnularRingErrorMm": float(fab.get("min_via_annular_ring_error_mm", 0.075)),
        "minViaAnnularRingWarnMm": float(fab.get("min_via_annular_ring_warn_mm", 0.13)),
        "minSilkscreenHeightMm": float(fab.get("min_silkscreen_height_mm", 0.80)),
        "minSilkscreenStrokeMm": float(fab.get("min_silkscreen_stroke_mm", 0.15)),
        "acuteBendErrorDeg": float(routing.get("acute_bend_error_deg", 85.0)),
        "rightAngleWarnDeg": float(routing.get("right_angle_warn_deg", 95.0)),
    }
    if overrides:
        params.update(overrides)
    return params
