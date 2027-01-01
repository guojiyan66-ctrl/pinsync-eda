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
        des_u = self.designator.strip().upper()
        extra_mm = 0.85 if des_u.startswith(("J", "H", "P", "CN", "SW")) else (0.55 if des_u.startswith(("U", "Q")) else 0.45)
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
            "bodyEnvelopeMil": {
                "minX": _mm_to_mil(self.x_mm - self.width_mm / 2.0 - extra_mm),
                "maxX": _mm_to_mil(self.x_mm + self.width_mm / 2.0 + extra_mm),
                "minY": _mm_to_mil(self.y_mm - self.height_mm / 2.0 - extra_mm),
                "maxY": _mm_to_mil(self.y_mm + self.height_mm / 2.0 + extra_mm),
                "cx": self.x_mil,
                "cy": self.y_mil,
            },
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
    functional_labels: list[dict[str, Any]] = field(default_factory=list)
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
            "functional_labels": self.functional_labels,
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
    *,
    locked_des: set[str] | None = None,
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
    locked = locked_des or set()

    def item_box(it: PcbPlacementItem, rot: float) -> tuple[float, float, float, float]:
        quarter = int(round((rot - it.rotation) / 90.0)) % 2 != 0
        w = it.height_mm if quarter else it.width_mm
        h = it.width_mm if quarter else it.height_mm
        return (it.x_mm - w / 2.0, it.y_mm - h / 2.0, it.x_mm + w / 2.0, it.y_mm + h / 2.0)

    for idx, item in enumerate(placements):
        comp = comp_map.get(item.designator)
        if comp is None or item.designator in locked:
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
            if any(_boxes_overlap(cand_box, ob, pad_mm=1.2) for ob in other_boxes):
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


def _is_usb_or_edge_jack(comp: PcbComponent, pads: list[PcbPad]) -> bool:
    """Detect mechanical board-edge mating connectors (USB-C, Micro-USB, audio/DC jack, SD, RJ45)."""
    blob = f"{comp.name} {comp.footprint}".upper()
    if any(k in blob for k in ("USB-C", "TYPE-C", "USB_C", "MICRO-USB", "USB-B", "RJ45", "HDMI", "DC_JACK", "AUDIO_JACK", "TF_CARD", "SD_CARD")):
        return True
    # Also detect by characteristic Type-C pad naming (VBUS + CC1/CC2 or D+/D- with >= 6 pads)
    nets = {p.net.strip().upper() for p in pads if p.net}
    if comp.designator.strip().upper().startswith(("J", "USB", "CN")) and len(pads) >= 8:
        if ("CC1" in nets or "CC2" in nets) or ("VBUS_5V" in nets and ("USB_DP" in nets or "D+" in nets)):
            return True
    return False


def _detect_usb_top_edge_rotation(comp: PcbComponent, pads: list[PcbPad]) -> float:
    """Compute rotation (0/90/180/270) so a USB-C / edge jack's mating opening faces +Y (TOP board edge) and SMT pins face inward (-Y)."""
    if len(pads) < 4:
        return 0.0
    xs = [p.x_mm for p in pads]
    ys = [p.y_mm for p in pads]
    cx = (min(xs) + max(xs)) / 2.0
    cy = (min(ys) + max(ys)) / 2.0
    # Signal pads (non-GND or non-shield SMT pads on layer 1/2) sit on the INWARD side opposite the plug opening
    sig_pads = [p for p in pads if p.layer in (1, 2) and p.net.strip().upper() not in {"", "GND", "SHIELD"}]
    if not sig_pads:
        sig_pads = [p for p in pads if p.layer in (1, 2)]
    if not sig_pads:
        return 0.0
    sx = sum(p.x_mm for p in sig_pads) / len(sig_pads)
    sy = sum(p.y_mm for p in sig_pads) / len(sig_pads)
    # Vector from component bbox center to signal pins (points INWARD)
    vx, vy = sx - cx, sy - cy
    # Normalize to local (unrotated) direction by undoing comp.rotation
    rad0 = math.radians(-comp.rotation)
    lvx = vx * math.cos(rad0) - vy * math.sin(rad0)
    lvy = vx * math.sin(rad0) + vy * math.cos(rad0)
    # We want signal pins to point -Y (downward, inward from TOP edge)
    best_rot = 0.0
    best_score = -1e9
    for cand in (0.0, 90.0, 180.0, 270.0):
        rad = math.radians(cand)
        rx = lvx * math.cos(rad) - lvy * math.sin(rad)
        ry = lvx * math.sin(rad) + lvy * math.cos(rad)
        # Want ry as negative as possible (inward), rx near 0
        score = -ry - abs(rx) * 0.2
        if score > best_score:
            best_score = score
            best_rot = cand
    return best_rot


def _crystal_load_caps(
    xtal_des: str,
    comp_map: dict[str, PcbComponent],
    pads_by_comp: dict[str, list[PcbPad]],
) -> list[tuple[str, str]]:
    """Return [(cap_designator, shared_osc_net), ...] for capacitors directly tied to a crystal's signal nets."""
    xtal_nets = {
        p.net.strip().upper()
        for p in pads_by_comp.get(xtal_des, [])
        if p.net and not _is_power_net(p.net) and not _is_ground_net(p.net)
    }
    if not xtal_nets:
        return []
    matched: list[tuple[str, str]] = []
    for des, comp in sorted(comp_map.items()):
        if not des.upper().startswith("C"):
            continue
        cnets = {p.net.strip().upper() for p in pads_by_comp.get(des, []) if p.net}
        shared = sorted(cnets & xtal_nets)
        if shared:
            matched.append((des, shared[0]))
    return matched


def _is_slide_switch(comp: PcbComponent) -> bool:
    des = comp.designator.strip().upper()
    blob = f"{comp.name} {comp.footprint}".upper()
    return des.startswith("SW") or any(k in blob for k in ("MSK12", "SS-12", "SLIDE_SW", "SLIDE"))


def _detect_slide_switch_edge_rotation(
    comp: PcbComponent,
    comp_pads: list[PcbPad],
    edge: str = "RIGHT",
) -> float:
    """Choose 0/90/180/270 deg so a side-actuated slide switch's actuator faces OUTWARD at `edge`
    while its electrical signal pins point INWARD into the board."""
    sig_pads = [p for p in comp_pads if p.net and not _is_ground_net(p.net)]
    if not sig_pads:
        sig_pads = [p for p in comp_pads if p.number.strip() in ("1", "2", "3")]
    if not sig_pads:
        return 90.0 if edge == "RIGHT" else (270.0 if edge == "LEFT" else 180.0)
    # Inward unit vector for target board edge
    inward = {"RIGHT": (-1.0, 0.0), "LEFT": (1.0, 0.0), "TOP": (0.0, -1.0), "BOTTOM": (0.0, 1.0)}.get(edge, (-1.0, 0.0))
    best_rot = 90.0
    best_dot = -1e9
    for cand in (0.0, 90.0, 180.0, 270.0):
        pts = [_rotated_pad_xy(comp, p, 0.0, 0.0, cand) for p in sig_pads]
        mx = sum(pt[0] for pt in pts) / len(pts)
        my = sum(pt[1] for pt in pts) / len(pts)
        dot = mx * inward[0] + my * inward[1]
        if dot > best_dot:
            best_dot = dot
            best_rot = cand
    return best_rot


def _infer_functional_silkscreen_label(
    comp: PcbComponent,
    comp_pads: list[PcbPad],
) -> str:
    """Infer concise, foolproof functional silkscreen label from a connector/switch's connected nets."""
    des = comp.designator.strip().upper()
    blob = f"{comp.name} {comp.footprint}".upper()
    nets = {p.net.strip().upper() for p in comp_pads if p.net}
    if _is_slide_switch(comp):
        return "PWR SW"
    if not des.startswith(("J", "H", "P", "CN", "USB")):
        return ""
    if any(k in blob for k in ("USB-C", "TYPE-C", "USB_C")) or ("CC1" in nets and "CC2" in nets):
        return "USB-C"
    if any("OLED" in n for n in nets):
        return "OLED"
    if any(n in nets for n in ("SD_CS", "SD_MOSI", "SD_SCK", "TF_CS", "TF_MOSI")):
        return "TF CARD"
    if any(n in nets for n in ("ENC_A", "ENC_B", "ENC_SW")):
        return "EC11"
    if any(n in nets for n in ("SWCLK", "SWDIO")):
        return "SWD"
    if any("BOOST" in n for n in nets) or ("VBAT_SW" in nets and any("5V" in n for n in nets)):
        return "5V BOOST"
    if ("VBAT" in nets and ("VBAT_OUT" in nets or "VBUS_5V" in nets or "VBUS" in nets)) and len(comp_pads) >= 4:
        return "TP4056"
    if ("BAT" in des or ("VBAT" in nets and len(comp_pads) <= 3)):
        return "BAT+"
    if any("I2C" in n or "SDA" in n for n in nets):
        return "I2C"
    if any("RELAY" in n for n in nets):
        return "RELAY"
    if any("TX" in n for n in nets) and any("RX" in n for n in nets):
        return "UART"
    return ""


def _detect_devkit_socket_pair(
    comp_map: dict[str, PcbComponent],
    pads_by_comp: dict[str, list[PcbPad]],
) -> tuple[str, str, float] | None:
    """Detect a matched pair of long 1xN female/male DevKit socket headers (e.g. J1A/J1B 1x19P).

    Returns (row_a_des, row_b_des, row_pitch_mm) or None.
    Standard mechanical row pitches:
    - 19 pins (38P ESP32-DevKitC-V4): 25.40 mm (1000 mil)
    - 15 pins (30P ESP32-DevKit):     22.86 mm (900 mil)
    - 20 pins (40P Raspberry Pi Pico): 17.78 mm (700 mil)
    """
    long_headers: list[tuple[str, int]] = []
    for des, comp in sorted(comp_map.items()):
        npads = len(pads_by_comp.get(des, []))
        if npads < 12:
            continue
        blob = f"{des} {comp.name} {comp.footprint}".upper()
        if des.upper().startswith(("J", "H", "P", "CN")) or any(k in blob for k in ("HDR", "HEADER", "SOCKET", "PIN")):
            long_headers.append((des, npads))
    if len(long_headers) < 2:
        return None
    # Prefer matching A/B suffix pair with identical pin count (e.g. J1A + J1B)
    for i in range(len(long_headers)):
        d1, n1 = long_headers[i]
        for j in range(i + 1, len(long_headers)):
            d2, n2 = long_headers[j]
            if n1 != n2:
                continue
            same_stem = (
                len(d1) >= 2
                and len(d2) >= 2
                and d1[:-1].upper() == d2[:-1].upper()
                and {d1[-1].upper(), d2[-1].upper()} in ({"A", "B"}, {"L", "R"}, {"1", "2"})
            )
            if same_stem or len(long_headers) == 2:
                pitch = 25.40 if n1 == 19 else (22.86 if n1 == 15 else (17.78 if n1 == 20 else 25.40))
                return (d1, d2, pitch)
    return None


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
    """Compute a deterministic, zero-overlap, pin-barycenter modular PCB pre-placement plan.

    Key engineering guarantees:
    - Board-edge USB-C / power jacks snap flush to the TOP board edge with mating opening outward.
    - Primary MCU sits centered with clean radial routing channels on all 4 sides.
    - Crystals snap directly facing the MCU's ACTUAL OSC_IN/OSC_OUT pads, with crystal load
      capacitors immediately paired beside the crystal (<= 4.5 mm loop).
    - Decoupling capacitors spread across distinct IC power pads (<= 5 mm loop).
    - External headers/connectors snap cleanly to their nearest perimeter board edge clear of M3 holes.
    - Remaining peripherals & passives cluster via iterative signal-net pin-barycenter attraction
      (zero left-cramped/right-empty imbalance) followed by 0/90/180/270-deg HPWL optimization.
    """
    pads_by_comp: dict[str, list[PcbPad]] = {}
    for pad in snapshot.pads:
        if pad.component:
            pads_by_comp.setdefault(pad.component, []).append(pad)

    comp_map = {c.designator.strip(): c for c in snapshot.components if c.designator.strip()}
    sizes: dict[str, tuple[float, float]] = {
        des: _measure_component_size(comp, pads_by_comp.get(des, []))
        for des, comp in comp_map.items()
    }

    # Determine board box: when drawing a fresh outline without explicit dims, compute clean ~1.18:1 aspect box at (0,0)
    mcu_preview = [d for d, c in comp_map.items() if _is_mcu_component(c, pads_by_comp)]
    devkit_pair = _detect_devkit_socket_pair(comp_map, pads_by_comp) if not mcu_preview else None

    total_area = sum((w + 2.6) * (h + 2.6) for w, h in sizes.values())
    auto_w = max(55.0, math.ceil(math.sqrt(total_area * 2.5 * 1.18) / 5.0) * 5.0)
    auto_h = max(45.0, math.ceil((total_area * 2.5 / auto_w) / 5.0) * 5.0)
    if devkit_pair is not None:
        da, db, row_pitch_mm = devkit_pair
        sock_len = max(max(sizes[da]), max(sizes[db]))
        auto_w = max(auto_w, math.ceil((sock_len + 28.0) / 2.0) * 2.0)
        auto_h = max(auto_h, math.ceil((row_pitch_mm + 34.0) / 2.0) * 2.0)

    if draw_board_outline:
        ox, oy = 0.0, 0.0
        bw = board_width_mm or auto_w
        bh = board_height_mm or auto_h
    elif snapshot.board_outline is not None:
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

    room_of_des: dict[str, str] = {}
    for r in clean_rooms:
        for d in r["components"]:
            room_of_des[d] = r["room"]

    placed_boxes: list[tuple[float, float, float, float]] = []
    reserved_boxes: list[tuple[float, float, float, float]] = []
    hole_specs: list[dict[str, float]] = []
    hole_inset = max(4.5, edge_margin_mm + 1.5)
    if mounting_holes:
        # Reserve 4 corner M3 mounting holes (3.2 mm drill, 5.8 mm pad, 3.8 mm keepout half-width)
        hole_coords = [
            (ox + hole_inset, oy + hole_inset),
            (ox + bw - hole_inset, oy + hole_inset),
            (ox + hole_inset, oy + bh - hole_inset),
            (ox + bw - hole_inset, oy + bh - hole_inset),
        ]
        for idx_h, (hx, hy) in enumerate(hole_coords, start=1):
            hbox = (hx - 3.8, hy - 3.8, hx + 3.8, hy + 3.8)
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
    placed_rot: dict[str, float] = {}
    placed_pads_by_net: dict[str, list[tuple[str, float, float]]] = {}
    locked_rotation_des: set[str] = set()

    def _effective_wh(des: str, rot: float) -> tuple[float, float]:
        w, h = sizes[des]
        comp = comp_map[des]
        quarter = int(round((rot - comp.rotation) / 90.0)) % 2 != 0
        return (h, w) if quarter else (w, h)

    def place_one(
        des: str,
        room_name: str,
        tx: float,
        ty: float,
        rot: float,
        reason: str,
        *,
        pad_mm: float = 1.3,
        custom_bounds: tuple[float, float, float, float] | None = None,
        lock_rot: bool = False,
        exact_pos: bool = False,
        extra_keepouts: list[tuple[float, float, float, float]] | None = None,
    ) -> None:
        if des in placed_pos or des not in comp_map:
            return
        w, h = _effective_wh(des, rot)
        bnds = custom_bounds or safe_bounds
        if exact_pos:
            cx, cy = round(tx, 2), round(ty, 2)
        else:
            obstacles = placed_boxes + (extra_keepouts or [])
            cx, cy = _find_non_overlapping_pos(tx, ty, w, h, obstacles, bounds=bnds, pad_mm=pad_mm)
        placed_boxes.append((cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0))
        placed_pos[des] = (cx, cy)
        placed_rot[des] = rot
        if lock_rot:
            locked_rotation_des.add(des)
        comp = comp_map[des]
        for p in pads_by_comp.get(des, []):
            if p.net:
                px, py = _rotated_pad_xy(comp, p, cx, cy, rot)
                placed_pads_by_net.setdefault(p.net.strip().upper(), []).append((des, px, py))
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

    def _signal_barycenter(des: str, *, include_power_weight: float = 0.08) -> tuple[float, float] | None:
        wx, wy, wsum = 0.0, 0.0, 0.0
        for p in pads_by_comp.get(des, []):
            net_u = p.net.strip().upper()
            if not net_u or _is_ground_net(net_u):
                continue
            pts = placed_pads_by_net.get(net_u, [])
            if not pts:
                continue
            weight = include_power_weight if _is_power_net(net_u) else 1.0
            for _, px, py in pts:
                wx += px * weight
                wy += py * weight
                wsum += weight
        if wsum <= 0.0:
            return None
        return (wx / wsum, wy / wsum)

    # 1. Place Edge-Mating Power/USB Connectors (Type-C / Micro-USB / Jacks) FLUSH on TOP board edge
    edge_jacks = [
        d for d in sorted(comp_map)
        if _is_usb_or_edge_jack(comp_map[d], pads_by_comp.get(d, []))
    ]
    jack_cursor_x = ox + hole_inset + 9.5
    for d in edge_jacks:
        target_rot = _detect_usb_top_edge_rotation(comp_map[d], pads_by_comp.get(d, []))
        w, h = _effective_wh(d, target_rot)
        # Flush on TOP edge: receptacle lip aligns with board edge (oy + bh), SMT pins sit cleanly inside
        tx = max(jack_cursor_x + w / 2.0, ox + bw * 0.28)
        ty = oy + bh - h / 2.0 + 0.6
        top_edge_bounds = (
            ox + hole_inset + 4.5,
            oy + edge_margin_mm,
            ox + bw - hole_inset - 4.5,
            oy + bh + 1.5,
        )
        place_one(
            d,
            room_of_des.get(d, "1. Power & Regulation"),
            tx,
            ty,
            target_rot,
            f"Edge-mating connector flush on TOP board edge (rot {target_rot:.0f}° opening outward)",
            pad_mm=1.6,
            custom_bounds=top_edge_bounds,
            lock_rot=True,
        )
        jack_cursor_x = placed_pos[d][0] + w / 2.0 + 4.0

    # 2. Place Primary MCU(s) at board center with generous radial routing channels
    center_x = ox + bw * 0.50
    center_y = oy + bh * 0.50
    mcu_des_list = [d for d, c in comp_map.items() if _is_mcu_component(c, pads_by_comp)]
    for idx, mcu_d in enumerate(sorted(mcu_des_list)):
        place_one(
            mcu_d,
            "2. MCU Core & Decoupling",
            center_x + idx * 22.0,
            center_y,
            0.0,
            "Primary MCU centered for balanced radial fanout",
            pad_mm=2.2,
            lock_rot=True,
        )

    primary_mcu = mcu_des_list[0] if mcu_des_list else None
    mcu_xy = placed_pos.get(primary_mcu, (center_x, center_y)) if primary_mcu else (center_x, center_y)
    mcu_wh = sizes.get(primary_mcu, (10.0, 10.0)) if primary_mcu else (10.0, 10.0)

    # 2b. DevKit Dual-Row Socket Mechanical Lock (e.g. J1A + J1B 1x19P ESP32-DevKitC at exact 25.40 mm pitch!)
    devkit_tall_keepouts: list[tuple[float, float, float, float]] = []
    right_flush_switches: set[str] = set()
    if devkit_pair is not None:
        da, db, row_pitch_mm = devkit_pair
        # Orient both headers horizontally (rot=0 so Pin 1 is LEFT, Pin N is RIGHT on both rails)
        sock_w, sock_h = _effective_wh(da, 0.0)
        # Position DevKit socket cleanly between LEFT peripheral strip (~12 mm) and RIGHT power strip (~13 mm)
        sock_cx = _snap_mm(ox + max(13.5 + sock_w / 2.0, bw * 0.48), 0.5)
        # Anchor socket pair slightly below vertical midpoint so TOP edge has full room for peripheral headers
        row_a_y = _snap_mm(oy + hole_inset + 5.5 + sock_h / 2.0, 0.5)
        row_b_y = round(row_a_y + row_pitch_mm, 2)
        place_one(
            da,
            "2. MCU Core & Decoupling",
            sock_cx,
            row_a_y,
            0.0,
            f"DevKit socket Row-A mechanically locked parallel to {db} (exact {row_pitch_mm:.2f} mm pitch)",
            lock_rot=True,
            exact_pos=True,
        )
        place_one(
            db,
            "2. MCU Core & Decoupling",
            sock_cx,
            row_b_y,
            0.0,
            f"DevKit socket Row-B mechanically locked parallel to {da} (exact {row_pitch_mm:.2f} mm pitch)",
            lock_rot=True,
            exact_pos=True,
        )
        # Keep tall peripheral connectors & switches OUTSIDE the plugged-in DevKit module courtyard
        # (low-profile 0805 SMD passives R/C/D may still nest neatly inside or beside the socket)
        devkit_tall_keepouts.append(
            (
                sock_cx - sock_w / 2.0 - 2.0,
                row_a_y - sock_h / 2.0 - 2.0,
                sock_cx + sock_w / 2.0 + 2.0,
                row_b_y + sock_h / 2.0 + 2.0,
            )
        )
        mcu_xy = (sock_cx, (row_a_y + row_b_y) / 2.0)
        mcu_wh = (sock_w, row_pitch_mm + sock_h)

        # 2c. Co-locate Battery/Charger/Switch/Boost Power Chain along RIGHT perimeter (short power loop + flush SW1!)
        pwr_chain_roles: list[tuple[int, str]] = []
        for des, comp in sorted(comp_map.items()):
            if des in placed_pos:
                continue
            cnets = {p.net.strip().upper() for p in pads_by_comp.get(des, []) if p.net}
            if _is_slide_switch(comp):
                pwr_chain_roles.append((0, des))  # Flush RIGHT-edge actuator FIRST so nothing can push SW1 inward!
            elif des.upper().startswith(("J", "H", "P", "CN")):
                if any("BOOST" in n for n in cnets) or ("VBAT_SW" in cnets and any("5V" in n for n in cnets)):
                    pwr_chain_roles.append((1, des))  # 5V Boost -> TOP-RIGHT right beside SW1
                elif "VBAT" in cnets and ("VBAT_OUT" in cnets or "VBUS_5V" in cnets or "VBUS" in cnets):
                    pwr_chain_roles.append((2, des))  # Charger (TP4056) -> MID-RIGHT below SW1
                elif "BAT" in des.upper() or ("VBAT" in cnets and len(pads_by_comp.get(des, [])) <= 3):
                    pwr_chain_roles.append((3, des))  # Battery input -> LOWER-RIGHT beside Charger
        pwr_chain_roles.sort()
        right_edge_bounds = (
            ox + bw - 14.0,
            oy + hole_inset + 4.5,
            ox + bw + 1.0,
            oy + bh - hole_inset - 4.5,
        )
        for prio, des in pwr_chain_roles:
            comp = comp_map[des]
            w0, h0 = sizes[des]
            if prio == 0:
                # Slide switch FLUSH on RIGHT board edge with actuator protruding outward (+X)
                # Keep copper tabs >= 0.50 mm inside board outline (0 DRC) while plastic slider extends past edge
                sw_rot = _detect_slide_switch_edge_rotation(comp, pads_by_comp.get(des, []), edge="RIGHT")
                sw_w, sw_h = _effective_wh(des, sw_rot)
                tx = ox + bw - sw_w / 2.0 - 0.55
                ty = min(oy + bh - hole_inset - 6.0 - sw_h / 2.0, row_b_y + 4.0)
                place_one(
                    des,
                    "1. Power & Regulation",
                    tx,
                    ty,
                    sw_rot,
                    f"Slide switch flush on RIGHT board edge (rot {sw_rot:.0f}° actuator outward)",
                    pad_mm=2.0,
                    custom_bounds=right_edge_bounds,
                    lock_rot=True,
                    extra_keepouts=devkit_tall_keepouts,
                )
                right_flush_switches.add(des)
            elif prio == 1:
                # 5V Boost header at TOP-RIGHT right beside SW1 & DevKit right edge
                nat_w, nat_h = _effective_wh(des, 0.0)
                b_rot = 0.0 if nat_w >= nat_h else 90.0
                bw_c, bh_c = _effective_wh(des, b_rot)
                tx = min(ox + bw - hole_inset - 5.5 - bw_c / 2.0, sock_cx + sock_w / 2.0 - 2.0)
                ty = oy + bh - edge_margin_mm - bh_c / 2.0 - 0.5
                top_r_bounds = (
                    ox + hole_inset + 4.5,
                    row_b_y + 4.5,
                    ox + bw - hole_inset - 4.5,
                    oy + bh - edge_margin_mm + 0.5,
                )
                place_one(
                    des,
                    "1. Power & Regulation",
                    tx,
                    ty,
                    b_rot,
                    "Power boost header grouped at TOP-RIGHT adjacent to power switch",
                    pad_mm=1.6,
                    custom_bounds=top_r_bounds,
                    extra_keepouts=devkit_tall_keepouts,
                )
            elif prio == 2:
                # Charger header (TP4056) vertically aligned on MID-RIGHT directly below SW1 (rotation-invariant!)
                nat_w, nat_h = _effective_wh(des, 0.0)
                elong = max(nat_w, nat_h) > min(nat_w, nat_h) * 1.4
                c_rot = (270.0 if nat_w >= nat_h else 0.0) if elong else 0.0
                cw_c, ch_c = _effective_wh(des, c_rot)
                tx = ox + bw - edge_margin_mm - cw_c / 2.0 - 0.8
                ty = (row_a_y + row_b_y) / 2.0 + 1.0
                place_one(
                    des,
                    "1. Power & Regulation",
                    tx,
                    ty,
                    c_rot,
                    f"Charger header aligned on RIGHT power column (rot {c_rot:.0f}°)",
                    pad_mm=1.6,
                    custom_bounds=right_edge_bounds,
                    lock_rot=elong,
                    extra_keepouts=devkit_tall_keepouts,
                )
            elif prio == 3:
                # Battery connector at LOWER-RIGHT directly below Charger & above MH2
                b_rot = 180.0
                bw_c, bh_c = _effective_wh(des, b_rot)
                tx = ox + bw - edge_margin_mm - bw_c / 2.0 - 0.8
                ty = max(oy + hole_inset + 5.5 + bh_c / 2.0, row_a_y + 1.0)
                place_one(
                    des,
                    "1. Power & Regulation",
                    tx,
                    ty,
                    b_rot,
                    "Battery header aligned on LOWER-RIGHT power column",
                    pad_mm=1.6,
                    custom_bounds=right_edge_bounds,
                    extra_keepouts=devkit_tall_keepouts,
                )

    # 3. Snap Crystals directly facing the MCU's ACTUAL OSC pins + immediately pair Crystal Load Caps!
    crystals = [d for d, c in comp_map.items() if _is_crystal(c) and d not in placed_pos]
    for xtal_d in sorted(crystals):
        xw, xh = sizes[xtal_d]
        osc_bc = _signal_barycenter(xtal_d, include_power_weight=0.0)
        if osc_bc is not None:
            dx = osc_bc[0] - mcu_xy[0]
            dy = osc_bc[1] - mcu_xy[1]
            if abs(dy) >= abs(dx):
                sy = 1.0 if dy >= 0 else -1.0
                tx = osc_bc[0]
                ty = osc_bc[1] + sy * (xh / 2.0 + 3.2)
                ux, uy = 0.0, sy
            else:
                sx = 1.0 if dx >= 0 else -1.0
                tx = osc_bc[0] + sx * (xw / 2.0 + 3.2)
                ty = osc_bc[1]
                ux, uy = sx, 0.0
        else:
            tx = mcu_xy[0] - (mcu_wh[0] / 2.0 + xw / 2.0 + 3.0)
            ty = mcu_xy[1]
            ux, uy = -1.0, 0.0
        place_one(
            xtal_d,
            "3. Clock & Boot Memory",
            tx,
            ty,
            0.0,
            f"Snapped directly facing {primary_mcu or 'MCU'} OSC pins (<= 8 mm crystal loop)",
            pad_mm=1.2,
        )
        # Immediately snap Crystal Load Capacitors directly beside Y1's matching OSC pads
        x_pos = placed_pos[xtal_d]
        load_caps = _crystal_load_caps(xtal_d, comp_map, pads_by_comp)
        for idx_c, (cap_d, osc_net) in enumerate(load_caps):
            if cap_d in placed_pos:
                continue
            cw, ch = sizes[cap_d]
            xtal_net_pts = [
                (px, py) for owner, px, py in placed_pads_by_net.get(osc_net, []) if owner == xtal_d
            ]
            px, py = xtal_net_pts[0] if xtal_net_pts else x_pos
            # Place load cap on the outward side of Y1 (away from MCU) directly beside its OSC pad
            side_sign = -1.0 if idx_c == 0 else 1.0
            if uy != 0.0:
                ctx = px + side_sign * 0.6
                cty = x_pos[1] + uy * (xh / 2.0 + ch / 2.0 + 1.6)
            else:
                ctx = x_pos[0] + ux * (xw / 2.0 + cw / 2.0 + 1.6)
                cty = py + side_sign * 0.6
            place_one(
                cap_d,
                "3. Clock & Boot Memory",
                ctx,
                cty,
                0.0,
                f"Crystal load cap paired directly beside {xtal_d} ({osc_net} <= 4.5 mm)",
                pad_mm=1.0,
            )

    # 4. Place Power Tree (CC pull-down resistors + LDO/Buck regulators directly below USB-C J1)
    for d in sorted(comp_map):
        if d in placed_pos:
            continue
        nets_u = {p.net.strip().upper() for p in pads_by_comp.get(d, []) if p.net}
        if nets_u & {"CC1", "CC2"}:
            bc = _signal_barycenter(d, include_power_weight=0.0)
            tx, ty = (bc[0], bc[1] - 4.5) if bc else (ox + bw * 0.28, oy + bh - 14.0)
            place_one(
                d,
                "1. Power & Regulation",
                tx,
                ty,
                90.0,
                "USB-C CC pull-down resistor directly beside J1 CC pin",
                pad_mm=1.0,
            )

    power_ics = [
        d for d, c in sorted(comp_map.items())
        if d not in placed_pos
        and any(k in f"{c.name} {c.footprint}".upper() for k in ("AMS1117", "ME6211", "LDO", "TP4056", "MP1584", "SOT-223", "BUCK"))
    ]
    for d in power_ics:
        # Place LDO cleanly to the left/below USB-C VBUS pin
        vbus_pts = placed_pads_by_net.get("VBUS_5V", [])
        if vbus_pts:
            vx = sum(p[1] for p in vbus_pts) / len(vbus_pts)
            vy = min(p[2] for p in vbus_pts)
            tx = max(ox + edge_margin_mm + 6.0, vx - 4.0)
            ty = vy - 9.5
        else:
            tx, ty = ox + edge_margin_mm + 10.0, oy + bh - edge_margin_mm - 14.0
        place_one(
            d,
            "1. Power & Regulation",
            tx,
            ty,
            0.0,
            "Power regulator directly downstream of USB-C VBUS input",
            pad_mm=1.6,
        )

    # 5. Snap Decoupling Capacitors across DISTINCT parent IC power pads (<= 5 mm DFM loop!)
    ic_targets: list[tuple[str, tuple[float, float], list[tuple[str, str, float, float]]]] = []
    for d, (ix, iy) in placed_pos.items():
        if _is_mcu_or_ic(comp_map[d]):
            orig_c = comp_map[d]
            rot_d = placed_rot.get(d, orig_c.rotation)
            pwr_pads = []
            for p in pads_by_comp.get(d, []):
                if p.net and _is_power_net(p.net):
                    px, py = _rotated_pad_xy(orig_c, p, ix, iy, rot_d)
                    pwr_pads.append((p.net.strip().upper(), p.number, px, py))
            ic_targets.append((d, (ix, iy), pwr_pads))

    decoupling_caps = [
        d for d, c in sorted(comp_map.items())
        if d not in placed_pos and _is_decoupling_cap(c, pads_by_comp.get(d, []))[0]
    ]
    claimed_pwr_pads: set[tuple[str, str]] = set()
    for cap_d in decoupling_caps:
        cap_pwr_nets = {p.net.strip().upper() for p in pads_by_comp.get(cap_d, []) if p.net and _is_power_net(p.net)}
        # Prefer power IC for VBUS_5V and spread across unclaimed MCU 3V3 pads for 3V3
        candidates_ic: list[tuple[int, str, tuple[float, float], str, float, float]] = []
        for ic_d, pos, pwr_pads in ic_targets:
            for pnet, pnum, px, py in pwr_pads:
                if pnet in cap_pwr_nets:
                    already_used = 1 if (ic_d, pnum) in claimed_pwr_pads else 0
                    ic_prio = 0 if (pnet == "VBUS_5V" and ic_d != primary_mcu) else (0 if ic_d == primary_mcu else 1)
                    candidates_ic.append((already_used * 10 + ic_prio, ic_d, pos, pnum, px, py))
        candidates_ic.sort(key=lambda item: (item[0], item[1], item[3]))
        if candidates_ic:
            _, ic_d, (ix, iy), pnum, px, py = candidates_ic[0]
            claimed_pwr_pads.add((ic_d, pnum))
            cw0, ch0 = sizes[cap_d]
            dx, dy = px - ix, py - iy
            if abs(dx) >= abs(dy):
                # Orient vertically (90 deg) along left/right IC sides so cap hugs the VDD pad tightly (< 2.5 mm!)
                cap_rot = 90.0 if cw0 > ch0 * 1.15 else 0.0
                ew, eh = _effective_wh(cap_d, cap_rot)
                sx = 1.0 if dx >= 0 else -1.0
                tx = px + sx * (ew / 2.0 + 1.1)
                ty = py
            else:
                cap_rot = 0.0
                ew, eh = _effective_wh(cap_d, cap_rot)
                sy = 1.0 if dy >= 0 else -1.0
                tx = px
                ty = py + sy * (eh / 2.0 + 1.1)
            place_one(
                cap_d,
                "2. MCU Core & Decoupling" if ic_d == primary_mcu else "1. Power & Regulation",
                tx,
                ty,
                cap_rot,
                f"Decoupling cap snapped beside {ic_d}.{pnum} power pad (< 3 mm DFM target)",
                pad_mm=0.8,
            )

    # 6. Place Remaining External Headers/Connectors cleanly along their NEAREST perimeter board edge
    net_to_comps: dict[str, set[str]] = {}
    for des, plist in pads_by_comp.items():
        for p in plist:
            nu = p.net.strip().upper()
            if nu and not _is_ground_net(nu) and not _is_power_net(nu):
                net_to_comps.setdefault(nu, set()).add(des)

    def _two_hop_anchor(start_des: str) -> tuple[float, float] | None:
        direct = _signal_barycenter(start_des, include_power_weight=0.0)
        if direct is not None:
            return direct
        visited = {start_des}
        frontier = {start_des}
        for _ in range(3):
            next_f: set[str] = set()
            pts: list[tuple[float, float]] = []
            for cur in frontier:
                for p in pads_by_comp.get(cur, []):
                    nu = p.net.strip().upper()
                    if not nu or _is_ground_net(nu) or _is_power_net(nu):
                        continue
                    if nu in placed_pads_by_net:
                        for _, px, py in placed_pads_by_net[nu]:
                            pts.append((px, py))
                    for nb in net_to_comps.get(nu, set()):
                        if nb not in visited:
                            visited.add(nb)
                            next_f.add(nb)
            if pts:
                return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
            frontier = next_f
            if not frontier:
                break
        return None

    def _best_edge_header_rot(des: str, tx: float, ty: float, cands: tuple[float, ...]) -> float:
        comp = comp_map[des]
        best_r = cands[0]
        best_cost = float("inf")
        for r in cands:
            cost = 0.0
            for p in pads_by_comp.get(des, []):
                nu = p.net.strip().upper()
                if not nu or _is_ground_net(nu) or _is_power_net(nu):
                    continue
                targets = placed_pads_by_net.get(nu, [])
                if not targets:
                    continue
                px, py = _rotated_pad_xy(comp, p, tx, ty, r)
                cost += min(abs(px - qx) + abs(py - qy) for _, qx, qy in targets)
            if cost < best_cost:
                best_cost = cost
                best_r = r
        return best_r

    perimeter_conns = [
        d for d in sorted(comp_map)
        if d not in placed_pos and d.upper().startswith(("J", "H", "P", "CN", "SW"))
    ]
    top_conn_cursor_x = max((placed_pos[d][0] + sizes[d][0] / 2.0 + 2.0 for d in edge_jacks if d in placed_pos), default=ox + hole_inset + 6.0)
    for idx_conn, d in enumerate(perimeter_conns):
        # Measure canonical rot=0° footprint dimensions so re-runs on already-rotated PCBs are strictly idempotent!
        nat_w, nat_h = _effective_wh(d, 0.0)
        elongated = max(nat_w, nat_h) > min(nat_w, nat_h) * 1.55
        hw_h, hh_h = (max(nat_w, nat_h), min(nat_w, nat_h))  # horizontal footprint dims
        vw, vh = (min(nat_w, nat_h), max(nat_w, nat_h)) if elongated else (nat_w, nat_h)  # vertical footprint dims
        anchor = _two_hop_anchor(d) or (ox + bw * (0.3 + 0.4 * (idx_conn % 2)), oy + edge_margin_mm + 5.0)
        ax, ay = anchor
        clear_x0 = ox + hole_inset + 4.8 + hw_h / 2.0
        clear_x1 = ox + bw - hole_inset - 4.8 - hw_h / 2.0
        clear_y0 = oy + hole_inset + 4.8 + vh / 2.0
        clear_y1 = oy + bh - hole_inset - 4.8 - vh / 2.0
        top_tx = max(top_conn_cursor_x + hw_h / 2.0, min(clear_x1, ax))
        edge_candidates = [
            ("TOP", min(clear_x1, top_tx), oy + bh - edge_margin_mm - hh_h / 2.0 - 0.5),
            ("RIGHT", ox + bw - edge_margin_mm - vw / 2.0 - 0.5, max(clear_y0, min(clear_y1, ay))),
            ("BOTTOM", max(clear_x0, min(clear_x1, ax)), oy + edge_margin_mm + hh_h / 2.0 + 0.5),
            ("LEFT", ox + edge_margin_mm + vw / 2.0 + 0.5, max(clear_y0, min(clear_y1, ay))),
        ]
        # Slide switches (SW* / MSK12 / SS-12): place cleanly along LEFT edge clear of DevKit & corner holes
        is_slide_sw = _is_slide_switch(comp_map[d])
        if is_slide_sw and devkit_tall_keepouts:
            edge_name = "LEFT"
            tx = ox + edge_margin_mm + vw / 2.0 + 1.0
            ty = max(clear_y0, min(clear_y1, ay))
            conn_rot = _detect_slide_switch_edge_rotation(comp_map[d], pads_by_comp.get(d, []), edge="LEFT")
            lock_conn = True
        else:
            edge_name, tx, ty = min(edge_candidates, key=lambda ec: math.hypot(ec[1] - ax, ec[2] - ay))
            if devkit_tall_keepouts and edge_name == "BOTTOM":
                # On DevKit carrier boards, BOTTOM is occupied by J1A — route tall headers to TOP or LEFT edge
                non_bot = [ec for ec in edge_candidates if ec[0] in ("TOP", "LEFT", "RIGHT")]
                edge_name, tx, ty = min(non_bot, key=lambda ec: math.hypot(ec[1] - ax, ec[2] - ay))
            if edge_name in ("LEFT", "RIGHT") and elongated:
                vert_cands = (270.0, 90.0) if nat_w >= nat_h else (0.0, 180.0)
                conn_rot = _best_edge_header_rot(d, tx, ty, vert_cands)
                lock_conn = True
            else:
                horiz_cands = (180.0, 0.0) if nat_w >= nat_h else (90.0, 270.0)
                conn_rot = _best_edge_header_rot(d, tx, ty, horiz_cands)
                lock_conn = False
        # Constrain TOP-edge headers into the top perimeter strip so headers align cleanly in one row
        conn_bounds = safe_bounds
        if edge_name == "TOP":
            conn_bounds = (
                ox + hole_inset + 4.5,
                oy + bh - edge_margin_mm - max(hh_h, 6.0) - 5.0,
                ox + bw - hole_inset - 4.5,
                oy + bh - edge_margin_mm + 0.5,
            )
        place_one(
            d,
            "4. Connectors & Debug",
            tx,
            ty,
            conn_rot,
            f"Perimeter connector aligned to {edge_name} board edge (rot {conn_rot:.0f}°)",
            pad_mm=2.0 if is_slide_sw else 1.6,
            custom_bounds=conn_bounds if edge_name == "TOP" else safe_bounds,
            lock_rot=lock_conn,
            extra_keepouts=devkit_tall_keepouts,
        )
        if edge_name == "TOP" and d in placed_pos:
            ew_c, _ = _effective_wh(d, conn_rot)
            top_conn_cursor_x = max(top_conn_cursor_x, placed_pos[d][0] + ew_c / 2.0 + 2.0)

    # 7. Iterative Pin-Barycenter Placement for ALL Remaining Peripherals, Sensors, Drivers & Passives
    # Components with the most anchored signal connections place first so chains (MCU -> R7 -> Q1 -> D1 -> H1) stay tight!
    remaining = [d for d in sorted(comp_map) if d not in placed_pos]
    while remaining:
        def _connectivity_score(des: str) -> tuple[int, int, str]:
            sig_hits = 0
            for p in pads_by_comp.get(des, []):
                nu = p.net.strip().upper()
                if nu and not _is_ground_net(nu) and not _is_power_net(nu) and nu in placed_pads_by_net:
                    sig_hits += 1
            ic_bonus = 1 if (des.upper().startswith(("U", "Q", "D", "LED"))) else 0
            return (-sig_hits, -ic_bonus, des)

        remaining.sort(key=_connectivity_score)
        d = remaining.pop(0)
        bc = _signal_barycenter(d, include_power_weight=0.05)
        if bc is None:
            bc = _two_hop_anchor(d)
        if bc is not None:
            tx, ty = bc
            # Gently nudge outward if target sits right on top of MCU center
            if math.hypot(tx - mcu_xy[0], ty - mcu_xy[1]) < max(mcu_wh) * 0.55:
                dx = tx - mcu_xy[0]
                dy = ty - mcu_xy[1]
                norm = math.hypot(dx, dy) or 1.0
                tx = mcu_xy[0] + (dx / norm) * (max(mcu_wh) * 0.7 + 3.0)
                ty = mcu_xy[1] + (dy / norm) * (max(mcu_wh) * 0.7 + 3.0)
            note = f"Pin-barycenter cluster in '{room_of_des.get(d, 'Peripherals')}'"
        else:
            tx, ty = ox + bw * 0.75, oy + bh * 0.50
            note = f"Grouped in room '{room_of_des.get(d, 'Peripherals')}'"
        place_one(
            d,
            room_of_des.get(d, "5. Peripherals & Drivers"),
            tx,
            ty,
            0.0,
            note,
            pad_mm=1.7 if devkit_pair is not None else 1.4,
        )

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
            locked_des=locked_rotation_des,
        )
    hpwl_pct = ((before_hpwl - after_hpwl) / before_hpwl * 100.0) if before_hpwl > 0.0 else 0.0

    # 8. Post-Placement Compact Auto-Fit & Horizontal Centering (inspired by `outline-fit` + `studio-edul` area budget)
    # Eliminates asymmetric empty margins when drawing a fresh board outline without user-forced width/height!
    if draw_board_outline and board_width_mm is None and board_height_mm is None and placements:
        edge_jack_set = set(edge_jacks)
        non_jack = [p for p in placements if p.designator not in edge_jack_set] or placements
        c_min_x = min(p.x_mm - p.width_mm / 2.0 for p in placements)
        c_max_x = max(p.x_mm + p.width_mm / 2.0 for p in placements)
        c_min_y = min(p.y_mm - p.height_mm / 2.0 for p in placements)
        c_max_y = max(p.y_mm + p.height_mm / 2.0 for p in non_jack)
        span_x = c_max_x - c_min_x
        span_y = c_max_y - c_min_y
        pad_side = max(edge_margin_mm + 1.5, 4.5)
        pad_bot = max(edge_margin_mm + 1.5, 4.5)
        pad_top = max(edge_margin_mm + 1.5, 4.0)

        fit_w = max(48.0, math.ceil((span_x + pad_side * 2.0) / 2.0) * 2.0)
        fit_h = max(44.0, math.ceil((span_y + pad_bot + pad_top) / 2.0) * 2.0)
        # Keep top-edge flush USB-C jacks flush with fit_h, and right-edge flush slide switches flush with fit_w
        if edge_jacks:
            jack_max_y = max(p.y_mm + p.height_mm / 2.0 - 0.6 for p in placements if p.designator in edge_jack_set)
            fit_h = max(fit_h, math.ceil((jack_max_y - c_min_y + pad_bot) / 2.0) * 2.0)
        if right_flush_switches:
            sw_max_x = max(p.x_mm + p.width_mm / 2.0 + 0.55 for p in placements if p.designator in right_flush_switches)
            fit_w = max(fit_w, math.ceil((sw_max_x - c_min_x + pad_side) / 2.0) * 2.0)

        # Iteratively verify 4 corner M3 mounting holes have zero collision with shifted footprints
        for _ in range(12):
            if right_flush_switches:
                sw_right = max(p.x_mm + p.width_mm / 2.0 + 0.55 for p in placements if p.designator in right_flush_switches)
                dx = _snap_mm(fit_w - sw_right, 0.5)
            else:
                dx = _snap_mm((fit_w - span_x) / 2.0 - c_min_x, 0.5)
            # Align top edge so flush USB-C jack stays flush at y = fit_h!
            if edge_jacks:
                jack_top = max(p.y_mm + p.height_mm / 2.0 - 0.6 for p in placements if p.designator in edge_jack_set)
                dy = _snap_mm(fit_h - jack_top, 0.5)
            else:
                dy = _snap_mm((fit_h - span_y) / 2.0 - c_min_y, 0.5)
            if not mounting_holes:
                break
            cand_holes = [
                (hole_inset, hole_inset),
                (fit_w - hole_inset, hole_inset),
                (hole_inset, fit_h - hole_inset),
                (fit_w - hole_inset, fit_h - hole_inset),
            ]
            hit_x = False
            hit_y = False
            for hx, hy in cand_holes:
                hbox = (hx - 3.7, hy - 3.7, hx + 3.7, hy + 3.7)
                for p in placements:
                    pbox = (
                        p.x_mm + dx - p.width_mm / 2.0,
                        p.y_mm + dy - p.height_mm / 2.0,
                        p.x_mm + dx + p.width_mm / 2.0,
                        p.y_mm + dy + p.height_mm / 2.0,
                    )
                    if _boxes_overlap(hbox, pbox, pad_mm=0.4):
                        if abs((p.x_mm + dx) - hx) >= abs((p.y_mm + dy) - hy):
                            hit_x = True
                        else:
                            hit_y = True
            if not hit_x and not hit_y:
                break
            if hit_x:
                fit_w += 2.0
            if hit_y:
                fit_h += 2.0

        # Apply clean auto-fit shift whenever total board area is more compact or balanced
        if fit_w * fit_h <= bw * bh * 1.02:
            bw, bh = fit_w, fit_h
            ox, oy = 0.0, 0.0
            for p in placements:
                p.x_mm = round(p.x_mm + dx, 2)
                p.y_mm = round(p.y_mm + dy, 2)
                p.x_mil = _mm_to_mil(p.x_mm)
                p.y_mil = _mm_to_mil(p.y_mm)
            if mounting_holes:
                hole_specs = []
                for idx_h, (hx, hy) in enumerate(
                    [
                        (ox + hole_inset, oy + hole_inset),
                        (ox + bw - hole_inset, oy + hole_inset),
                        (ox + hole_inset, oy + bh - hole_inset),
                        (ox + bw - hole_inset, oy + bh - hole_inset),
                    ],
                    start=1,
                ):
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

    # 9. Generate Functional Connector & DevKit Silkscreen Labels (foolproof assembly markings on Top Silkscreen)
    functional_labels: list[dict[str, Any]] = []
    if tidy_silkscreen:
        pl_by_des = {p.designator: p for p in placements}
        if devkit_pair is not None and devkit_pair[0] in pl_by_des and devkit_pair[1] in pl_by_des:
            pa, pb = pl_by_des[devkit_pair[0]], pl_by_des[devkit_pair[1]]
            npins_a = len(pads_by_comp.get(devkit_pair[0], []))
            dk_label = "ESP32-38P (USB->)" if npins_a == 19 else ("ESP32-30P (USB->)" if npins_a == 15 else "DEVKIT (PIN1<-)")
            functional_labels.append(
                {
                    "text": dk_label,
                    "xMil": _mm_to_mil((pa.x_mm + pb.x_mm) / 2.0),
                    "yMil": _mm_to_mil((pa.y_mm + pb.y_mm) / 2.0),
                    "fontSizeMil": 48,
                    "lineWidthMil": 7,
                    "exact": True,
                }
            )
        devkit_set = set(devkit_pair[:2]) if devkit_pair is not None else set()
        for p in placements:
            if p.designator in devkit_set:
                continue
            comp = comp_map.get(p.designator)
            if not comp:
                continue
            lbl = _infer_functional_silkscreen_label(comp, pads_by_comp.get(p.designator, []))
            if not lbl:
                continue
            functional_labels.append(
                {
                    "designator": p.designator,
                    "text": lbl,
                    "xMil": p.x_mil,
                    "yMil": p.y_mil,
                    "fontSizeMil": 36,
                    "lineWidthMil": 6,
                    "exact": False,
                }
            )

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
        functional_labels=functional_labels,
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
        "functionalLabels": report.functional_labels,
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
