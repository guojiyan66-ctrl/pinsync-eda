"""Deterministic PCB DFM, Placement & DRC Audit Engine (`pinsync pcb-audit`).

Closes the hardware engineering loop from schematic to PCB layout with dual-channel
support (live JLCEDA Pro v4.1.118+ via `js_templates/pcb_audit.js`, plus offline
`.eprj3`/`.epcb2`/`.json` parsing) and 15 JLCPCB-calibrated rules inspired by
`kicad-placement-mcp`, `RolandWa/KiCAD_Custom_DRC`, and `easyeda-mcp-pro`:

1.  `PCB_DRC_VIOLATION`: Native JLCEDA `pcb_Drc.check` grouped-tree violations.
2.  `PCB_UNROUTED_RATLINE`: Unrouted airwires remaining on the board.
3.  `PCB_DECOUPLING_CAP_TOO_FAR` / `PCB_DECOUPLING_CAP_MISSING`: Decoupling cap
    distance to nearest MCU/IC power pad (`> 5mm` warn, `> 12mm` error).
4.  `PCB_CRYSTAL_TOO_FAR`: Crystal oscillator proximity to MCU (`> 12mm` warn).
5.  `PCB_SILKSCREEN_ON_PAD`: Silkscreen text colliding with or `< 0.15mm` from
    same-side SMD pads or multi-layer PTH pads.
6.  `PCB_SILKSCREEN_UNREADABLE`: Silkscreen height `< 0.80mm` or stroke `< 0.15mm`.
7.  `PCB_TRACE_TOO_NARROW` / `PCB_POWER_TRACE_TOO_NARROW`: JLCPCB `0.127mm` (5 mil)
    copper trace floor and `0.30mm` recommended power-rail trace width.
8.  `PCB_VIA_DFM_VIOLATION`: JLCPCB `0.30mm` standard via drill floor and annular
    ring checks (`< 0.075mm` error, `< 0.13mm` warning).
9.  `PCB_BOARD_EDGE_CLEARANCE`: Copper pads/vias/tracks outside the board outline
    or closer than `0.30mm` to the board edge.
10. `PCB_COMPONENT_COURTYARD_OVERLAP`: Same-layer component pad hulls overlapping.
11. `PCB_MOUNTING_HOLE_COLLISION`: Duplicate/overlapping mounting holes or holes
    hitting component pads (`< 0.50mm`).
12. `PCB_CRYSTAL_LOAD_CAP_TOO_FAR`: Crystal load capacitors stranded away from
    their crystal (`> 6.5mm` warn, `> 10.0mm` error).
13. `PCB_EDGE_CONNECTOR_NOT_AT_EDGE`: Edge-mating connectors (USB-C, jacks, SD)
    buried `> 4.5mm` inside the board outline.
14. `PCB_SILKSCREEN_OUT_OF_BOARD`: Silkscreen text clipped outside board outline.
15. `PCB_ACUTE_TRACE_BEND` / `PCB_RIGHT_ANGLE_TRACE_BEND`: Free-standing acute
    (`< 85°`, acid-trap ERROR) or 90° right-angle (`85°..95°`, WARNING) trace
    bends outside pads/vias; standard 135° obtuse miter bends pass cleanly.

Optional schematic cross-check (`--schematic`) additionally verifies Schematic <->
PCB component parity and suggests functional PCB placement rooms.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
import re
import tempfile
from typing import Any

from pinsync_eda.extractors.lceda_cli import (
    _run_cli,
    detect_eda_binary,
    resolve_live_session,
)
from pinsync_eda.ir import HardwareIR
from pinsync_eda.js_loader import render_js_template
from pinsync_eda.rules_loader import get_pcb_dfm_params

MIL_TO_MM = 0.0254

# JLCEDA Pro EPCB_LayerId constants
LAYER_TOP = 1
LAYER_BOTTOM = 2
LAYER_TOP_SILK = 3
LAYER_BOTTOM_SILK = 4
LAYER_BOARD_OUTLINE = 11
LAYER_MULTI = 12

_POWER_NET_RE = re.compile(
    r"^(?:VBUS|VBAT|VCC|VDD|VDDA|VDDD|VIN|VOUT|VSYS|AVDD|DVDD|IOVDD|3V3|3\.3V|5V|12V|1V8|2V5)(?:[_0-9A-Z]*)$",
    re.IGNORECASE,
)
_GND_NET_RE = re.compile(r"^(?:A|D|P)?GND\d*$|^VSS\d*$|^AGND$|^DGND$|^PGND$", re.IGNORECASE)
_EDGE_PART_RE = re.compile(
    r"(?:USB|TYPE[-_]?C|SW|KEY|BTN|JACK|AUDIO|RJ45|HDMI|SMA|ANT|SD|TF|SIM|CONN|HDR|PH2|XH|J\d+)",
    re.IGNORECASE,
)


def _mil_to_mm(v: float | int) -> float:
    return float(v) * MIL_TO_MM


@dataclass
class PcbComponent:
    designator: str
    name: str = ""
    footprint: str = ""
    layer: int = LAYER_TOP
    x_mm: float = 0.0
    y_mm: float = 0.0
    rotation: float = 0.0
    lcsc: str = ""
    width_mm: float = 0.0
    height_mm: float = 0.0
    id: str = ""


@dataclass
class PcbPad:
    component: str = ""
    number: str = ""
    net: str = ""
    layer: int = LAYER_TOP
    x_mm: float = 0.0
    y_mm: float = 0.0
    width_mm: float = 0.6
    height_mm: float = 0.6
    id: str = ""


@dataclass
class PcbVia:
    net: str = ""
    x_mm: float = 0.0
    y_mm: float = 0.0
    hole_mm: float = 0.3
    diameter_mm: float = 0.6
    id: str = ""


@dataclass
class PcbTrack:
    net: str = ""
    layer: int = LAYER_TOP
    start_x_mm: float = 0.0
    start_y_mm: float = 0.0
    end_x_mm: float = 0.0
    end_y_mm: float = 0.0
    width_mm: float = 0.25
    id: str = ""


@dataclass
class PcbSilkText:
    layer: int = LAYER_TOP_SILK
    text: str = ""
    x_mm: float = 0.0
    y_mm: float = 0.0
    height_mm: float = 1.0
    stroke_mm: float = 0.15
    rotation: float = 0.0
    id: str = ""


@dataclass
class PcbBoardOutline:
    min_x_mm: float
    min_y_mm: float
    max_x_mm: float
    max_y_mm: float

    @property
    def width_mm(self) -> float:
        return max(0.0, self.max_x_mm - self.min_x_mm)

    @property
    def height_mm(self) -> float:
        return max(0.0, self.max_y_mm - self.min_y_mm)


@dataclass
class PcbSnapshot:
    project_name: str
    pcb_name: str = "PCB1"
    source_kind: str = "offline"
    source_path: str = ""
    components: list[PcbComponent] = field(default_factory=list)
    pads: list[PcbPad] = field(default_factory=list)
    vias: list[PcbVia] = field(default_factory=list)
    tracks: list[PcbTrack] = field(default_factory=list)
    silk_texts: list[PcbSilkText] = field(default_factory=list)
    board_outline: PcbBoardOutline | None = None
    ratline_count: int = 0
    ratline_nets: list[str] = field(default_factory=list)
    drc_passed: bool = True
    drc_raw: list[Any] = field(default_factory=list)


@dataclass
class PcbAuditFinding:
    code: str
    severity: str  # ERROR | WARNING | INFO
    message: str
    location: str = ""
    suggestion: str = ""
    metric_mm: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PcbAuditReport:
    project_name: str
    pcb_name: str
    source_kind: str
    fab_profile: str
    passed: bool
    error_count: int
    warning_count: int
    board_size_mm: tuple[float, float] | None = None
    component_count: int = 0
    pad_count: int = 0
    via_count: int = 0
    track_count: int = 0
    silk_count: int = 0
    ratline_count: int = 0
    drc_count: int = 0
    findings: list[PcbAuditFinding] = field(default_factory=list)
    room_groups: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "pcb_name": self.pcb_name,
            "source_kind": self.source_kind,
            "fab_profile": self.fab_profile,
            "passed": self.passed,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "board_size_mm": list(self.board_size_mm) if self.board_size_mm else None,
            "stats": {
                "components": self.component_count,
                "pads": self.pad_count,
                "vias": self.via_count,
                "tracks": self.track_count,
                "silk_texts": self.silk_count,
                "ratlines": self.ratline_count,
                "drc_violations": self.drc_count,
            },
            "findings": [f.to_dict() for f in self.findings],
            "room_groups": self.room_groups,
        }

    def to_markdown(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        size_str = (
            f"{self.board_size_mm[0]:.1f} x {self.board_size_mm[1]:.1f} mm"
            if self.board_size_mm
            else "N/A (no board outline)"
        )
        lines = [
            f"# PinSync-EDA PCB DFM & Placement Audit ({status})",
            f"- **Project**: `{self.project_name}` | **PCB**: `{self.pcb_name}` | **Profile**: `{self.fab_profile}`",
            f"- **Board Size**: `{size_str}` | **Parts**: `{self.component_count}` | **Pads**: `{self.pad_count}` | **Vias**: `{self.via_count}` | **Tracks**: `{self.track_count}`",
            f"- **Summary**: `{self.error_count}` errors, `{self.warning_count}` warnings (DRC: `{self.drc_count}`, Unrouted Ratlines: `{self.ratline_count}`)",
            "",
        ]
        if not self.findings:
            lines.append("All 15 PCB DFM, placement, routing-angle, silkscreen, and clearance checks passed with 0 issues.")
        else:
            lines.append("| Severity | Code | Location | Details | Recommendation |")
            lines.append("|---|---|---|---|---|")
            for f in self.findings:
                lines.append(
                    f"| `{f.severity}` | `{f.code}` | `{f.location or '-'}` | {f.message} | {f.suggestion or '-'} |"
                )
        if self.room_groups:
            lines.append("")
            lines.append("## Suggested PCB Placement Rooms (from Schematic)")
            for rg in self.room_groups:
                lines.append(f"- **{rg['room']}**: {', '.join(rg['designators'])}")
        return "\n".join(lines) + "\n"


def _format_drc_obj(obj: Any) -> str:
    if isinstance(obj, dict):
        tn = str(obj.get("typeName") or "").strip()
        sf = str(obj.get("suffix") or obj.get("name") or "").strip()
        return f"{tn} {sf}".strip() or str(obj)
    return str(obj or "").strip()


def _flatten_pcb_drc_tree(drc_raw: list[Any]) -> list[dict[str, str]]:
    """Flatten JLCEDA Pro `pcb_Drc.check(true, false, true)` grouped category tree."""
    flat: list[dict[str, str]] = []

    def walk(node: Any, parent_rule: str = "") -> None:
        if node is None:
            return
        if isinstance(node, str):
            flat.append({"rule": parent_rule or "PCB_DRC", "message": node})
            return
        if isinstance(node, list):
            for item in node:
                walk(item, parent_rule)
            return
        if isinstance(node, dict):
            nested = None
            for key in ("list", "children", "errors", "items", "violations"):
                val = node.get(key)
                if isinstance(val, list) and val:
                    nested = val
                    break
            if nested is not None:
                # Top-level category carries `name` (e.g. "Connection Error"); nested net-group carries net name.
                next_rule = parent_rule or str(
                    node.get("errorType") or node.get("rule") or node.get("name") or node.get("title") or "PCB_DRC"
                )
                for child in nested:
                    walk(child, next_rule)
                return

            rule = str(
                node.get("errorType")
                or node.get("rule")
                or parent_rule
                or node.get("name")
                or node.get("title")
                or "PCB_DRC"
            )
            obj1_str = _format_drc_obj(node.get("obj1"))
            obj2_str = _format_drc_obj(node.get("obj2"))
            expl = node.get("explanation")
            msg = ""
            if isinstance(expl, dict) and expl.get("str"):
                msg = str(expl["str"])
                if obj1_str:
                    msg = msg.replace("{obj1}", obj1_str)
                if obj2_str:
                    msg = msg.replace("{obj2}", obj2_str)
            if not msg:
                msg = str(
                    node.get("message")
                    or node.get("description")
                    or node.get("detail")
                    or (f"{obj1_str} <-> {obj2_str}" if obj1_str and obj2_str else obj1_str)
                    or rule
                )
            flat.append({"rule": rule, "message": msg, "net": str(node.get("net") or "")})

    walk(drc_raw)
    return flat


def _is_power_net(net: str) -> bool:
    return bool(_POWER_NET_RE.match(net.strip()))


def _is_gnd_net(net: str) -> bool:
    return bool(_GND_NET_RE.match(net.strip()))


def _is_mcu_or_ic(comp: PcbComponent) -> bool:
    des = comp.designator.upper()
    blob = f"{comp.name} {comp.footprint}".upper()
    if des.startswith("U"):
        return True
    return any(tok in blob for tok in ("ESP32", "STM32", "RP2040", "ATMEGA", "NRF52", "LQFP", "QFN", "WROOM"))


def _is_mcu_component(comp: PcbComponent, pads_by_comp: dict[str, list[PcbPad]]) -> bool:
    """Distinguish true MCUs (STM32/ESP32/RP2040/high-pin-count U*) from LDOs/sensors."""
    blob = f"{comp.name} {comp.footprint}".upper()
    if any(tok in blob for tok in ("AMS1117", "LDO", "TP4056", "BME280", "BMP280", "W25Q", "MAX485", "CH340")):
        return False
    if any(tok in blob for tok in ("ESP32", "STM32", "RP2040", "ATMEGA", "NRF52", "CH32", "GD32", "PIC", "MCU")):
        return True
    return comp.designator.upper().startswith("U") and len(pads_by_comp.get(comp.designator, [])) >= 16


def _is_decoupling_cap(comp: PcbComponent, comp_pads: list[PcbPad]) -> tuple[bool, str]:
    """Return (True, rail_net) if component is a capacitor bridging a power rail and GND."""
    if not comp.designator.upper().startswith("C"):
        return False, ""
    nets = {p.net.strip() for p in comp_pads if p.net.strip()}
    pwr = [n for n in nets if _is_power_net(n)]
    gnd = [n for n in nets if _is_gnd_net(n)]
    if pwr and gnd:
        return True, pwr[0]
    return False, ""


def _is_crystal(comp: PcbComponent) -> bool:
    des = comp.designator.upper()
    blob = f"{comp.name} {comp.footprint}".upper()
    return des.startswith(("Y", "X")) and not des.startswith("XH") or any(
        tok in blob for tok in ("XTAL", "CRYSTAL", "MHZ", "32.768", "3225", "HC-49")
    )


def _rect_distance(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    """Euclidean distance between two axis-aligned rectangles (0.0 if touching or overlapping)."""
    dx = max(0.0, max(a[0] - b[2], b[0] - a[2]))
    dy = max(0.0, max(a[1] - b[3], b[1] - a[3]))
    return math.hypot(dx, dy)


def _silk_bbox(st: PcbSilkText) -> tuple[float, float, float, float]:
    """Approximate axis-aligned bounding box of a PCB silkscreen string in mm."""
    chars = max(1, len(st.text.strip()))
    w = chars * st.height_mm * 0.65
    h = st.height_mm
    rot = abs(st.rotation % 180.0)
    if 45.0 <= rot <= 135.0:
        w, h = h, w
    return (st.x_mm - w / 2.0, st.y_mm - h / 2.0, st.x_mm + w / 2.0, st.y_mm + h / 2.0)


def _component_courtyard(comp: PcbComponent, comp_pads: list[PcbPad]) -> tuple[float, float, float, float] | None:
    if comp.width_mm > 0 and comp.height_mm > 0:
        return (
            comp.x_mm - comp.width_mm / 2.0,
            comp.y_mm - comp.height_mm / 2.0,
            comp.x_mm + comp.width_mm / 2.0,
            comp.y_mm + comp.height_mm / 2.0,
        )
    if not comp_pads:
        return None
    min_x = min(p.x_mm - p.width_mm / 2.0 for p in comp_pads)
    min_y = min(p.y_mm - p.height_mm / 2.0 for p in comp_pads)
    max_x = max(p.x_mm + p.width_mm / 2.0 for p in comp_pads)
    max_y = max(p.y_mm + p.height_mm / 2.0 for p in comp_pads)
    return (min_x, min_y, max_x, max_y)


def _extract_outline_from_points(pts_mm: list[tuple[float, float]]) -> PcbBoardOutline | None:
    if len(pts_mm) < 2:
        return None
    xs = [p[0] for p in pts_mm]
    ys = [p[1] for p in pts_mm]
    if max(xs) - min(xs) < 1.0 or max(ys) - min(ys) < 1.0:
        return None
    return PcbBoardOutline(min_x_mm=min(xs), min_y_mm=min(ys), max_x_mm=max(xs), max_y_mm=max(ys))


def snapshot_from_live_payload(payload: dict[str, Any], *, source_path: str = "live://pcb") -> PcbSnapshot:
    """Convert raw JLCEDA Pro `pcb_audit.js` JSON output (in mil) into a normalized mm `PcbSnapshot`."""
    scale = MIL_TO_MM if str(payload.get("units", "mil")).lower() == "mil" else 1.0

    components: list[PcbComponent] = []
    for c in payload.get("components", []) or []:
        components.append(
            PcbComponent(
                id=str(c.get("id", "")),
                designator=str(c.get("designator", "")),
                name=str(c.get("name", "")),
                footprint=str(c.get("footprint", "")),
                layer=int(c.get("layer", LAYER_TOP)),
                x_mm=float(c.get("xMil", c.get("x_mm", 0.0))) * (scale if "xMil" in c else 1.0),
                y_mm=float(c.get("yMil", c.get("y_mm", 0.0))) * (scale if "yMil" in c else 1.0),
                rotation=float(c.get("rotation", 0.0)),
                lcsc=str(c.get("lcsc", "")),
                width_mm=float(c.get("width_mm", 0.0)),
                height_mm=float(c.get("height_mm", 0.0)),
            )
        )

    pads: list[PcbPad] = []
    for p in payload.get("pads", []) or []:
        pads.append(
            PcbPad(
                id=str(p.get("id", "")),
                component=str(p.get("component", "")),
                number=str(p.get("number", "")),
                net=str(p.get("net", "")),
                layer=int(p.get("layer", LAYER_TOP)),
                x_mm=float(p.get("xMil", p.get("x_mm", 0.0))) * (scale if "xMil" in p else 1.0),
                y_mm=float(p.get("yMil", p.get("y_mm", 0.0))) * (scale if "yMil" in p else 1.0),
                width_mm=float(p.get("widthMil", p.get("width_mm", 0.6))) * (scale if "widthMil" in p else 1.0),
                height_mm=float(p.get("heightMil", p.get("height_mm", 0.6))) * (scale if "heightMil" in p else 1.0),
            )
        )

    vias: list[PcbVia] = []
    for v in payload.get("vias", []) or []:
        vias.append(
            PcbVia(
                id=str(v.get("id", "")),
                net=str(v.get("net", "")),
                x_mm=float(v.get("xMil", v.get("x_mm", 0.0))) * (scale if "xMil" in v else 1.0),
                y_mm=float(v.get("yMil", v.get("y_mm", 0.0))) * (scale if "yMil" in v else 1.0),
                hole_mm=float(v.get("holeMil", v.get("hole_mm", 0.3))) * (scale if "holeMil" in v else 1.0),
                diameter_mm=float(v.get("diameterMil", v.get("diameter_mm", 0.6)))
                * (scale if "diameterMil" in v else 1.0),
            )
        )

    tracks: list[PcbTrack] = []
    for t in payload.get("tracks", []) or []:
        tracks.append(
            PcbTrack(
                id=str(t.get("id", "")),
                net=str(t.get("net", "")),
                layer=int(t.get("layer", LAYER_TOP)),
                start_x_mm=float(t.get("startXMil", t.get("start_x_mm", 0.0))) * (scale if "startXMil" in t else 1.0),
                start_y_mm=float(t.get("startYMil", t.get("start_y_mm", 0.0))) * (scale if "startYMil" in t else 1.0),
                end_x_mm=float(t.get("endXMil", t.get("end_x_mm", 0.0))) * (scale if "endXMil" in t else 1.0),
                end_y_mm=float(t.get("endYMil", t.get("end_y_mm", 0.0))) * (scale if "endYMil" in t else 1.0),
                width_mm=float(t.get("widthMil", t.get("width_mm", 0.25))) * (scale if "widthMil" in t else 1.0),
            )
        )

    silk_texts: list[PcbSilkText] = []
    for s in payload.get("silkTexts", payload.get("silk_texts", [])) or []:
        silk_texts.append(
            PcbSilkText(
                id=str(s.get("id", "")),
                layer=int(s.get("layer", LAYER_TOP_SILK)),
                text=str(s.get("text", "")),
                x_mm=float(s.get("xMil", s.get("x_mm", 0.0))) * (scale if "xMil" in s else 1.0),
                y_mm=float(s.get("yMil", s.get("y_mm", 0.0))) * (scale if "yMil" in s else 1.0),
                height_mm=float(s.get("fontSizeMil", s.get("height_mm", 1.0))) * (scale if "fontSizeMil" in s else 1.0),
                stroke_mm=float(s.get("lineWidthMil", s.get("stroke_mm", 0.15)))
                * (scale if "lineWidthMil" in s else 1.0),
                rotation=float(s.get("rotation", 0.0)),
            )
        )

    outline: PcbBoardOutline | None = None
    if isinstance(payload.get("board_outline"), dict):
        bo = payload["board_outline"]
        outline = PcbBoardOutline(
            min_x_mm=float(bo["min_x_mm"]),
            min_y_mm=float(bo["min_y_mm"]),
            max_x_mm=float(bo["max_x_mm"]),
            max_y_mm=float(bo["max_y_mm"]),
        )
    else:
        raw_pts = payload.get("outlinePointsMil", []) or []
        pts_mm = [(float(pt[0]) * scale, float(pt[1]) * scale) for pt in raw_pts if isinstance(pt, (list, tuple)) and len(pt) >= 2]
        outline = _extract_outline_from_points(pts_mm)

    rat_sample = payload.get("ratlineSample", payload.get("ratline_nets", [])) or []
    rat_nets = [
        str(it.get("net", "")) if isinstance(it, dict) else str(it)
        for it in rat_sample
        if (it.get("net") if isinstance(it, dict) else it)
    ]

    return PcbSnapshot(
        project_name=str(payload.get("projectName", payload.get("project_name", "Unknown"))),
        pcb_name=str(payload.get("pcbName", payload.get("pcb_name", "PCB1"))),
        source_kind=str(payload.get("source_kind", "lceda-live")),
        source_path=source_path,
        components=components,
        pads=pads,
        vias=vias,
        tracks=tracks,
        silk_texts=silk_texts,
        board_outline=outline,
        ratline_count=int(payload.get("ratlineCount", payload.get("ratline_count", 0))),
        ratline_nets=rat_nets,
        drc_passed=bool(payload.get("drcPassed", payload.get("drc_passed", True))),
        drc_raw=list(payload.get("drcRaw", payload.get("drc_raw", [])) or []),
    )


def _extract_poly_coords_mil(path_obj: Any) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            i = 0
            while i < len(node):
                item = node[i]
                if isinstance(item, list):
                    if len(item) == 2 and all(isinstance(v, (int, float)) for v in item):
                        pts.append((float(item[0]), float(item[1])))
                    else:
                        walk(item)
                    i += 1
                elif isinstance(item, (int, float)) and i + 1 < len(node) and isinstance(node[i + 1], (int, float)):
                    pts.append((float(item), float(node[i + 1])))
                    i += 2
                else:
                    i += 1

    walk(path_obj)
    return pts


def parse_epcb2_text(
    text: str,
    *,
    project_name: str = "OfflinePCB",
    pcb_name: str = "PCB1",
    source_path: str = "",
) -> PcbSnapshot:
    """Offline zero-dep parser for JLCEDA Pro `.epcb2` JSON-lines PCB files (units: mil -> mm)."""
    comp_by_id: dict[str, PcbComponent] = {}
    attrs_by_parent: dict[str, dict[str, str]] = {}
    pads: list[PcbPad] = []
    vias: list[PcbVia] = []
    tracks: list[PcbTrack] = []
    silk_texts: list[PcbSilkText] = []
    outline_pts_mm: list[tuple[float, float]] = []

    for raw in text.splitlines():
        s = raw.strip()
        if not s or not s.startswith("["):
            continue
        try:
            rec = json.loads(s)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, list) or len(rec) < 2:
            continue
        kind = str(rec[0]).upper()

        if kind == "COMPONENT" and len(rec) >= 8:
            cid = str(rec[1])
            layer = int(rec[3]) if isinstance(rec[3], (int, float)) else LAYER_TOP
            x_mil = float(rec[5]) if isinstance(rec[5], (int, float)) else 0.0
            y_mil = float(rec[6]) if isinstance(rec[6], (int, float)) else 0.0
            angle = float(rec[7]) if isinstance(rec[7], (int, float)) else 0.0
            attrs = rec[8] if len(rec) > 8 and isinstance(rec[8], dict) else {}
            comp_by_id[cid] = PcbComponent(
                id=cid,
                designator=str(attrs.get("Designator", "")),
                name=str(attrs.get("DeviceName", attrs.get("Name", ""))),
                footprint=str(attrs.get("Footprints", "")),
                layer=layer,
                x_mm=_mil_to_mm(x_mil),
                y_mm=_mil_to_mm(y_mil),
                rotation=angle,
                lcsc=str(attrs.get("Supplier Part", "")),
            )
        elif kind == "ATTR" and len(rec) >= 6:
            parent_id = str(rec[2] or "")
            key = str(rec[4] or "")
            val = str(rec[5] or "")
            if parent_id and key:
                attrs_by_parent.setdefault(parent_id, {})[key] = val
        elif kind == "PAD" and len(rec) >= 10:
            pid = str(rec[1])
            layer = int(rec[4]) if isinstance(rec[4], (int, float)) else LAYER_TOP
            net = str(rec[6] or "")
            num = str(rec[7] or "")
            x_mil = float(rec[8]) if isinstance(rec[8], (int, float)) else 0.0
            y_mil = float(rec[9]) if isinstance(rec[9], (int, float)) else 0.0
            w_mil, h_mil = 24.0, 24.0
            for item in rec[10:]:
                if isinstance(item, list) and len(item) >= 3 and isinstance(item[1], (int, float)):
                    w_mil = float(item[1])
                    h_mil = float(item[2]) if isinstance(item[2], (int, float)) else w_mil
                    break
            parent_id = str(rec[2] or "")
            pads.append(
                PcbPad(
                    id=pid,
                    component=parent_id,
                    number=num,
                    net=net,
                    layer=layer,
                    x_mm=_mil_to_mm(x_mil),
                    y_mm=_mil_to_mm(y_mil),
                    width_mm=_mil_to_mm(w_mil),
                    height_mm=_mil_to_mm(h_mil),
                )
            )
        elif kind == "VIA" and len(rec) >= 10:
            vid = str(rec[1])
            net = str(rec[4] or "")
            x_mil = float(rec[6]) if isinstance(rec[6], (int, float)) else 0.0
            y_mil = float(rec[7]) if isinstance(rec[7], (int, float)) else 0.0
            hole_mil = float(rec[8]) if isinstance(rec[8], (int, float)) else 12.0
            dia_mil = float(rec[9]) if isinstance(rec[9], (int, float)) else 24.0
            vias.append(
                PcbVia(
                    id=vid,
                    net=net,
                    x_mm=_mil_to_mm(x_mil),
                    y_mm=_mil_to_mm(y_mil),
                    hole_mm=_mil_to_mm(hole_mil),
                    diameter_mm=_mil_to_mm(dia_mil),
                )
            )
        elif kind == "LINE" and len(rec) >= 11:
            lid = str(rec[1])
            layer = int(rec[4]) if isinstance(rec[4], (int, float)) else LAYER_TOP
            net = str(rec[6] or "")
            sx = float(rec[7]) if isinstance(rec[7], (int, float)) else 0.0
            sy = float(rec[8]) if isinstance(rec[8], (int, float)) else 0.0
            ex = float(rec[9]) if isinstance(rec[9], (int, float)) else 0.0
            ey = float(rec[10]) if isinstance(rec[10], (int, float)) else 0.0
            w_mil = float(rec[11]) if len(rec) > 11 and isinstance(rec[11], (int, float)) else 10.0
            if layer == LAYER_BOARD_OUTLINE:
                outline_pts_mm.append((_mil_to_mm(sx), _mil_to_mm(sy)))
                outline_pts_mm.append((_mil_to_mm(ex), _mil_to_mm(ey)))
            elif layer in (LAYER_TOP, LAYER_BOTTOM) or 15 <= layer <= 22:
                tracks.append(
                    PcbTrack(
                        id=lid,
                        net=net,
                        layer=layer,
                        start_x_mm=_mil_to_mm(sx),
                        start_y_mm=_mil_to_mm(sy),
                        end_x_mm=_mil_to_mm(ex),
                        end_y_mm=_mil_to_mm(ey),
                        width_mm=_mil_to_mm(w_mil),
                    )
                )
        elif kind == "POLY" and len(rec) >= 9:
            layer = int(rec[4]) if isinstance(rec[4], (int, float)) else 0
            if layer == LAYER_BOARD_OUTLINE:
                for pt in _extract_poly_coords_mil(rec[8]):
                    outline_pts_mm.append((_mil_to_mm(pt[0]), _mil_to_mm(pt[1])))
        elif kind == "STRING" and len(rec) >= 11:
            sid = str(rec[1])
            layer = int(rec[4]) if isinstance(rec[4], (int, float)) else 0
            if layer in (LAYER_TOP_SILK, LAYER_BOTTOM_SILK):
                x_mil = float(rec[6]) if isinstance(rec[6], (int, float)) else 0.0
                y_mil = float(rec[7]) if isinstance(rec[7], (int, float)) else 0.0
                txt = str(rec[8] or "").strip()
                fsize = float(rec[10]) if isinstance(rec[10], (int, float)) else 40.0
                stroke = float(rec[11]) if len(rec) > 11 and isinstance(rec[11], (int, float)) else 6.0
                rot = float(rec[15]) if len(rec) > 15 and isinstance(rec[15], (int, float)) else 0.0
                if txt:
                    silk_texts.append(
                        PcbSilkText(
                            id=sid,
                            layer=layer,
                            text=txt,
                            x_mm=_mil_to_mm(x_mil),
                            y_mm=_mil_to_mm(y_mil),
                            height_mm=_mil_to_mm(fsize),
                            stroke_mm=_mil_to_mm(stroke),
                            rotation=rot,
                        )
                    )

    # Resolve ATTR records onto parent components & map pad parent ids to designators
    for cid, amap in attrs_by_parent.items():
        if cid in comp_by_id:
            c = comp_by_id[cid]
            if not c.designator and amap.get("Designator"):
                c.designator = amap["Designator"]
            if not c.name and (amap.get("Name") or amap.get("Value")):
                c.name = amap.get("Name") or amap.get("Value", "")
            if not c.lcsc and amap.get("Supplier Part"):
                c.lcsc = amap["Supplier Part"]
    for pad in pads:
        if pad.component in comp_by_id and comp_by_id[pad.component].designator:
            pad.component = comp_by_id[pad.component].designator

    return PcbSnapshot(
        project_name=project_name,
        pcb_name=pcb_name,
        source_kind="epcb2",
        source_path=source_path,
        components=list(comp_by_id.values()),
        pads=pads,
        vias=vias,
        tracks=tracks,
        silk_texts=silk_texts,
        board_outline=_extract_outline_from_points(outline_pts_mm),
    )


def load_pcb_snapshot(source: str | Path, *, pcb_name: str | None = None) -> PcbSnapshot:
    """Load a `PcbSnapshot` offline from an `.eprj3` folder, `.epcb2` file, or `.json` snapshot."""
    p = Path(source)
    if not p.exists():
        raise FileNotFoundError(f"PCB source not found: {source}")
    if p.is_file() and p.suffix.lower() == ".json":
        data = json.loads(p.read_text(encoding="utf-8"))
        data.setdefault("source_kind", "pcb-json")
        return snapshot_from_live_payload(data, source_path=str(p))
    if p.is_file() and p.suffix.lower() == ".epcb2":
        return parse_epcb2_text(
            p.read_text(encoding="utf-8", errors="replace"),
            project_name=p.parent.name,
            pcb_name=p.stem,
            source_path=str(p),
        )
    if p.is_dir():
        epcbs = sorted(p.rglob("*.epcb2"))
        if not epcbs:
            raise FileNotFoundError(f"No .epcb2 PCB file found inside project directory: {p}")
        chosen = epcbs[0]
        if pcb_name:
            needle = pcb_name.strip().lower()
            for cand in epcbs:
                if needle in cand.stem.lower():
                    chosen = cand
                    break
        return parse_epcb2_text(
            chosen.read_text(encoding="utf-8", errors="replace"),
            project_name=p.name,
            pcb_name=chosen.stem,
            source_path=str(chosen),
        )
    raise ValueError(f"Unsupported PCB source format: {p}")


def _suggest_pcb_rooms_from_schematic(sch_ir: HardwareIR) -> list[dict[str, Any]]:
    """Group schematic components into functional PCB placement rooms using both roles and net connectivity."""
    rooms: dict[str, list[str]] = {
        "1. Power & Regulation": [],
        "2. MCU Core & Decoupling": [],
        "3. Clock & Boot Memory": [],
        "4. Connectors & Debug": [],
        "5. Peripherals & Drivers": [],
    }
    nets_by_des: dict[str, set[str]] = {}
    for net in sch_ir.nets:
        n_up = net.name.strip().upper()
        for ep in net.endpoints:
            nets_by_des.setdefault(ep.designator.strip(), set()).add(n_up)

    for comp in sch_ir.components:
        des = comp.designator.strip()
        if not des:
            continue
        blob = f"{comp.name} {comp.device} {comp.role}".upper()
        cnets = nets_by_des.get(des, set())
        if any(k in blob for k in ("AMS1117", "LDO", "TP4056", "TYPE-C", "USB_C", "BUCK", "REG")) or any(
            n in cnets for n in ("VBUS_5V", "VBUS", "CC1", "CC2", "VBAT")
        ):
            rooms["1. Power & Regulation"].append(des)
        elif comp.role == "mcu" or any(k in blob for k in ("ESP32", "STM32", "RP2040")):
            rooms["2. MCU Core & Decoupling"].append(des)
        elif des.startswith(("Y", "X")) or any(k in blob for k in ("XTAL", "CRYSTAL", "W25Q", "FLASH")) or any(
            n in cnets or n.startswith("QSPI_") for n in ("OSC_IN", "OSC_OUT", "XIN", "XOUT", "XOUT_XTAL")
        ):
            rooms["3. Clock & Boot Memory"].append(des)
        elif any(n in cnets for n in ("NRST", "ESP_EN", "MCU_RUN", "BOOT0")) or (
            des.startswith("C") and any(_is_power_net(n) for n in cnets) and any(_is_gnd_net(n) for n in cnets)
        ):
            rooms["2. MCU Core & Decoupling"].append(des)
        elif comp.role == "connector" or des.startswith(("J", "SW", "H")):
            rooms["4. Connectors & Debug"].append(des)
        else:
            rooms["5. Peripherals & Drivers"].append(des)
    return [{"room": k, "designators": sorted(v)} for k, v in rooms.items() if v]


def _audit_trace_bend_angles(
    snapshot: PcbSnapshot,
    cfg: dict[str, Any],
) -> list[PcbAuditFinding]:
    """Rule 15: Detect free-standing acute (< 85 deg) acid-trap bends and 90-deg bends.

    Standard 135-deg obtuse miter bends (45-deg chamfer / trapezoid transitions) and
    branches anchored directly on copper pads or vias are accepted with 0 false positives.
    """
    if len(snapshot.tracks) < 2:
        return []

    acute_err_deg = float(cfg.get("acuteBendErrorDeg", 85.0))
    right_warn_deg = float(cfg.get("rightAngleWarnDeg", 95.0))
    merge_tol_mm = 0.03
    cell_mm = 0.05
    pad_margin_mm = 0.15

    # Spatial grouping of connected track endpoints per (layer, net)
    # node_records[(layer, net_key)] -> list of [x, y, [(ux, uy), ...]]
    node_records: dict[tuple[int, str], list[list[Any]]] = {}
    node_grid: dict[tuple[int, str, int, int], list[int]] = {}

    def _add_endpoint(layer: int, net_key: str, x: float, y: float, dx: float, dy: float) -> None:
        seg_len = math.hypot(dx, dy)
        if seg_len < 0.05:
            return
        ux, uy = dx / seg_len, dy / seg_len
        group_key = (layer, net_key)
        nodes = node_records.setdefault(group_key, [])
        cx = int(math.floor(x / cell_mm))
        cy = int(math.floor(y / cell_mm))
        found_idx = -1
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                for idx in node_grid.get((layer, net_key, gx, gy), ()):
                    nx, ny = nodes[idx][0], nodes[idx][1]
                    if math.hypot(x - nx, y - ny) <= merge_tol_mm:
                        found_idx = idx
                        break
                if found_idx >= 0:
                    break
            if found_idx >= 0:
                break
        if found_idx >= 0:
            nodes[found_idx][2].append((ux, uy))
        else:
            new_idx = len(nodes)
            nodes.append([x, y, [(ux, uy)]])
            node_grid.setdefault((layer, net_key, cx, cy), []).append(new_idx)

    for tr in snapshot.tracks:
        dx = tr.end_x_mm - tr.start_x_mm
        dy = tr.end_y_mm - tr.start_y_mm
        if math.hypot(dx, dy) < 0.05:
            continue
        net_key = tr.net.strip().upper()
        _add_endpoint(tr.layer, net_key, tr.start_x_mm, tr.start_y_mm, dx, dy)
        _add_endpoint(tr.layer, net_key, tr.end_x_mm, tr.end_y_mm, -dx, -dy)

    # Pre-index pads by copper layer and vias for fast pad/via vertex exclusion
    pads_by_layer: dict[int, list[tuple[float, float, float, float]]] = {}
    multi_pads: list[tuple[float, float, float, float]] = []
    for p in snapshot.pads:
        hw = max(0.1, p.width_mm / 2.0) + pad_margin_mm
        hh = max(0.1, p.height_mm / 2.0) + pad_margin_mm
        box = (p.x_mm - hw, p.y_mm - hh, p.x_mm + hw, p.y_mm + hh)
        if p.layer == LAYER_MULTI:
            multi_pads.append(box)
        else:
            pads_by_layer.setdefault(p.layer, []).append(box)

    via_circles = [
        (v.x_mm, v.y_mm, max(0.15, v.diameter_mm / 2.0) + pad_margin_mm)
        for v in snapshot.vias
    ]

    def _on_pad_or_via(layer: int, x: float, y: float) -> bool:
        for bx0, by0, bx1, by1 in pads_by_layer.get(layer, ()):
            if bx0 <= x <= bx1 and by0 <= y <= by1:
                return True
        for bx0, by0, bx1, by1 in multi_pads:
            if bx0 <= x <= bx1 and by0 <= y <= by1:
                return True
        for vx, vy, vr in via_circles:
            if math.hypot(x - vx, y - vy) <= vr:
                return True
        return False

    acute_hits: list[tuple[float, int, str, float, float, bool]] = []
    right_hits: list[tuple[float, int, str, float, float]] = []

    for (layer, net_key), nodes in node_records.items():
        for x, y, vecs in nodes:
            if len(vecs) < 2:
                continue
            if _on_pad_or_via(layer, x, y):
                continue
            if len(vecs) == 2:
                (ux1, uy1), (ux2, uy2) = vecs
                cos_val = max(-1.0, min(1.0, ux1 * ux2 + uy1 * uy2))
                ang = math.degrees(math.acos(cos_val))
                if 2.0 < ang < acute_err_deg - 1e-4:
                    acute_hits.append((ang, layer, net_key, x, y, False))
                elif acute_err_deg - 1e-4 <= ang <= right_warn_deg + 1e-4:
                    right_hits.append((ang, layer, net_key, x, y))
            else:
                # Multi-way T/Y junction: allow 90-deg T-junctions, flag acute (<85 deg) acid-trap branches
                worst_acute = 180.0
                for i in range(len(vecs)):
                    ux1, uy1 = vecs[i]
                    for j in range(i + 1, len(vecs)):
                        ux2, uy2 = vecs[j]
                        cos_val = max(-1.0, min(1.0, ux1 * ux2 + uy1 * uy2))
                        ang = math.degrees(math.acos(cos_val))
                        if 2.0 < ang < acute_err_deg - 1e-4 and ang < worst_acute:
                            worst_acute = ang
                if worst_acute < acute_err_deg:
                    acute_hits.append((worst_acute, layer, net_key, x, y, True))

    findings: list[PcbAuditFinding] = []
    for ang, layer, net_key, x, y, is_junction in acute_hits[:10]:
        kind = "Y-junction" if is_junction else "trace bend"
        net_label = net_key or f"L{layer}"
        findings.append(
            PcbAuditFinding(
                code="PCB_ACUTE_TRACE_BEND",
                severity="ERROR",
                location=f"{net_label} @ L{layer}({x:.1f},{y:.1f}mm)",
                message=f"Acute {ang:.1f}° {kind} on net '{net_label}' (layer L{layer}) risks copper acid-trap during etching (< {acute_err_deg:.0f}°).",
                suggestion="Replace acute corner with a 135° obtuse miter bend (45° chamfer) or curved arc.",
                metric_mm=round(ang, 1),
            )
        )
    if len(acute_hits) > 10:
        findings.append(
            PcbAuditFinding(
                code="PCB_ACUTE_TRACE_BEND",
                severity="ERROR",
                location="TRACK_ANGLES",
                message=f"... plus {len(acute_hits) - 10} additional acute (< {acute_err_deg:.0f}°) trace bend(s) ({len(acute_hits)} total).",
                suggestion="Re-route sharp acute bends using 135° obtuse transitions across all copper layers.",
            )
        )

    for ang, layer, net_key, x, y in right_hits[:10]:
        net_label = net_key or f"L{layer}"
        findings.append(
            PcbAuditFinding(
                code="PCB_RIGHT_ANGLE_TRACE_BEND",
                severity="WARNING",
                location=f"{net_label} @ L{layer}({x:.1f},{y:.1f}mm)",
                message=f"Right-angle ({ang:.1f}°) trace bend on net '{net_label}' (layer L{layer}); prefer two 135° obtuse bends.",
                suggestion="Chamfer 90° corner with a 45° miter segment (135° trapezoid transition) or arc for cleaner impedance/DFM.",
                metric_mm=round(ang, 1),
            )
        )
    if len(right_hits) > 10:
        findings.append(
            PcbAuditFinding(
                code="PCB_RIGHT_ANGLE_TRACE_BEND",
                severity="WARNING",
                location="TRACK_ANGLES",
                message=f"... plus {len(right_hits) - 10} additional 90° right-angle trace bend(s) ({len(right_hits)} total).",
                suggestion="Chamfer 90° bends into 135° obtuse miter corners.",
            )
        )

    return findings


def audit_pcb_snapshot(
    snapshot: PcbSnapshot,
    *,
    dfm_overrides: dict[str, Any] | None = None,
    schematic_ir: HardwareIR | None = None,
) -> PcbAuditReport:
    """Run all 15 deterministic PCB DFM, placement, routing-angle, silkscreen, and DRC checks."""
    cfg = get_pcb_dfm_params(overrides=dfm_overrides)
    findings: list[PcbAuditFinding] = []

    # Rule 1: Native JLCEDA PCB DRC (grouped concisely by rule category)
    flat_drc = _flatten_pcb_drc_tree(snapshot.drc_raw)
    if flat_drc:
        grouped_drc: dict[str, list[dict[str, str]]] = {}
        for item in flat_drc:
            grouped_drc.setdefault(item["rule"], []).append(item)
        for rule_name, items in grouped_drc.items():
            for sample in items[:3]:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_DRC_VIOLATION",
                        severity="ERROR",
                        location=rule_name,
                        message=f"Native PCB DRC ({rule_name}): {sample['message']}",
                        suggestion="Resolve DRC clearance/connection violation in JLCEDA Pro PCB editor.",
                    )
                )
            if len(items) > 3:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_DRC_VIOLATION",
                        severity="ERROR",
                        location=rule_name,
                        message=f"... plus {len(items) - 3} additional '{rule_name}' DRC violation(s) ({len(items)} total).",
                        suggestion="Open JLCEDA Pro DRC panel to inspect and resolve all items in this category.",
                    )
                )
    elif not snapshot.drc_passed:
        findings.append(
            PcbAuditFinding(
                code="PCB_DRC_VIOLATION",
                severity="ERROR",
                location="PCB_DRC",
                message="Native JLCEDA PCB DRC check returned false.",
                suggestion="Run DRC panel in JLCEDA Pro and resolve reported violations.",
            )
        )

    # Rule 2: Unrouted ratlines
    if snapshot.ratline_count > 0:
        nets_preview = ", ".join(sorted(set(snapshot.ratline_nets))[:6])
        extra = f" (nets: {nets_preview})" if nets_preview else ""
        findings.append(
            PcbAuditFinding(
                code="PCB_UNROUTED_RATLINE",
                severity="ERROR",
                location="RATLINES",
                message=f"{snapshot.ratline_count} unrouted airwire(s) remain on PCB{extra}.",
                suggestion="Route all remaining ratlines or add GND copper pour before Gerber export.",
            )
        )

    pads_by_comp: dict[str, list[PcbPad]] = {}
    for pad in snapshot.pads:
        if pad.component:
            pads_by_comp.setdefault(pad.component, []).append(pad)

    # Identify all ICs (for decoupling caps) and true MCUs (for crystal proximity)
    ic_comps = [c for c in snapshot.components if _is_mcu_or_ic(c)]
    true_mcus = [c for c in ic_comps if _is_mcu_component(c, pads_by_comp)] or ic_comps
    ic_power_pads: list[tuple[str, PcbPad]] = []
    for ic in ic_comps:
        for pad in pads_by_comp.get(ic.designator, []):
            if _is_power_net(pad.net):
                ic_power_pads.append((ic.designator, pad))

    # Rule 3: Decoupling capacitor proximity to IC power pads
    decoupling_caps: list[tuple[PcbComponent, str]] = []
    for comp in snapshot.components:
        is_decap, rail = _is_decoupling_cap(comp, pads_by_comp.get(comp.designator, []))
        if is_decap:
            decoupling_caps.append((comp, rail))

    warn_decap = float(cfg["decouplingWarnDistanceMm"])
    err_decap = float(cfg["decouplingErrorDistanceMm"])
    for cap, rail in decoupling_caps:
        same_rail_ic_pads = [(d, p) for d, p in ic_power_pads if p.net.upper() == rail.upper()]
        if not same_rail_ic_pads:
            continue
        nearest_des, nearest_pad = min(
            same_rail_ic_pads,
            key=lambda item: math.hypot(cap.x_mm - item[1].x_mm, cap.y_mm - item[1].y_mm),
        )
        dist = math.hypot(cap.x_mm - nearest_pad.x_mm, cap.y_mm - nearest_pad.y_mm)
        if dist > err_decap:
            findings.append(
                PcbAuditFinding(
                    code="PCB_DECOUPLING_CAP_TOO_FAR",
                    severity="ERROR",
                    location=f"{cap.designator} -> {nearest_des}.{nearest_pad.number}",
                    message=f"Decoupling cap {cap.designator} ({rail}) is {dist:.2f} mm from {nearest_des} power pad (max {err_decap:.1f} mm).",
                    suggestion=f"Move {cap.designator} within <= {warn_decap:.1f} mm of {nearest_des} pin {nearest_pad.number} with a direct GND via.",
                    metric_mm=round(dist, 3),
                )
            )
        elif dist > warn_decap:
            findings.append(
                PcbAuditFinding(
                    code="PCB_DECOUPLING_CAP_TOO_FAR",
                    severity="WARNING",
                    location=f"{cap.designator} -> {nearest_des}.{nearest_pad.number}",
                    message=f"Decoupling cap {cap.designator} ({rail}) is {dist:.2f} mm from {nearest_des} power pad (recommended <= {warn_decap:.1f} mm).",
                    suggestion=f"Pull {cap.designator} closer to {nearest_des} power pin to minimize high-frequency loop inductance.",
                    metric_mm=round(dist, 3),
                )
            )
    if ic_power_pads and not decoupling_caps:
        ic_names = ", ".join(sorted({d for d, _ in ic_power_pads}))
        findings.append(
            PcbAuditFinding(
                code="PCB_DECOUPLING_CAP_MISSING",
                severity="WARNING",
                location=ic_names,
                message=f"IC power pads detected on {ic_names}, but no decoupling capacitor (power-to-GND) was found on PCB.",
                suggestion="Place 100nF (0805/0603) bypass capacitors directly adjacent to each IC VDD pin.",
            )
        )

    # Rule 4: Crystal oscillator proximity to true MCU (never LDOs/sensors)
    xtal_warn = float(cfg["crystalWarnDistanceMm"])
    for comp in snapshot.components:
        if _is_crystal(comp) and true_mcus:
            nearest_mcu = min(true_mcus, key=lambda m: math.hypot(comp.x_mm - m.x_mm, comp.y_mm - m.y_mm))
            dist = math.hypot(comp.x_mm - nearest_mcu.x_mm, comp.y_mm - nearest_mcu.y_mm)
            if dist > xtal_warn:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_CRYSTAL_TOO_FAR",
                        severity="WARNING",
                        location=f"{comp.designator} -> {nearest_mcu.designator}",
                        message=f"Crystal {comp.designator} is {dist:.2f} mm from {nearest_mcu.designator} (recommended <= {xtal_warn:.1f} mm).",
                        suggestion="Place crystal & load capacitors close to MCU OSC pins with a solid local ground guard.",
                        metric_mm=round(dist, 3),
                    )
                )

    # Rules 5 & 6: Silkscreen legibility & silkscreen-to-pad clearance
    min_silk_pad = float(cfg["silkscreenToPadMinMm"])
    min_silk_h = float(cfg["minSilkscreenHeightMm"])
    min_silk_w = float(cfg["minSilkscreenStrokeMm"])
    for st in snapshot.silk_texts:
        if st.height_mm < min_silk_h - 1e-4 or st.stroke_mm < min_silk_w - 1e-4:
            findings.append(
                PcbAuditFinding(
                    code="PCB_SILKSCREEN_UNREADABLE",
                    severity="WARNING",
                    location=f"SILK:{st.text}",
                    message=f"Silkscreen '{st.text}' (h={st.height_mm:.2f}mm, stroke={st.stroke_mm:.2f}mm) is below JLCPCB floor ({min_silk_h:.2f}mm / {min_silk_w:.2f}mm).",
                    suggestion=f"Increase silkscreen font height to >= {min_silk_h:.2f}mm and stroke width to >= {min_silk_w:.2f}mm.",
                    metric_mm=round(min(st.height_mm, st.stroke_mm), 3),
                )
            )
        target_copper_layer = LAYER_TOP if st.layer == LAYER_TOP_SILK else LAYER_BOTTOM
        sbox = _silk_bbox(st)
        for pad in snapshot.pads:
            if pad.layer not in (target_copper_layer, LAYER_MULTI):
                continue
            pbox = (
                pad.x_mm - pad.width_mm / 2.0,
                pad.y_mm - pad.height_mm / 2.0,
                pad.x_mm + pad.width_mm / 2.0,
                pad.y_mm + pad.height_mm / 2.0,
            )
            gap = _rect_distance(sbox, pbox)
            if gap < min_silk_pad - 1e-4:
                sev = "ERROR" if gap <= 0.01 else "WARNING"
                findings.append(
                    PcbAuditFinding(
                        code="PCB_SILKSCREEN_ON_PAD",
                        severity=sev,
                        location=f"SILK:{st.text} / {pad.component}.{pad.number}",
                        message=f"Silkscreen '{st.text}' is {gap:.2f} mm from pad {pad.component}.{pad.number} (min {min_silk_pad:.2f} mm).",
                        suggestion="Shift silkscreen designator clear of solder mask aperture to prevent clipped ink or solder defects.",
                        metric_mm=round(gap, 3),
                    )
                )
                break  # report worst/first collision per silkscreen string to avoid noise

    # Rule 7: Trace width & power-rail trace width
    min_trace = float(cfg["minTraceWidthMm"])
    min_pwr_trace = float(cfg["powerTraceMinWidthMm"])
    narrow_sig = 0
    narrow_pwr = 0
    for tr in snapshot.tracks:
        if tr.width_mm <= 0:
            continue
        if tr.width_mm < min_trace - 1e-4:
            narrow_sig += 1
            if narrow_sig <= 10:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_TRACE_TOO_NARROW",
                        severity="ERROR",
                        location=tr.net or f"L{tr.layer}",
                        message=f"Trace width {tr.width_mm:.3f} mm on net '{tr.net or 'unnamed'}' violates JLCPCB {min_trace:.3f} mm (5 mil) minimum.",
                        suggestion=f"Widen signal trace to >= {max(0.15, min_trace):.2f} mm.",
                        metric_mm=round(tr.width_mm, 3),
                    )
                )
        elif _is_power_net(tr.net) and tr.width_mm < min_pwr_trace - 1e-4:
            narrow_pwr += 1
            if narrow_pwr <= 10:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_POWER_TRACE_TOO_NARROW",
                        severity="WARNING",
                        location=tr.net,
                        message=f"Power rail '{tr.net}' trace width is {tr.width_mm:.3f} mm (recommended >= {min_pwr_trace:.2f} mm).",
                        suggestion=f"Widen power rail '{tr.net}' to >= {min_pwr_trace:.2f} mm (or use copper pour) to reduce IR drop.",
                        metric_mm=round(tr.width_mm, 3),
                    )
                )

    # Rule 8: Via drill & annular ring DFM checks
    min_drill = float(cfg["minViaDrillMm"])
    ring_err = float(cfg["minViaAnnularRingErrorMm"])
    ring_warn = float(cfg["minViaAnnularRingWarnMm"])
    for idx, via in enumerate(snapshot.vias):
        ring = (via.diameter_mm - via.hole_mm) / 2.0
        loc = f"VIA#{idx + 1}({via.net or 'unnamed'})"
        if via.hole_mm < min_drill - 1e-4 or ring < ring_err - 1e-4:
            findings.append(
                PcbAuditFinding(
                    code="PCB_VIA_DFM_VIOLATION",
                    severity="ERROR",
                    location=loc,
                    message=f"Via drill={via.hole_mm:.3f}mm / dia={via.diameter_mm:.3f}mm (ring={ring:.3f}mm) violates JLCPCB floor (drill>={min_drill:.2f}mm, ring>={ring_err:.3f}mm).",
                    suggestion="Use JLCPCB standard 0.30mm drill / 0.60mm pad via (0.15mm annular ring).",
                    metric_mm=round(min(via.hole_mm, ring), 3),
                )
            )
        elif ring < ring_warn - 1e-4:
            findings.append(
                PcbAuditFinding(
                    code="PCB_VIA_DFM_VIOLATION",
                    severity="WARNING",
                    location=loc,
                    message=f"Via annular ring is {ring:.3f} mm (recommended >= {ring_warn:.2f} mm for reliable plating).",
                    suggestion="Increase via outer diameter to >= hole + 0.26mm (e.g. 0.30mm/0.60mm).",
                    metric_mm=round(ring, 3),
                )
            )

    # Rule 9: Board outline copper clearance
    edge_min = float(cfg["boardEdgeCopperMinMm"])
    if snapshot.board_outline is not None:
        bo = snapshot.board_outline
        for pad in snapshot.pads:
            comp_obj = next((c for c in snapshot.components if c.designator == pad.component), None)
            if comp_obj and _EDGE_PART_RE.search(f"{comp_obj.designator} {comp_obj.name} {comp_obj.footprint}"):
                # Edge connectors (USB-C, switches, headers) intentionally sit near board perimeter,
                # still flag if pad center is completely outside board outline
                outside = (
                    pad.x_mm < bo.min_x_mm - 0.5
                    or pad.x_mm > bo.max_x_mm + 0.5
                    or pad.y_mm < bo.min_y_mm - 0.5
                    or pad.y_mm > bo.max_y_mm + 0.5
                )
                if not outside:
                    continue
            margin = min(
                (pad.x_mm - pad.width_mm / 2.0) - bo.min_x_mm,
                bo.max_x_mm - (pad.x_mm + pad.width_mm / 2.0),
                (pad.y_mm - pad.height_mm / 2.0) - bo.min_y_mm,
                bo.max_y_mm - (pad.y_mm + pad.height_mm / 2.0),
            )
            if margin < 0.0:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_BOARD_EDGE_CLEARANCE",
                        severity="ERROR",
                        location=f"{pad.component}.{pad.number}",
                        message=f"Pad {pad.component}.{pad.number} extends {abs(margin):.2f} mm outside the board outline.",
                        suggestion="Move component inside board outline with >= 0.30 mm copper-to-edge clearance.",
                        metric_mm=round(margin, 3),
                    )
                )
            elif margin < edge_min - 1e-4:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_BOARD_EDGE_CLEARANCE",
                        severity="WARNING",
                        location=f"{pad.component}.{pad.number}",
                        message=f"Pad {pad.component}.{pad.number} is only {margin:.2f} mm from board edge (JLCPCB min {edge_min:.2f} mm).",
                        suggestion=f"Keep copper pads >= {edge_min:.2f} mm from V-cut/routed board edge.",
                        metric_mm=round(margin, 3),
                    )
                )
        for idx, via in enumerate(snapshot.vias):
            r = via.diameter_mm / 2.0
            margin = min(
                (via.x_mm - r) - bo.min_x_mm,
                bo.max_x_mm - (via.x_mm + r),
                (via.y_mm - r) - bo.min_y_mm,
                bo.max_y_mm - (via.y_mm + r),
            )
            if margin < edge_min - 1e-4:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_BOARD_EDGE_CLEARANCE",
                        severity="ERROR" if margin < 0 else "WARNING",
                        location=f"VIA#{idx + 1}",
                        message=f"Via is {margin:.2f} mm from board edge (min {edge_min:.2f} mm).",
                        suggestion="Shift via inward from board outline to avoid exposed copper during depaneling.",
                        metric_mm=round(margin, 3),
                    )
                )

    # Rule 10: Same-layer component courtyard overlap
    overlap_tol = float(cfg["courtyardOverlapToleranceMm"])
    courtyards: list[tuple[PcbComponent, tuple[float, float, float, float]]] = []
    for comp in snapshot.components:
        cy = _component_courtyard(comp, pads_by_comp.get(comp.designator, []))
        if cy is not None:
            courtyards.append((comp, cy))
    for i in range(len(courtyards)):
        c1, b1 = courtyards[i]
        for j in range(i + 1, len(courtyards)):
            c2, b2 = courtyards[j]
            if c1.layer != c2.layer:
                continue
            ox = min(b1[2], b2[2]) - max(b1[0], b2[0])
            oy = min(b1[3], b2[3]) - max(b1[1], b2[1])
            if ox > overlap_tol and oy > overlap_tol:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_COMPONENT_COURTYARD_OVERLAP",
                        severity="ERROR",
                        location=f"{c1.designator} <-> {c2.designator}",
                        message=f"Same-layer components {c1.designator} and {c2.designator} overlap by {ox:.2f} x {oy:.2f} mm.",
                        suggestion="Separate footprints so courtyards have positive assembly clearance.",
                        metric_mm=round(min(ox, oy), 3),
                    )
                )

    # Rule 11: Mounting hole collisions (duplicate/overlapping mounting holes OR mounting hole hitting component pads)
    mounting_pads = [
        p for p in snapshot.pads
        if not p.component and (p.layer == LAYER_MULTI or p.number.strip().upper().startswith("MH"))
    ]
    for i in range(len(mounting_pads)):
        h1 = mounting_pads[i]
        r1 = max(h1.width_mm, h1.height_mm) / 2.0
        for j in range(i + 1, len(mounting_pads)):
            h2 = mounting_pads[j]
            r2 = max(h2.width_mm, h2.height_mm) / 2.0
            dist = math.hypot(h1.x_mm - h2.x_mm, h1.y_mm - h2.y_mm)
            if dist < r1 + r2 + 0.5:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_MOUNTING_HOLE_COLLISION",
                        severity="ERROR",
                        location=f"{h1.number or 'MH'} <-> {h2.number or 'MH'}",
                        message=f"Mounting holes {h1.number or 'MH'} and {h2.number or 'MH'} are only {dist:.2f} mm apart (min {r1 + r2 + 0.5:.2f} mm; duplicate hole?).",
                        suggestion="Delete stale/duplicate mounting holes before placing new corner M3 holes.",
                        metric_mm=round(dist, 3),
                    )
                )
        for comp, cy in courtyards:
            hbox = (h1.x_mm - r1, h1.y_mm - r1, h1.x_mm + r1, h1.y_mm + r1)
            gap = _rect_distance(hbox, cy)
            if gap < 0.5:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_MOUNTING_HOLE_COLLISION",
                        severity="ERROR",
                        location=f"{h1.number or 'MH'} <-> {comp.designator}",
                        message=f"Mounting hole {h1.number or 'MH'} collides with component {comp.designator} (clearance {gap:.2f} mm < 0.50 mm).",
                        suggestion=f"Move {comp.designator} clear of M3 mounting hole keepout or remove stale hole.",
                        metric_mm=round(gap, 3),
                    )
                )

    # Rule 12: Crystal load capacitors must sit directly adjacent to their crystal (not across MCU!)
    for comp in snapshot.components:
        if not _is_crystal(comp):
            continue
        xtal_sig_nets = {
            p.net.strip().upper()
            for p in pads_by_comp.get(comp.designator, [])
            if p.net and not _is_power_net(p.net) and not _is_gnd_net(p.net)
        }
        if not xtal_sig_nets:
            continue
        for cap in snapshot.components:
            if not cap.designator.strip().upper().startswith("C"):
                continue
            cap_nets = {p.net.strip().upper() for p in pads_by_comp.get(cap.designator, []) if p.net}
            shared = sorted(cap_nets & xtal_sig_nets)
            if not shared:
                continue
            dist = math.hypot(cap.x_mm - comp.x_mm, cap.y_mm - comp.y_mm)
            if dist > 10.0:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_CRYSTAL_LOAD_CAP_TOO_FAR",
                        severity="ERROR",
                        location=f"{cap.designator} -> {comp.designator} ({shared[0]})",
                        message=f"Crystal load cap {cap.designator} ({shared[0]}) is {dist:.2f} mm from {comp.designator} (max 10.0 mm).",
                        suggestion=f"Place {cap.designator} directly beside {comp.designator} (<= 5 mm) to prevent oscillation failure.",
                        metric_mm=round(dist, 3),
                    )
                )
            elif dist > 6.5:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_CRYSTAL_LOAD_CAP_TOO_FAR",
                        severity="WARNING",
                        location=f"{cap.designator} -> {comp.designator} ({shared[0]})",
                        message=f"Crystal load cap {cap.designator} ({shared[0]}) is {dist:.2f} mm from {comp.designator} (recommended <= 6.5 mm).",
                        suggestion=f"Pull {cap.designator} closer to {comp.designator} pins.",
                        metric_mm=round(dist, 3),
                    )
                )

    # Rule 13: Edge-mating connectors (USB-C / Micro-USB / Audio/DC Jack / SD / RJ45) must sit near a board edge
    if snapshot.board_outline is not None:
        bo = snapshot.board_outline
        for comp, cy in courtyards:
            blob = f"{comp.name} {comp.footprint}".upper()
            cnets = {p.net.strip().upper() for p in pads_by_comp.get(comp.designator, []) if p.net}
            is_edge_jack = any(
                k in blob for k in ("USB-C", "TYPE-C", "USB_C", "MICRO-USB", "USB-B", "RJ45", "HDMI", "DC_JACK", "AUDIO_JACK", "SD_CARD", "TF_CARD")
            ) or (
                comp.designator.strip().upper().startswith(("J", "USB", "CN"))
                and len(pads_by_comp.get(comp.designator, [])) >= 8
                and ("CC1" in cnets or "CC2" in cnets)
            )
            if not is_edge_jack:
                continue
            edge_dist = min(
                abs(cy[0] - bo.min_x_mm),
                abs(bo.max_x_mm - cy[2]),
                abs(cy[1] - bo.min_y_mm),
                abs(bo.max_y_mm - cy[3]),
            )
            if edge_dist > 4.5:
                findings.append(
                    PcbAuditFinding(
                        code="PCB_EDGE_CONNECTOR_NOT_AT_EDGE",
                        severity="ERROR",
                        location=comp.designator,
                        message=f"Edge-mating connector {comp.designator} is buried {edge_dist:.2f} mm inside board outline (max 4.5 mm for cable access).",
                        suggestion=f"Snap {comp.designator} flush to a perimeter board edge with mating opening facing outward.",
                        metric_mm=round(edge_dist, 3),
                    )
                )

    # Rule 14: Silkscreen text outside board outline
    if snapshot.board_outline is not None:
        bo = snapshot.board_outline
        for st in snapshot.silk_texts:
            sbox = _silk_bbox(st)
            if (
                sbox[0] < bo.min_x_mm - 0.3
                or sbox[2] > bo.max_x_mm + 0.3
                or sbox[1] < bo.min_y_mm - 0.3
                or sbox[3] > bo.max_y_mm + 0.3
            ):
                findings.append(
                    PcbAuditFinding(
                        code="PCB_SILKSCREEN_OUT_OF_BOARD",
                        severity="WARNING",
                        location=f"SILK:{st.text}",
                        message=f"Silkscreen '{st.text}' extends outside the board outline and will be clipped during routing.",
                        suggestion="Run `pinsync pcb-place --tidy-silkscreen` to pull designators inside the board outline.",
                    )
                )

    # Rule 15: Trace bend angles (acute < 85 deg acid-trap ERROR, 90 deg right-angle WARNING; 135 deg miter PASS)
    findings.extend(_audit_trace_bend_angles(snapshot, cfg))

    # Optional Schematic <-> PCB Parity & Placement Room Grouping
    room_groups: list[dict[str, Any]] = []
    if schematic_ir is not None:
        sch_des = {c.designator.strip() for c in schematic_ir.components if c.designator.strip()}
        pcb_des = {c.designator.strip() for c in snapshot.components if c.designator.strip()}
        for missing in sorted(sch_des - pcb_des):
            findings.append(
                PcbAuditFinding(
                    code="PCB_MISSING_SCHEMATIC_PART",
                    severity="ERROR",
                    location=missing,
                    message=f"Schematic component '{missing}' is missing from PCB.",
                    suggestion="Run 'Update PCB from Schematic' (`PCB_Document.importChanges`) in JLCEDA Pro.",
                )
            )
        for extra in sorted(pcb_des - sch_des):
            findings.append(
                PcbAuditFinding(
                    code="PCB_EXTRA_UNSCHEMATIC_PART",
                    severity="WARNING",
                    location=extra,
                    message=f"PCB component '{extra}' is not present in the schematic BOM.",
                    suggestion="Verify if this is an intentional mechanical mounting hole/fiducial or remove stale part.",
                )
            )
        room_groups = _suggest_pcb_rooms_from_schematic(schematic_ir)

    errors = sum(1 for f in findings if f.severity == "ERROR")
    warnings = sum(1 for f in findings if f.severity == "WARNING")
    drc_cnt = len(flat_drc) if flat_drc else (0 if snapshot.drc_passed else 1)

    return PcbAuditReport(
        project_name=snapshot.project_name,
        pcb_name=snapshot.pcb_name,
        source_kind=snapshot.source_kind,
        fab_profile=str(cfg["fabProfile"]),
        passed=(errors == 0),
        error_count=errors,
        warning_count=warnings,
        board_size_mm=(
            (round(snapshot.board_outline.width_mm, 2), round(snapshot.board_outline.height_mm, 2))
            if snapshot.board_outline
            else None
        ),
        component_count=len(snapshot.components),
        pad_count=len(snapshot.pads),
        via_count=len(snapshot.vias),
        track_count=len(snapshot.tracks),
        silk_count=len(snapshot.silk_texts),
        ratline_count=snapshot.ratline_count,
        drc_count=drc_cnt,
        findings=findings,
        room_groups=room_groups,
    )


def generate_live_pcb_audit_js(*, pcb_name: str | None = None) -> str:
    """Render the read-only JLCEDA Pro PCB geometry, ratline, and DRC probe JS script."""
    return render_js_template(
        "pcb_audit.js",
        json_vars={"TARGET_PCB_JSON": pcb_name or ""},
        indent=None,
    )


def audit_live_pcb(
    *,
    session_id: str | None = None,
    project_hint: str | None = None,
    pcb_name: str | None = None,
    dfm_overrides: dict[str, Any] | None = None,
    schematic_ir: HardwareIR | None = None,
    timeout_s: int = 90,
) -> PcbAuditReport:
    """Execute read-only PCB geometry + DRC audit against a live JLCEDA Pro window."""
    binary = detect_eda_binary()
    if not binary:
        raise RuntimeError("Neither 'lceda-pro' nor 'easyeda-pro' was found on PATH.")
    sid = resolve_live_session(binary, session_id=session_id, project_hint=project_hint, probe=True)
    js_text = generate_live_pcb_audit_js(pcb_name=pcb_name)
    with tempfile.TemporaryDirectory() as tmpdir:
        js_path = Path(tmpdir) / "pcb_audit.js"
        js_path.write_text(js_text, encoding="utf-8")
        res = _run_cli(
            binary,
            [
                "invoke",
                "--session",
                sid,
                "--code-file",
                str(js_path).replace("\\", "/"),
                "--timeout",
                str(timeout_s * 1000),
            ],
            timeout=timeout_s + 15,
        )
    if not res.get("ok") or not isinstance(res.get("value"), dict):
        raise RuntimeError(f"Live PCB audit failed: {res.get('error')}")
    snapshot = snapshot_from_live_payload(res["value"], source_path=f"session://{sid}")
    return audit_pcb_snapshot(
        snapshot,
        dfm_overrides=dfm_overrides,
        schematic_ir=schematic_ir,
    )
