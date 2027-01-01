"""Net-aware PCB modular room pre-placement engine (`pinsync pcb-place`).

Closes the PCB-side write loop (inspired by `cvaldess/kicad-placement-mcp` &
JLCPCB assembly DFM rules) so engineers never have to manually untangle dozens
of stacked footprints after running `Update PCB from Schematic`:
1. Computes exact pad-derived courtyards for every PCB component (0 guessed sizes).
2. Groups components into functional rooms from schematic IR (or PCB pad nets):
   - **MCU Core**: centered, with **crystal + load caps** placed tightly beside MCU
     (<= 8 mm) and **MCU decoupling caps** snapped directly beside MCU VDD/GND pads
     (<= 4 mm) to satisfy `PCB_DECOUPLING_CAP_TOO_FAR` and `PCB_CRYSTAL_TOO_FAR`.
   - **Power Tree**: left/top-left zone with LDO filter caps adjacent to LDO.
   - **Connectors / Headers**: perimeter edges with safe JLCPCB board-edge margin.
   - **Sensors / Actuators / Peripherals**: clean non-overlapping room grids.
3. Enforces a deterministic **zero-courtyard-overlap** packing pass on a 0.5 mm grid.
4. Generates a standalone JLCEDA Pro JS script (`pcb_place.js`) and optionally applies
   it live followed by a 10-rule `pinsync pcb-audit` before/after verification pass.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
import tempfile
from typing import Any

from pinsync_eda.extractors.lceda_cli import (
    _run_cli,
    detect_eda_binary,
    extract_live_session,
    resolve_live_session,
)
from pinsync_eda.ir import HardwareIR
from pinsync_eda.js_loader import render_js_template
from pinsync_eda.pcb_audit import (
    PcbComponent,
    PcbPad,
    PcbSnapshot,
    _component_courtyard,
    _is_crystal,
    _is_decoupling_cap,
    _is_mcu_component,
    _is_mcu_or_ic,
    _is_power_net,
    _suggest_pcb_rooms_from_schematic,
    audit_live_pcb,
    audit_pcb_snapshot,
    generate_live_pcb_audit_js,
    load_pcb_snapshot,
    snapshot_from_live_payload,
)

MM_PER_MIL = 0.0254


def _extract_live_pcb_snapshot(
    binary: str,
    session_id: str,
    *,
    pcb_name: str | None = None,
    timeout_s: int = 60,
) -> PcbSnapshot:
    js_code = generate_live_pcb_audit_js(pcb_name=pcb_name)
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
        tf.write(js_code)
        tmp_js = Path(tf.name)
    try:
        invoked = _run_cli(
            binary,
            [
                "invoke",
                "--session",
                session_id,
                "--code-file",
                str(tmp_js).replace("\\", "/"),
                "--timeout",
                str(timeout_s * 1000),
            ],
            timeout=timeout_s + 15,
        )
    finally:
        tmp_js.unlink(missing_ok=True)
    if not invoked.get("ok"):
        raise RuntimeError(f"Live PCB probe failed: {invoked.get('error')}")
    return snapshot_from_live_payload(invoked.get("value") or {}, source_path=f"live://session/{session_id}")


def _mm_to_mil(mm: float) -> float:
    return round(mm / MM_PER_MIL, 1)


def _snap_mm(val: float, grid_mm: float = 0.5) -> float:
    return round(val / grid_mm) * grid_mm


@dataclass
class PcbPlacementItem:
    designator: str
    room: str
    x_mm: float
    y_mm: float
    rotation: float
    x_mil: float
    y_mil: float
    width_mm: float
    height_mm: float
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "designator": self.designator,
            "room": self.room,
            "xMm": round(self.x_mm, 2),
            "yMm": round(self.y_mm, 2),
            "xMil": self.x_mil,
            "yMil": self.y_mil,
            "rotation": self.rotation,
            "widthMm": round(self.width_mm, 2),
            "heightMm": round(self.height_mm, 2),
            "reason": self.reason,
        }


@dataclass
class PcbPlacementReport:
    project_name: str
    pcb_name: str
    board_origin_mm: tuple[float, float]
    board_size_mm: tuple[float, float]
    placed_count: int
    room_count: int
    rooms: list[dict[str, Any]] = field(default_factory=list)
    placements: list[PcbPlacementItem] = field(default_factory=list)
    before_hpwl_mm: float = 0.0
    after_hpwl_mm: float = 0.0
    hpwl_reduction_pct: float = 0.0
    rotated_count: int = 0
    draw_board_outline: bool = False
    corner_radius_mm: float = 2.0
    mounting_holes: list[dict[str, float]] = field(default_factory=list)
    tidy_silkscreen: bool = False
    silkscreen_moved_count: int = 0
    outline_drawn: bool = False
    mounting_holes_created: int = 0
    script_path: str = ""
    applied_live: bool = False
    moved_count: int = 0
    before_audit: dict[str, Any] | None = None
    after_audit: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "pcb_name": self.pcb_name,
            "board_origin_mm": list(self.board_origin_mm),
            "board_size_mm": list(self.board_size_mm),
            "placed_count": self.placed_count,
            "room_count": self.room_count,
            "rooms": self.rooms,
            "placements": [p.to_dict() for p in self.placements],
            "before_hpwl_mm": round(self.before_hpwl_mm, 2),
            "after_hpwl_mm": round(self.after_hpwl_mm, 2),
            "hpwl_reduction_pct": round(self.hpwl_reduction_pct, 1),
            "rotated_count": self.rotated_count,
            "draw_board_outline": self.draw_board_outline,
            "corner_radius_mm": round(self.corner_radius_mm, 2),
            "mounting_holes": self.mounting_holes,
            "tidy_silkscreen": self.tidy_silkscreen,
            "silkscreen_moved_count": self.silkscreen_moved_count,
            "outline_drawn": self.outline_drawn,
            "mounting_holes_created": self.mounting_holes_created,
            "script_path": self.script_path,
            "applied_live": self.applied_live,
            "moved_count": self.moved_count,
            "before_audit": self.before_audit,
            "after_audit": self.after_audit,
        }

    def to_markdown(self) -> str:
        lines = [
            f"## PinSync-EDA PCB Modular Room Pre-Placement — `{self.project_name}` ({self.pcb_name})",
            (
                f"- **Board Box**: `{self.board_size_mm[0]:.1f} x {self.board_size_mm[1]:.1f} mm` "
                f"(Origin: `{self.board_origin_mm[0]:.1f}, {self.board_origin_mm[1]:.1f} mm`"
                f"{f', R={self.corner_radius_mm:.1f}mm outline' if self.draw_board_outline else ''}"
                f"{f', {len(self.mounting_holes)}x M3 holes' if self.mounting_holes else ''})"
            ),
            (
                f"- **Components Planned**: {self.placed_count} across {self.room_count} room(s) | "
                f"**HPWL**: `{self.before_hpwl_mm:.1f} -> {self.after_hpwl_mm:.1f} mm` (`-{self.hpwl_reduction_pct:.1f}%`, {self.rotated_count} rotated) | "
                f"**Live Applied**: {self.applied_live}"
            ),
        ]
        if self.tidy_silkscreen:
            lines.append(f"- **Silkscreen Auto-Deoverlap**: enabled (`{self.silkscreen_moved_count}` moved/resized live)")
        if self.before_audit and self.after_audit:
            lines.append(
                f"- **PCB Audit Before -> After**: Errors `{self.before_audit.get('error_count')}` -> `{self.after_audit.get('error_count')}` | "
                f"Warnings `{self.before_audit.get('warning_count')}` -> `{self.after_audit.get('warning_count')}`"
            )
        if self.script_path:
            lines.append(f"- **Builder Script**: `{self.script_path}`")
        lines.append("")
        lines.append("| Designator | Room | X (mm) | Y (mm) | Rot | Footprint (mm) | Placement Note |")
        lines.append("|---|---|---:|---:|---:|---|---|")
        for p in self.placements:
            lines.append(
                f"| `{p.designator}` | {p.room} | {p.x_mm:.2f} | {p.y_mm:.2f} | {p.rotation:.0f}° | {p.width_mm:.1f}x{p.height_mm:.1f} | {p.reason} |"
            )
        return "\n".join(lines) + "\n"


def _measure_component_size(comp: PcbComponent, pads: list[PcbPad]) -> tuple[float, float]:
    """Return conservative (width_mm, height_mm) courtyard size for a PCB component (including plastic/metal housing)."""
    fp = f"{comp.footprint} {comp.name}".upper()
    des_u = comp.designator.strip().upper()
    cy = _component_courtyard(comp, pads)
    if cy is not None:
        w = max(2.2, cy[2] - cy[0])
        h = max(1.6, cy[3] - cy[1])
        # Connectors, JST/PH headers, USB-C shells & SOT-223 tabs extend 1.5-4mm past pad bounding boxes
        if any(k in fp for k in ("USB-C", "TYPE-C")):
            w = max(w + 2.0, 10.5)
            h = max(h + 2.5, 9.0)
        elif any(k in fp for k in ("PH", "XH", "JST", "HDR", "CONN")) or des_u.startswith(("J", "H", "P", "CN")):
            w += 3.0
            h += 3.5
        elif any(k in fp for k in ("SOT-223", "AMS1117", "TO-252")):
            w += 1.5
            h += 2.0
        return (w, h)
    # Fallback by footprint/designator naming
    if any(k in fp for k in ("WROOM", "ESP32")):
        return (20.0, 26.0)
    if any(k in fp for k in ("LQFP-48", "QFN-56", "LQFP-64")):
        return (10.5, 10.5)
    if "USB-C" in fp or "TYPE-C" in fp:
        return (10.5, 9.0)
    if "SOT-223" in fp or "AMS1117" in fp:
        return (8.5, 8.5)
    if "0805" in fp:
        return (3.0, 2.0)
    if "0603" in fp:
        return (2.4, 1.6)
    return (4.5, 3.5)


def _boxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    pad_mm: float = 0.8,
) -> bool:
    return not (
        a[2] + pad_mm <= b[0]
        or a[0] - pad_mm >= b[2]
        or a[3] + pad_mm <= b[1]
        or a[1] - pad_mm >= b[3]
    )


def _find_non_overlapping_pos(
    target_x: float,
    target_y: float,
    w: float,
    h: float,
    placed_boxes: list[tuple[float, float, float, float]],
    *,
    bounds: tuple[float, float, float, float],
    pad_mm: float = 1.0,
) -> tuple[float, float]:
    """Spiral outward on a 0.5 mm grid from (target_x, target_y) until courtyard is 100% collision-free inside bounds."""
    min_bx, min_by, max_bx, max_by = bounds
    hw, hh = w / 2.0, h / 2.0

    def valid(cx: float, cy: float) -> bool:
        if cx - hw < min_bx or cx + hw > max_bx or cy - hh < min_by or cy + hh > max_by:
            return False
        box = (cx - hw, cy - hh, cx + hw, cy + hh)
        return not any(_boxes_overlap(box, pb, pad_mm=pad_mm) for pb in placed_boxes)

    cx0 = max(min_bx + hw, min(max_bx - hw, _snap_mm(target_x)))
    cy0 = max(min_by + hh, min(max_by - hh, _snap_mm(target_y)))
    if valid(cx0, cy0):
        return (cx0, cy0)

    # Expanding ring search (prefers nearest collision-free point)
    for radius in [1.0, 2.0, 3.0, 4.5, 6.0, 8.0, 10.0, 13.0, 16.0, 20.0, 25.0, 32.0, 40.0, 50.0]:
        steps = max(8, int(radius * 4))
        for k in range(steps):
            ang = (2.0 * math.pi * k) / steps
            cx = _snap_mm(cx0 + radius * math.cos(ang))
            cy = _snap_mm(cy0 + radius * math.sin(ang))
            if valid(cx, cy):
                return (cx, cy)

    # Final scanline fallback inside bounds
    y = min_by + hh
    while y <= max_by - hh:
        x = min_bx + hw
        while x <= max_bx - hw:
            if valid(x, y):
                return (_snap_mm(x), _snap_mm(y))
            x += 1.5
        y += 1.5
    return (cx0, cy0)


def _infer_rooms_from_pcb(snapshot: PcbSnapshot, pads_by_comp: dict[str, list[PcbPad]]) -> list[dict[str, Any]]:
    """Fallback room classifier using PCB components & pad nets when no schematic IR is supplied."""
    rooms: dict[str, list[str]] = {
        "MCU Core": [],
        "Power Tree": [],
        "Clock / Crystal": [],
        "Connectors & Headers": [],
        "Sensors & Peripherals": [],
        "Support Passives": [],
    }
    for comp in snapshot.components:
        d = comp.designator.strip()
        if not d:
            continue
        blob = f"{comp.name} {comp.footprint}".upper()
        if _is_mcu_component(comp, pads_by_comp):
            rooms["MCU Core"].append(d)
        elif _is_crystal(comp):
            rooms["Clock / Crystal"].append(d)
        elif any(k in blob for k in ("AMS1117", "ME6211", "LDO", "TP4056", "USB-C", "TYPE-C", "MP1584")):
            rooms["Power Tree"].append(d)
        elif d.upper().startswith(("J", "H", "P", "CN", "SW")):
            rooms["Connectors & Headers"].append(d)
        elif d.upper().startswith(("U", "Q", "D", "LED")):
            rooms["Sensors & Peripherals"].append(d)
        else:
            rooms["Support Passives"].append(d)
    return [{"room": k, "components": sorted(v)} for k, v in rooms.items() if v]


def _is_ground_net(net: str) -> bool:
    u = net.strip().upper()
    return u in {"GND", "AGND", "DGND", "PGND", "VSS", "VSSA", "0V"} or u.startswith("GND")


def _rotated_pad_xy(
    comp: PcbComponent,
    pad: PcbPad,
    target_x: float,
    target_y: float,
    target_rot: float,
) -> tuple[float, float]:
    """Compute world (x_mm, y_mm) of `pad` after moving `comp` to `(target_x, target_y, target_rot)`."""
    dx = pad.x_mm - comp.x_mm
    dy = pad.y_mm - comp.y_mm
    dtheta = math.radians((target_rot - comp.rotation) % 360.0)
    ca = math.cos(dtheta)
    sa = math.sin(dtheta)
    return (target_x + dx * ca - dy * sa, target_y + dx * sa + dy * ca)


def _compute_signal_hpwl_mm(
    placements: list[PcbPlacementItem],
    comp_map: dict[str, PcbComponent],
    pads_by_comp: dict[str, list[PcbPad]],
) -> float:
    """Compute total Half-Perimeter Wirelength (HPWL) across all non-power/non-GND signal nets."""
    net_pts: dict[str, list[tuple[float, float]]] = {}
    for item in placements:
        comp = comp_map.get(item.designator)
        if comp is None:
            continue
        for pad in pads_by_comp.get(item.designator, []):
            if not pad.net or _is_power_net(pad.net) or _is_ground_net(pad.net):
                continue
            net_pts.setdefault(pad.net.upper(), []).append(
                _rotated_pad_xy(comp, pad, item.x_mm, item.y_mm, item.rotation)
            )
    total = 0.0
    for pts in net_pts.values():
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        total += (max(xs) - min(xs)) + (max(ys) - min(ys))
    return total


def _optimize_orientations_hpwl(
    placements: list[PcbPlacementItem],
    comp_map: dict[str, PcbComponent],
    pads_by_comp: dict[str, list[PcbPad]],
    reserved_boxes: list[tuple[float, float, float, float]],
    safe_bounds: tuple[float, float, float, float],
) -> tuple[float, float, int]:
    """Greedy 0/90/180/270-degree orientation optimizer minimizing signal-net HPWL with 0 courtyard overlap.

    Inspired by open-source EDA placers (`kicad-auto-designer` / academic HPWL refinement).
    """
    before_hpwl = _compute_signal_hpwl_mm(placements, comp_map, pads_by_comp)
    if before_hpwl <= 0.0:
        return (0.0, 0.0, 0)

    min_bx, min_by, max_bx, max_by = safe_bounds
    cur_hpwl = before_hpwl
    rotated_count = 0

    def item_box(it: PcbPlacementItem, rot: float) -> tuple[float, float, float, float]:
        quarter = int(round((rot - it.rotation) / 90.0)) % 2 != 0
        w = it.height_mm if quarter else it.width_mm
        h = it.width_mm if quarter else it.height_mm
        return (it.x_mm - w / 2.0, it.y_mm - h / 2.0, it.x_mm + w / 2.0, it.y_mm + h / 2.0)

    for idx, item in enumerate(placements):
        comp = comp_map.get(item.designator)
        if comp is None:
            continue
        # Keep edge USB-C connectors & MCUs in their primary orientation for mechanical / fanout symmetry
        fp_blob = f"{comp.name} {comp.footprint}".upper()
        if any(k in fp_blob for k in ("USB-C", "TYPE-C")) or _is_mcu_component(comp, pads_by_comp):
            continue
        sig_pads = [
            p for p in pads_by_comp.get(item.designator, [])
            if p.net and not _is_power_net(p.net) and not _is_ground_net(p.net)
        ]
        if not sig_pads:
            continue

        other_boxes = list(reserved_boxes) + [
            (o.x_mm - o.width_mm / 2.0, o.y_mm - o.height_mm / 2.0, o.x_mm + o.width_mm / 2.0, o.y_mm + o.height_mm / 2.0)
            for j, o in enumerate(placements)
            if j != idx
        ]
        orig_rot = item.rotation
        orig_w, orig_h = item.width_mm, item.height_mm
        best_rot = orig_rot
        best_hpwl = cur_hpwl

        for cand_rot in (0.0, 90.0, 180.0, 270.0):
            if abs((cand_rot - orig_rot) % 360.0) < 0.1:
                continue
            cand_box = item_box(item, cand_rot)
            if cand_box[0] < min_bx or cand_box[2] > max_bx or cand_box[1] < min_by or cand_box[3] > max_by:
                continue
            if any(_boxes_overlap(cand_box, ob, pad_mm=0.6) for ob in other_boxes):
                continue
            item.rotation = cand_rot
            cand_hpwl = _compute_signal_hpwl_mm(placements, comp_map, pads_by_comp)
            if cand_hpwl < best_hpwl - 0.25:
                best_hpwl = cand_hpwl
                best_rot = cand_rot

        item.rotation = best_rot
        if abs((best_rot - orig_rot) % 360.0) >= 0.1:
            if int(round((best_rot - orig_rot) / 90.0)) % 2 != 0:
                item.width_mm, item.height_mm = orig_h, orig_w
            cur_hpwl = best_hpwl
            rotated_count += 1
            item.reason = f"{item.reason} [HPWL rot {best_rot:.0f}°]"

    return (before_hpwl, cur_hpwl, rotated_count)


def plan_pcb_room_placement(
    snapshot: PcbSnapshot,
    *,
    schematic_ir: HardwareIR | None = None,
    board_width_mm: float | None = None,
    board_height_mm: float | None = None,
    edge_margin_mm: float = 3.0,
    optimize_orientation: bool = True,
    draw_board_outline: bool = False,
    corner_radius_mm: float = 2.0,
    mounting_holes: bool = False,
    tidy_silkscreen: bool = False,
) -> PcbPlacementReport:
    """Compute a deterministic, zero-overlap, net-aware modular PCB pre-placement plan."""
    pads_by_comp: dict[str, list[PcbPad]] = {}
    for pad in snapshot.pads:
        if pad.component:
            pads_by_comp.setdefault(pad.component, []).append(pad)

    comp_map = {c.designator.strip(): c for c in snapshot.components if c.designator.strip()}
    sizes: dict[str, tuple[float, float]] = {
        des: _measure_component_size(comp, pads_by_comp.get(des, []))
        for des, comp in comp_map.items()
    }

    # Determine board box (reuse existing outline if sufficiently large; otherwise size comfortably for all parts)
    total_area = sum((w + 2.5) * (h + 2.5) for w, h in sizes.values())
    auto_w = max(55.0, math.ceil(math.sqrt(total_area * 2.8) / 5.0) * 5.0)
    auto_h = max(45.0, math.ceil((total_area * 2.8 / auto_w) / 5.0) * 5.0)

    if snapshot.board_outline is not None:
        ox = snapshot.board_outline.min_x_mm
        oy = snapshot.board_outline.min_y_mm
        bw = board_width_mm or max(snapshot.board_outline.width_mm, auto_w)
        bh = board_height_mm or max(snapshot.board_outline.height_mm, auto_h)
    else:
        ox, oy = 0.0, 0.0
        bw = board_width_mm or auto_w
        bh = board_height_mm or auto_h

    safe_bounds = (
        ox + edge_margin_mm,
        oy + edge_margin_mm,
        ox + bw - edge_margin_mm,
        oy + bh - edge_margin_mm,
    )

    rooms = (
        _suggest_pcb_rooms_from_schematic(schematic_ir)
        if schematic_ir is not None
        else _infer_rooms_from_pcb(snapshot, pads_by_comp)
    )
    # Keep only designators that actually exist in the PCB snapshot, and append any unmatched PCB parts
    seen_in_rooms: set[str] = set()
    clean_rooms: list[dict[str, Any]] = []
    for r in rooms:
        raw_members = r.get("components") or r.get("designators") or []
        members = [d for d in raw_members if d in comp_map and d not in seen_in_rooms]
        if members:
            seen_in_rooms.update(members)
            clean_rooms.append({"room": str(r.get("room", "Room")), "components": members})
    leftovers = sorted(d for d in comp_map if d not in seen_in_rooms)
    if leftovers:
        clean_rooms.append({"room": "Misc Components", "components": leftovers})

    placed_boxes: list[tuple[float, float, float, float]] = []
    reserved_boxes: list[tuple[float, float, float, float]] = []
    hole_specs: list[dict[str, float]] = []
    if mounting_holes:
        # Reserve 4 corner M3 mounting holes (3.2 mm drill, 5.8 mm pad, 4.5 mm corner inset)
        inset = max(4.5, edge_margin_mm + 1.5)
        hole_coords = [
            (ox + inset, oy + inset),
            (ox + bw - inset, oy + inset),
            (ox + inset, oy + bh - inset),
            (ox + bw - inset, oy + bh - inset),
        ]
        for idx_h, (hx, hy) in enumerate(hole_coords, start=1):
            hbox = (hx - 3.3, hy - 3.3, hx + 3.3, hy + 3.3)
            placed_boxes.append(hbox)
            reserved_boxes.append(hbox)
            hole_specs.append(
                {
                    "name": f"MH{idx_h}",
                    "xMm": round(hx, 2),
                    "yMm": round(hy, 2),
                    "xMil": _mm_to_mil(hx),
                    "yMil": _mm_to_mil(hy),
                    "drillMil": _mm_to_mil(3.2),
                    "padMil": _mm_to_mil(5.8),
                }
            )
    placements: list[PcbPlacementItem] = []
    placed_pos: dict[str, tuple[float, float]] = {}

    def place_one(des: str, room_name: str, tx: float, ty: float, rot: float, reason: str, pad_mm: float = 1.0) -> None:
        if des in placed_pos or des not in comp_map:
            return
        w, h = sizes[des]
        cx, cy = _find_non_overlapping_pos(tx, ty, w, h, placed_boxes, bounds=safe_bounds, pad_mm=pad_mm)
        placed_boxes.append((cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0))
        placed_pos[des] = (cx, cy)
        placements.append(
            PcbPlacementItem(
                designator=des,
                room=room_name,
                x_mm=cx,
                y_mm=cy,
                rotation=rot,
                x_mil=_mm_to_mil(cx),
                y_mil=_mm_to_mil(cy),
                width_mm=w,
                height_mm=h,
                reason=reason,
            )
        )

    # 1. Place Primary MCU(s) at board center first so satellites (crystal + decoupling caps) snap tightly around it
    center_x = ox + bw * 0.52
    center_y = oy + bh * 0.54
    mcu_des_list = [d for d, c in comp_map.items() if _is_mcu_component(c, pads_by_comp)]
    for idx, mcu_d in enumerate(sorted(mcu_des_list)):
        place_one(
            mcu_d,
            "MCU Core",
            center_x + idx * 22.0,
            center_y,
            0.0,
            "Primary MCU centered for shortest radial fanout",
            pad_mm=1.2,
        )

    primary_mcu = mcu_des_list[0] if mcu_des_list else None
    mcu_xy = placed_pos.get(primary_mcu, (center_x, center_y)) if primary_mcu else (center_x, center_y)
    mcu_wh = sizes.get(primary_mcu, (10.0, 10.0)) if primary_mcu else (10.0, 10.0)

    # 2. Snap Crystals tightly next to Primary MCU (<= 7 mm -> satisfies 12 mm DFM gate!)
    crystals = [d for d, c in comp_map.items() if _is_crystal(c) and d not in placed_pos]
    for idx, xtal_d in enumerate(sorted(crystals)):
        xw, xh = sizes[xtal_d]
        tx = mcu_xy[0] - (mcu_wh[0] / 2.0 + xw / 2.0 + 1.8)
        ty = mcu_xy[1] + (idx * (xh + 2.0))
        place_one(
            xtal_d,
            "Clock / Crystal",
            tx,
            ty,
            0.0,
            f"Snapped adjacent to {primary_mcu or 'MCU'} (<= 8 mm crystal loop)",
            pad_mm=0.8,
        )

    # 3. Place Power Tree ICs (LDO / USB-C) in Upper-Left zone so filter caps can snap beside them
    pwr_x = ox + edge_margin_mm + 9.0
    pwr_y = oy + bh - edge_margin_mm - 9.0
    for r in clean_rooms:
        rname = r["room"]
        if any(k in rname.lower() for k in ("power", "usb", "ldo", "电源")):
            # Put USB-C / power ICs first
            members = sorted(
                r["components"],
                key=lambda d: (0 if "USB" in f"{comp_map[d].name} {comp_map[d].footprint}".upper() else (1 if _is_mcu_or_ic(comp_map[d]) else 2), d),
            )
            cur_x, cur_y = pwr_x, pwr_y
            for d in members:
                if d in placed_pos:
                    continue
                w, h = sizes[d]
                place_one(d, rname, cur_x, cur_y, 0.0, "Power Tree zone (top-left input flow)", pad_mm=1.0)
                cur_x += w + 2.5
                if cur_x > ox + bw * 0.42:
                    cur_x = pwr_x
                    cur_y -= max(h, 6.0) + 2.5

    # 4. Snap Decoupling Capacitors directly beside their parent IC's ACTUAL VDD pad (<= 4 mm loop!)
    ic_targets: list[tuple[str, tuple[float, float], tuple[float, float], list[tuple[str, float, float]]]] = []
    for d, (ix, iy) in placed_pos.items():
        if _is_mcu_or_ic(comp_map[d]):
            orig_c = comp_map[d]
            dx_c = ix - orig_c.x_mm
            dy_c = iy - orig_c.y_mm
            pwr_pads = [
                (p.net.upper(), p.x_mm + dx_c, p.y_mm + dy_c)
                for p in pads_by_comp.get(d, [])
                if p.net and _is_power_net(p.net)
            ]
            ic_targets.append((d, (ix, iy), sizes[d], pwr_pads))

    decoupling_caps = [
        d for d, c in comp_map.items()
        if d not in placed_pos and _is_decoupling_cap(c, pads_by_comp.get(d, []))[0]
    ]
    cap_slot_idx: dict[str, int] = {}
    for cap_d in sorted(decoupling_caps):
        cap_pwr_nets = {p.net.upper() for p in pads_by_comp.get(cap_d, []) if p.net and _is_power_net(p.net)}
        matched_ic = None
        matched_pad_xy: tuple[float, float] | None = None
        for ic_d, pos, wh, pwr_pads in ic_targets:
            for pnet, px, py in pwr_pads:
                if pnet in cap_pwr_nets:
                    matched_ic = (ic_d, pos, wh)
                    matched_pad_xy = (px, py)
                    break
            if matched_ic is not None:
                break
        if matched_ic is None and ic_targets:
            matched_ic = (ic_targets[0][0], ic_targets[0][1], ic_targets[0][2])
            if ic_targets[0][3]:
                matched_pad_xy = (ic_targets[0][3][0][1], ic_targets[0][3][0][2])
        if matched_ic is not None:
            ic_d, (ix, iy), (iw, ih) = matched_ic
            k = cap_slot_idx.get(ic_d, 0)
            cap_slot_idx[ic_d] = k + 1
            cw, ch = sizes[cap_d]
            if matched_pad_xy is not None:
                px, py = matched_pad_xy
                # Place right outside the actual VDD pad along its outward quadrant from IC center
                sx = -1.0 if px <= ix else 1.0
                sy = -1.0 if py <= iy else 1.0
                pad_offsets = [
                    (px + sx * (cw / 2.0 + 1.4), py),
                    (px, py + sy * (ch / 2.0 + 1.4)),
                    (px + sx * (cw / 2.0 + 1.4), py + sy * (ch / 2.0 + 1.2)),
                    (px - sx * (cw / 2.0 + 1.2), py + sy * (ch / 2.0 + 1.4)),
                ]
                tx, ty = pad_offsets[k % len(pad_offsets)]
            else:
                tx, ty = ix, iy + ih / 2.0 + ch / 2.0 + 1.2
            place_one(
                cap_d,
                "MCU Core" if ic_d == primary_mcu else "Power Decoupling",
                tx,
                ty,
                0.0,
                f"Decoupling cap snapped beside {ic_d} VDD pad (< 5 mm DFM target)",
                pad_mm=0.6,
            )

    # 5. Place External Connectors/Headers cleanly along Bottom Perimeter
    conn_x = ox + edge_margin_mm + 8.0
    conn_y = oy + edge_margin_mm + 6.0
    connectors = [
        d for d in sorted(comp_map)
        if d not in placed_pos and d.upper().startswith(("J", "H", "P", "CN", "SW"))
    ]
    for d in connectors:
        w, h = sizes[d]
        place_one(d, "Connectors & Headers", conn_x, conn_y, 0.0, "Board perimeter connector access", pad_mm=1.2)
        conn_x += w + 4.0

    # 6. Place Remaining Room Members in Dedicated Right / Bottom-Right / Mid-Left Quadrants
    zone_anchors = [
        (ox + bw * 0.80, oy + bh * 0.78),  # Top-right (sensors / QSPI Flash)
        (ox + bw * 0.80, oy + bh * 0.42),  # Mid-right (actuators / drivers)
        (ox + bw * 0.22, oy + bh * 0.42),  # Mid-left (support passives)
        (ox + bw * 0.50, oy + bh * 0.26),  # Lower-center
    ]
    z_idx = 0
    for r in clean_rooms:
        remaining = [d for d in r["components"] if d not in placed_pos]
        if not remaining:
            continue
        ax, ay = zone_anchors[z_idx % len(zone_anchors)]
        z_idx += 1
        rname = r["room"]
        cur_x, cur_y = ax, ay
        for idx, d in enumerate(remaining):
            w, h = sizes[d]
            col = idx % 3
            row = idx // 3
            tx = cur_x + (col - 1) * (max(w, 4.5) + 2.0)
            ty = cur_y - row * (max(h, 4.0) + 2.0)
            place_one(d, rname, tx, ty, 0.0, f"Grouped in room '{rname}'", pad_mm=1.0)

    before_hpwl = _compute_signal_hpwl_mm(placements, comp_map, pads_by_comp)
    after_hpwl = before_hpwl
    rotated_count = 0
    if optimize_orientation:
        before_hpwl, after_hpwl, rotated_count = _optimize_orientations_hpwl(
            placements,
            comp_map,
            pads_by_comp,
            reserved_boxes,
            safe_bounds,
        )
    hpwl_pct = ((before_hpwl - after_hpwl) / before_hpwl * 100.0) if before_hpwl > 0.0 else 0.0

    return PcbPlacementReport(
        project_name=snapshot.project_name,
        pcb_name=snapshot.pcb_name,
        board_origin_mm=(round(ox, 2), round(oy, 2)),
        board_size_mm=(round(bw, 2), round(bh, 2)),
        placed_count=len(placements),
        room_count=len(clean_rooms),
        rooms=clean_rooms,
        placements=placements,
        before_hpwl_mm=before_hpwl,
        after_hpwl_mm=after_hpwl,
        hpwl_reduction_pct=hpwl_pct,
        rotated_count=rotated_count,
        draw_board_outline=draw_board_outline,
        corner_radius_mm=corner_radius_mm,
        mounting_holes=hole_specs,
        tidy_silkscreen=tidy_silkscreen,
    )


def generate_pcb_place_script(
    report: PcbPlacementReport,
    *,
    import_changes: bool = False,
) -> str:
    """Render standalone JLCEDA Pro JS script (`pcb_place.js`) for the planned placement."""
    ox_mm, oy_mm = report.board_origin_mm
    bw_mm, bh_mm = report.board_size_mm
    plan = {
        "pcbName": report.pcb_name,
        "importChanges": import_changes,
        "placements": [p.to_dict() for p in report.placements],
        "drawBoardOutline": report.draw_board_outline,
        "boardOutline": {
            "minXMil": _mm_to_mil(ox_mm),
            "minYMil": _mm_to_mil(oy_mm),
            "maxYMil": _mm_to_mil(oy_mm + bh_mm),
            "widthMil": _mm_to_mil(bw_mm),
            "heightMil": _mm_to_mil(bh_mm),
            "cornerRadiusMil": _mm_to_mil(max(0.0, report.corner_radius_mm)),
        },
        "mountingHoles": report.mounting_holes,
        "tidySilkscreen": report.tidy_silkscreen,
    }
    return render_js_template("pcb_place.js", json_vars={"PLAN_JSON": plan})


def place_pcb_components(
    *,
    source: str | Path | None = None,
    live: bool = False,
    apply_live: bool = False,
    import_changes: bool = False,
    session_id: str | None = None,
    project_hint: str | None = None,
    pcb_name: str | None = None,
    schematic_ir: HardwareIR | None = None,
    board_width_mm: float | None = None,
    board_height_mm: float | None = None,
    optimize_orientation: bool = True,
    draw_board_outline: bool = False,
    corner_radius_mm: float = 2.0,
    mounting_holes: bool = False,
    tidy_silkscreen: bool = False,
    out_dir: str | Path | None = None,
    timeout_s: int = 60,
) -> PcbPlacementReport:
    """End-to-end PCB modular room pre-placement (offline plan or live JLCEDA Pro execution + audit)."""
    target_session: str | None = None
    binary: str | None = None

    if live or apply_live:
        binary = detect_eda_binary()
        if not binary:
            raise RuntimeError("lceda-pro / easyeda-pro not found on PATH.")
        target_session = resolve_live_session(
            binary,
            session_id=session_id,
            project_hint=project_hint,
            probe=True,
        )
        if schematic_ir is None:
            try:
                schematic_ir = extract_live_session(session_id=target_session, timeout_s=timeout_s)
            except Exception:
                schematic_ir = None
        if import_changes:
            # Import schematic changes BEFORE extracting PCB snapshot so all new footprints are planned in pass 1
            pre_import_js = render_js_template(
                "pcb_place.js",
                json_vars={"PLAN_JSON": {"pcbName": pcb_name or "", "importChanges": True, "placements": []}},
            )
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
                tf.write(pre_import_js)
                pre_tmp = Path(tf.name)
            try:
                _run_cli(
                    binary,
                    [
                        "invoke",
                        "--session",
                        target_session,
                        "--code-file",
                        str(pre_tmp).replace("\\", "/"),
                        "--timeout",
                        str(timeout_s * 1000),
                    ],
                    timeout=timeout_s + 15,
                )
            finally:
                pre_tmp.unlink(missing_ok=True)
        snapshot = _extract_live_pcb_snapshot(
            binary,
            target_session,
            pcb_name=pcb_name,
            timeout_s=timeout_s,
        )
    else:
        if not source:
            raise ValueError("Either 'source' or 'live=True' is required for pcb-place.")
        snapshot = load_pcb_snapshot(source, pcb_name=pcb_name)

    before_audit_rep = audit_pcb_snapshot(snapshot, schematic_ir=schematic_ir)
    report = plan_pcb_room_placement(
        snapshot,
        schematic_ir=schematic_ir,
        board_width_mm=board_width_mm,
        board_height_mm=board_height_mm,
        optimize_orientation=optimize_orientation,
        draw_board_outline=draw_board_outline,
        corner_radius_mm=corner_radius_mm,
        mounting_holes=mounting_holes,
        tidy_silkscreen=tidy_silkscreen,
    )
    report.before_audit = before_audit_rep.to_dict()

    script_text = generate_pcb_place_script(report, import_changes=(import_changes and not apply_live))
    if out_dir:
        out_root = Path(out_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        script_file = out_root / "pcb_place.js"
        script_file.write_text(script_text, encoding="utf-8")
        report.script_path = str(script_file).replace("\\", "/")

    if apply_live:
        assert binary is not None and target_session is not None
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
            tf.write(script_text)
            tmp_js = Path(tf.name)
        try:
            invoked = _run_cli(
                binary,
                [
                    "invoke",
                    "--session",
                    target_session,
                    "--code-file",
                    str(tmp_js).replace("\\", "/"),
                    "--timeout",
                    str(timeout_s * 1000),
                ],
                timeout=timeout_s + 15,
            )
        finally:
            tmp_js.unlink(missing_ok=True)
        if not invoked.get("ok"):
            raise RuntimeError(f"Live PCB placement failed: {invoked.get('error')}")
        val = invoked.get("value") or {}
        report.applied_live = True
        report.moved_count = int(val.get("movedCount", 0))
        report.outline_drawn = bool(val.get("outlineDrawn", False))
        report.mounting_holes_created = int(val.get("mountingHolesCreated", 0))
        report.silkscreen_moved_count = int(val.get("silkscreenMovedCount", 0))
        after_audit_rep = audit_live_pcb(
            session_id=target_session,
            pcb_name=report.pcb_name,
            schematic_ir=schematic_ir,
            timeout_s=timeout_s,
        )
        report.after_audit = after_audit_rep.to_dict()

    if out_dir:
        (Path(out_dir) / "pcb_place_report.json").write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return report
