"""Offline extractor for JLCEDA Pro `.eprj3` folder-based projects.

Supports:
1. Reading `project.json` / manifest metadata from an `.eprj3` directory.
2. Consuming a bundled/exported Protel 2.0 `.net` file when present (highest fidelity).
3. Direct JSON-lines record stream extraction from `.esch2` schematic sheets
   (`COMPONENT`, `ATTR`, `WIRE`, `PIN`, `NET` records) when no `.net` export exists.
4. Graceful degradation with structured `DiagnosticIR` items on incomplete or
   malformed projects (never crashes).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pinsync_eda.extractors.netlist import normalize_gpio, parse_protel2_text
from pinsync_eda.ir import ComponentIR, DiagnosticIR, HardwareIR, NetIR, PinRef


def _pt_on_segment(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
    tol: float = 2.0,
) -> bool:
    """Return True if point (px, py) lies within `tol` of line segment A-B (supports T-junctions)."""
    dx, dy = bx - ax, by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-9:
        return (px - ax) ** 2 + (py - ay) ** 2 <= tol * tol
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
    cx, cy = ax + t * dx, ay + t * dy
    return (px - cx) ** 2 + (py - cy) ** 2 <= tol * tol


def _extract_wire_segments(rec: list[Any]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Extract 2D line segments from a JLCEDA `.esch2` WIRE record."""
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = []

    def add_polyline(flat_or_nested: Any) -> None:
        if not isinstance(flat_or_nested, list) or not flat_or_nested:
            return
        if isinstance(flat_or_nested[0], (list, tuple)):
            # Nested: either [[x1,y1],[x2,y2]] or [[[x1,y1,x2,y2], ...]]
            if len(flat_or_nested[0]) == 2 and all(isinstance(v, (int, float)) for v in flat_or_nested[0]):
                pts = [(float(p[0]), float(p[1])) for p in flat_or_nested if isinstance(p, (list, tuple)) and len(p) >= 2]
                for a, b in zip(pts, pts[1:]):
                    segments.append((a, b))
            else:
                for sub in flat_or_nested:
                    add_polyline(sub)
        elif all(isinstance(v, (int, float)) for v in flat_or_nested) and len(flat_or_nested) >= 4:
            pts = [(float(flat_or_nested[i]), float(flat_or_nested[i + 1])) for i in range(0, len(flat_or_nested) - 1, 2)]
            for a, b in zip(pts, pts[1:]):
                segments.append((a, b))

    for item in rec[1:]:
        if isinstance(item, list):
            add_polyline(item)
        elif isinstance(item, dict) and "line" in item:
            add_polyline(item["line"])
    return segments


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _parse_esch2_records(
    esch_files: list[Path],
    *,
    project_name: str,
    source_path: str,
    eda_version: str,
    diagnostics: list[DiagnosticIR],
) -> HardwareIR:
    """Native extractor for JLCEDA Pro `.esch2` JSON-lines record streams with 2D geometric Union-Find connectivity."""
    components: dict[str, ComponentIR] = {}
    comp_by_id: dict[str, ComponentIR] = {}
    attrs_by_parent: dict[str, dict[str, str]] = {}
    nets_map: dict[str, list[PinRef]] = {}
    wire_nets: set[str] = set()

    # Per-sheet geometric primitives for Union-Find connectivity extraction
    sheet_wires: dict[str, list[tuple[tuple[float, float], tuple[float, float], str]]] = {}
    sheet_pins: dict[str, list[tuple[str, str, str, float, float]]] = {}  # (comp_id_or_des, pin_num, pin_name, x, y)
    sheet_labels: dict[str, list[tuple[str, float, float]]] = {}  # (net_name, x, y)

    for esch in esch_files:
        sname = esch.name
        sheet_wires.setdefault(sname, [])
        sheet_pins.setdefault(sname, [])
        sheet_labels.setdefault(sname, [])
        text = esch.read_text(encoding="utf-8", errors="replace")
        for lineno, raw in enumerate(text.splitlines(), start=1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError:
                diagnostics.append(
                    DiagnosticIR(
                        code="EPRJ3_MALFORMED_RECORD",
                        severity="WARNING",
                        message=f"Skipping malformed JSON record at {esch.name}:{lineno}",
                        location=f"{esch.name}:{lineno}",
                    )
                )
                continue

            if not isinstance(rec, list) or not rec:
                continue
            rtype = str(rec[0]).upper()

            if rtype == "COMPONENT" and len(rec) >= 3:
                cid = str(rec[1])
                sym = str(rec[2]) if len(rec) > 2 else ""
                comp = ComponentIR(
                    designator=cid,
                    name=sym or cid,
                    device=sym,
                    role="unknown",
                    properties={"esch2Id": cid, "sheet": sname},
                )
                comp_by_id[cid] = comp
            elif rtype == "ATTR" and len(rec) >= 5:
                parent_id = str(rec[2])
                key = str(rec[3])
                val = str(rec[4]) if rec[4] is not None else ""
                attrs_by_parent.setdefault(parent_id, {})[key] = val
                # Standalone NetLabel ATTR: ["ATTR", id, "", "Name", net, x, y, ...]
                if (
                    not parent_id
                    and key.lower() == "name"
                    and val
                    and not val.startswith("={")
                    and len(rec) >= 7
                    and isinstance(rec[5], (int, float))
                    and isinstance(rec[6], (int, float))
                ):
                    sheet_labels[sname].append((val, float(rec[5]), float(rec[6])))
            elif rtype == "WIRE":
                explicit_net = ""
                for item in rec[1:]:
                    if isinstance(item, dict) and item.get("net"):
                        explicit_net = str(item["net"])
                        wire_nets.add(explicit_net)
                for seg_a, seg_b in _extract_wire_segments(rec):
                    sheet_wires[sname].append((seg_a, seg_b, explicit_net))
            elif rtype == "PIN" and len(rec) >= 6:
                # Supported geometric PIN record: ["PIN", comp_id_or_des, pin_num, pin_name, x, y]
                owner = str(rec[1])
                pin_num = str(rec[2])
                pin_name = str(rec[3])
                if isinstance(rec[4], (int, float)) and isinstance(rec[5], (int, float)):
                    sheet_pins[sname].append((owner, pin_num, pin_name, float(rec[4]), float(rec[5])))
            elif rtype in ("NETFLAG", "NETLABEL", "NET_LABEL", "NET_FLAG") and len(rec) >= 4:
                # Supported geometric NetFlag/NetLabel record: ["NETFLAG", net_name, x, y] or ["NETFLAG", id, net_name, x, y]
                if isinstance(rec[2], (int, float)) and isinstance(rec[3], (int, float)):
                    sheet_labels[sname].append((str(rec[1]), float(rec[2]), float(rec[3])))
                elif len(rec) >= 5 and isinstance(rec[3], (int, float)) and isinstance(rec[4], (int, float)):
                    sheet_labels[sname].append((str(rec[2]), float(rec[3]), float(rec[4])))
            elif rtype == "NET_LINK" and len(rec) >= 4:
                # Simplified record format supported in offline fixtures
                net_name = str(rec[1])
                designator = str(rec[2])
                pin_num = str(rec[3])
                pin_name = str(rec[4]) if len(rec) > 4 else ""
                nets_map.setdefault(net_name, []).append(
                    PinRef(
                        designator=designator,
                        pin_number=pin_num,
                        pin_name=pin_name,
                        gpio=normalize_gpio(pin_name),
                    )
                )

    id_to_des: dict[str, str] = {}
    for cid, comp in comp_by_id.items():
        attrs = attrs_by_parent.get(cid, {})
        des = attrs.get("Designator") or attrs.get("DESIGNATOR") or ""
        if des:
            comp.designator = des
        else:
            diagnostics.append(
                DiagnosticIR(
                    code="EPRJ3_MISSING_DESIGNATOR",
                    severity="WARNING",
                    message=f"Component record '{cid}' has no Designator attribute",
                    location=f"COMP:{cid}",
                    suggestion="Assign a unique Designator in JLCEDA Pro.",
                )
            )
        id_to_des[cid] = comp.designator
        if attrs.get("Device"):
            comp.device = attrs["Device"]
        if attrs.get("Name"):
            comp.name = attrs["Name"]
        if attrs.get("Value"):
            comp.value = attrs["Value"]
        if attrs.get("Footprint"):
            comp.footprint = attrs["Footprint"]
        comp.properties.update(attrs)
        blob = f"{comp.device} {comp.name} {comp.value}".upper()
        if any(m in blob for m in ("ESP32", "STM32", "RP2040")):
            comp.role = "mcu"
        elif comp.designator.upper().startswith(("R", "C", "L")):
            comp.role = "passive"
        elif comp.designator.upper().startswith("LED"):
            comp.role = "led"
        elif comp.designator.upper().startswith(("J", "CN", "USB", "H")):
            comp.role = "connector"
        elif comp.designator.upper().startswith("U"):
            comp.role = "ic"
        components[comp.designator] = comp

    # Run 2D Geometric Union-Find connectivity solver when geometric PIN records are present
    has_geo_pins = any(sheet_pins.values())
    if has_geo_pins:
        auto_net_seq = 1
        for sname in sorted(sheet_pins):
            wires = sheet_wires.get(sname, [])
            pins = sheet_pins.get(sname, [])
            labels = sheet_labels.get(sname, [])
            n_w = len(wires)
            n_p = len(pins)
            n_l = len(labels)
            uf = _UnionFind(n_w + n_p + n_l)

            # 1. Union touching wire segments (endpoints & mid-segment T-junctions)
            for i in range(n_w):
                a1, b1, _ = wires[i]
                for j in range(i + 1, n_w):
                    a2, b2, _ = wires[j]
                    if (
                        _pt_on_segment(a1[0], a1[1], a2[0], a2[1], b2[0], b2[1])
                        or _pt_on_segment(b1[0], b1[1], a2[0], a2[1], b2[0], b2[1])
                        or _pt_on_segment(a2[0], a2[1], a1[0], a1[1], b1[0], b1[1])
                        or _pt_on_segment(b2[0], b2[1], a1[0], a1[1], b1[0], b1[1])
                    ):
                        uf.union(i, j)

            # 2. Union pins touching wires or directly touching peer pins
            for pi, (_owner, _pn, _pname, px, py) in enumerate(pins):
                p_idx = n_w + pi
                for wi, (wa, wb, _) in enumerate(wires):
                    if _pt_on_segment(px, py, wa[0], wa[1], wb[0], wb[1]):
                        uf.union(p_idx, wi)
                for pj in range(pi + 1, n_p):
                    qx, qy = pins[pj][3], pins[pj][4]
                    if (px - qx) ** 2 + (py - qy) ** 2 <= 4.0:
                        uf.union(p_idx, n_w + pj)

            # 3. Union NetLabels / NetFlags touching wires or pins (tol=5.0 covers outward anchor gap)
            for li, (_lnet, lx, ly) in enumerate(labels):
                l_idx = n_w + n_p + li
                for wi, (wa, wb, _) in enumerate(wires):
                    if _pt_on_segment(lx, ly, wa[0], wa[1], wb[0], wb[1], tol=5.0):
                        uf.union(l_idx, wi)
                for pi, (_owner, _pn, _pname, px, py) in enumerate(pins):
                    if (lx - px) ** 2 + (ly - py) ** 2 <= 25.0:
                        uf.union(l_idx, n_w + pi)

            # 4. Group pins & names by Union-Find root
            root_names: dict[int, list[str]] = {}
            root_pins: dict[int, list[PinRef]] = {}
            for wi, (_wa, _wb, wnet) in enumerate(wires):
                if wnet:
                    root_names.setdefault(uf.find(wi), []).append(wnet)
            for li, (lnet, _lx, _ly) in enumerate(labels):
                if lnet:
                    root_names.setdefault(uf.find(n_w + n_p + li), []).append(lnet)
            for pi, (owner, pnum, pname, _px, _py) in enumerate(pins):
                des = id_to_des.get(owner, owner)
                root_pins.setdefault(uf.find(n_w + pi), []).append(
                    PinRef(
                        designator=des,
                        pin_number=pnum,
                        pin_name=pname,
                        gpio=normalize_gpio(pname),
                    )
                )

            for root, pref_list in root_pins.items():
                names = root_names.get(root, [])
                if names:
                    chosen_net = names[0]
                else:
                    chosen_net = f"$1N{auto_net_seq}"
                    auto_net_seq += 1
                existing = nets_map.setdefault(chosen_net, [])
                seen_ep = {(e.designator, e.pin_number) for e in existing}
                for pref in pref_list:
                    if (pref.designator, pref.pin_number) not in seen_ep:
                        existing.append(pref)
                        seen_ep.add((pref.designator, pref.pin_number))

    nets: list[NetIR] = []
    for net_name, pins in nets_map.items():
        upper = net_name.upper()
        nets.append(
            NetIR(
                name=net_name,
                is_ground=upper in ("GND", "AGND", "DGND", "PGND", "VSS"),
                is_power=any(upper.startswith(p) for p in ("VCC", "VDD", "VBUS", "VBAT", "3V3", "5V")),
                endpoints=pins,
            )
        )
        for pin in pins:
            if pin.designator in components:
                components[pin.designator].pins.append(pin)

    for wnet in sorted(wire_nets - set(nets_map)):
        nets.append(NetIR(name=wnet, endpoints=[]))

    if not components and not nets:
        diagnostics.append(
            DiagnosticIR(
                code="EPRJ3_EMPTY_SCHEMATIC",
                severity="ERROR",
                message="No components or nets were found in the .eprj3 schematic sheets",
                location=source_path,
                suggestion="Save the project in JLCEDA Pro or export a Protel2 netlist for verification.",
            )
        )

    return HardwareIR(
        project_name=project_name,
        source_kind="eprj3",
        source_path=source_path,
        eda_version=eda_version,
        components=list(components.values()),
        nets=nets,
        diagnostics=diagnostics,
        metadata={
            "componentCount": len(components),
            "netCount": len(nets),
            "eschFiles": [f.name for f in esch_files],
            "geometryConnectivitySolved": has_geo_pins,
        },
    )


def extract_eprj3(project_dir: str | Path) -> HardwareIR:
    """Extract canonical HardwareIR from an offline `.eprj3` project directory."""
    root = Path(project_dir)
    diagnostics: list[DiagnosticIR] = []
    norm_path = str(root).replace("\\", "/")

    if not root.exists():
        return HardwareIR(
            project_name=root.stem,
            source_kind="eprj3",
            source_path=norm_path,
            diagnostics=[
                DiagnosticIR(
                    code="EPRJ3_PATH_NOT_FOUND",
                    severity="ERROR",
                    message=f"Project path does not exist: {norm_path}",
                    location=norm_path,
                    suggestion="Provide a valid .eprj3 folder or Protel2 .net file path.",
                )
            ],
        )

    if root.is_file() and root.suffix.lower() == ".net":
        return parse_protel2_text(
            root.read_text(encoding="utf-8", errors="replace"),
            project_name=root.stem,
            source_path=norm_path,
            source_kind="netlist",
        )

    project_name = root.stem
    eda_version = ""

    manifest = root / "project.json"
    if manifest.is_file():
        try:
            meta: dict[str, Any] = json.loads(manifest.read_text(encoding="utf-8"))
            project_name = str(meta.get("friendlyName") or meta.get("name") or project_name)
            eda_version = str(meta.get("editorVersion") or meta.get("version") or "")
        except (OSError, json.JSONDecodeError) as exc:
            diagnostics.append(
                DiagnosticIR(
                    code="EPRJ3_INVALID_MANIFEST",
                    severity="WARNING",
                    message=f"Failed to parse project.json: {exc}",
                    location=str(manifest).replace("\\", "/"),
                )
            )
    else:
        diagnostics.append(
            DiagnosticIR(
                code="EPRJ3_MISSING_MANIFEST",
                severity="WARNING",
                message="project.json manifest not found in .eprj3 directory; falling back to directory scan",
                location=norm_path,
            )
        )

    # Prefer exported Protel2 netlist inside the project folder if available
    net_files = sorted(root.rglob("*.net"))
    if net_files:
        primary_net = net_files[0]
        ir = parse_protel2_text(
            primary_net.read_text(encoding="utf-8", errors="replace"),
            project_name=project_name,
            source_path=norm_path,
            source_kind="eprj3",
            eda_version=eda_version,
        )
        ir.diagnostics = diagnostics + ir.diagnostics
        ir.metadata["netlistFile"] = primary_net.name
        return ir

    esch_files = sorted(root.rglob("*.esch2"))
    if esch_files:
        return _parse_esch2_records(
            esch_files,
            project_name=project_name,
            source_path=norm_path,
            eda_version=eda_version,
            diagnostics=diagnostics,
        )

    diagnostics.append(
        DiagnosticIR(
            code="EPRJ3_NO_SCHEMATIC_DATA",
            severity="ERROR",
            message="No .net or .esch2 schematic files found in project directory",
            location=norm_path,
            suggestion="Ensure the directory is a valid JLCEDA Pro .eprj3 folder or export its Protel2 netlist.",
        )
    )
    return HardwareIR(
        project_name=project_name,
        source_kind="eprj3",
        source_path=norm_path,
        eda_version=eda_version,
        diagnostics=diagnostics,
    )
