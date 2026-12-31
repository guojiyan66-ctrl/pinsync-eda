"""General-purpose JLCEDA Pro schematic drafting auditor & anti-overlap optimizer (`pinsync tidy`).

Operates on ANY existing schematic open in JLCEDA Pro v4.1.118+:
1. Audits and removes redundant wire-level `net` text on wires already named by
   Power/Ground flags, explicit NetLabels, or direct pin-to-pin connections
   (Single-Source Naming from `rules/drafting_standards.yaml`).
2. Snaps off-grid wire endpoints and NetLabels to the 5-grid (eliminates
   `NETOBJECTONGRID` DRC warnings).
3. Dynamically extends left-side pin stubs to `estimateLabelWidth(net)` so
   rightward-growing NetLabels NEVER touch pin numbers or component bodies.
4. Converts top/bottom pin NetLabel stubs to clean L-bend horizontal stubs, and
   auto-escapes colliding labels (e.g., two nearby components sharing a narrow
   corridor) via clear L-bend routing based on occupied bounding boxes.
5. Verifies electrical equivalence by comparing before vs. after netlists
   (0 broken pin-to-net connections) plus `sch_Drc.check(true, false, true)`.
"""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
import json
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
from pinsync_eda.js_loader import load_js_template, render_js_template
from pinsync_eda.layout_audit import (
    audit_live_schematic,
    audit_schematic_geometry,
    plan_geometry_refinement,
)
from pinsync_eda.rules_loader import get_drafting_params


@dataclass
class TidyReport:
    project_name: str
    before_drc_count: int = 0
    after_drc_count: int = 0
    wires_cleaned: int = 0
    stubs_resized: int = 0
    labels_escaped: int = 0
    labels_desired: int = 0
    labels_aligned: int = 0
    attrs_repositioned: int = 0
    repositioned_attrs: list[dict[str, Any]] = field(default_factory=list)
    frames_drawn: int = 0
    module_groups: list[dict[str, Any]] = field(default_factory=list)
    relayout_applied: bool = False
    page_name: str = ""
    electrical_equivalence_verified: bool = False
    netlist_diffs: list[str] = field(default_factory=list)
    before_screenshot_path: str = ""
    after_screenshot_path: str = ""
    script_path: str = ""
    layout_audit_passed: bool = True
    layout_audit: dict[str, Any] = field(default_factory=dict)
    refine_passes: int = 0
    refine_history: list[dict[str, Any]] = field(default_factory=list)
    converged: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_attribute_clearance_js_snippet() -> str:
    """Reusable JLCEDA Source API JS pass that relocates component Designator/Name/Value
    attributes whenever they collide with wires, pins, component bodies, flags, or labels.
    Expects `identity`, `DRAFTING`, and `snap5`/`snap10` to exist in scope.
    """
    return load_js_template("snippets/attribute_clearance.js")


def build_module_framing_js_snippet() -> str:
    """Reusable JLCEDA Source API JS pass that groups circuit components into functional
    modules, draws dashed framing rectangles with equalized row gutters, and renders bold
    module section headings above each frame (100% idempotent, 0 electrical impact).
    """
    return load_js_template("snippets/module_framing.js")


def generate_tidy_lceda_script(
    *,
    drafting_params: dict[str, Any] | None = None,
    page_name: str | None = None,
) -> str:
    """Return a runnable JLCEDA Pro v4.1.148 Source API script enforcing drafting_standards.yaml."""
    drafting = get_drafting_params(overrides=drafting_params)
    return render_js_template(
        "tidy_schematic.js",
        json_vars={
            "DRAFTING_JSON": drafting,
            "TARGET_PAGE_JSON": page_name or "",
        },
    )


def _pin_connectivity_signature(ir: HardwareIR) -> dict[str, set[tuple[str, str]]]:
    """Build normalized connectivity sets (ignoring auto-generated $1N* net names)."""
    # Map each component pin -> set of peer pins connected to it
    pin_peers: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for net in ir.nets:
        eps = {(e.designator, e.pin_number) for e in net.endpoints}
        for ep in eps:
            pin_peers.setdefault(ep, set()).update(eps)
    return {f"{d}.{p}": peers for (d, p), peers in sorted(pin_peers.items())}


def _compare_electrical_connectivity(before_ir: HardwareIR, after_ir: HardwareIR) -> list[str]:
    """Verify every component pin remains connected to the exact same set of peer pins."""
    sig_b = _pin_connectivity_signature(before_ir)
    sig_a = _pin_connectivity_signature(after_ir)
    diffs: list[str] = []
    all_keys = sorted(set(sig_b) | set(sig_a))
    for k in all_keys:
        if sig_b.get(k) != sig_a.get(k):
            diffs.append(f"Pin {k} connectivity changed: before={sorted(sig_b.get(k, set()))} vs after={sorted(sig_a.get(k, set()))}")
    return diffs


def _is_power_or_gnd_net(name: str) -> bool:
    up = name.strip().upper()
    if up in ("GND", "AGND", "DGND", "PGND", "VSS", "0"):
        return True
    return any(up.startswith(p) for p in ("VCC", "VDD", "VBUS", "VBAT", "VIN", "VOUT", "VSYS", "3V3", "5V", "12V", "1V8"))


def _infer_cluster_title_py(designators: list[str], ir: HardwareIR) -> str:
    comp_map = {c.designator: c for c in ir.components}
    blob_parts: list[str] = []
    net_parts: list[str] = []
    for d in designators:
        c = comp_map.get(d)
        if not c:
            continue
        blob_parts.append(f"{c.designator} {c.name} {c.device} {c.value}")
    for n in ir.nets:
        if any(e.designator in designators for e in n.endpoints):
            net_parts.append(n.name)
    combined = (" ".join(blob_parts) + " " + " ".join(net_parts)).upper()
    if any(k in combined for k in ("TYPE-C", "USB-C", "CC1", "USB")):
        return "USB-C 电源输入"
    if any(k in combined for k in ("TP4056", "BQ24", "IP5306", "CHRG")):
        return "锂电池充电电路"
    if any(k in combined for k in ("TLC555", "NE555", "LM555", "N555_")):
        return "555 振荡与驱动电路"
    if "ESP32" in combined:
        return "ESP32 主控核心"
    if "STM32" in combined:
        return "STM32 主控核心"
    if "RP2040" in combined:
        return "RP2040 主控核心"
    if any(k in combined for k in ("BME280", "OLED", "SSD1306", "I2C_SDA", "SDA")):
        return "I2C 传感与显示电路"
    if any(k in combined for k in ("ENC_A", "EC11")):
        return "旋转编码器接口"
    if any(k in combined for k in ("VBAT_ADC", "ADC")):
        return "电池接口与电压采样"
    if any(k in combined for k in ("BUZZER", "RELAY", "S8050")):
        return "负载驱动电路"
    if any(d.upper().startswith("LED") for d in designators):
        return "状态指示灯电路"
    if all(d.upper().startswith(("C", "R")) for d in designators):
        return "电源去耦与复位电路"
    return "功能电路模块"


def plan_relayout_from_ir(ir: HardwareIR) -> dict[str, Any]:
    """Cluster any existing schematic's HardwareIR into balanced two-row A4 modular slots.

    Returns a deterministic layout plan (`modules` with targetBox + `pinNets` mapping every
    `designator.pin_number` to its canonical net name) so `tidy --relayout` preserves 100%
    electrical connectivity while achieving textbook two-row A4 alignment.
    """
    comp_map = {c.designator: c for c in ir.components}
    all_des = sorted(comp_map.keys())
    pin_count: dict[str, int] = {d: len(comp_map[d].pins) for d in all_des}

    # Build authoritative pin -> clean net name table (promote anonymous $1N* to stable NET_<n>)
    pin_nets: dict[str, dict[str, str]] = {d: {} for d in all_des}
    net_peers: dict[str, set[str]] = {}
    auto_idx = 1
    for net in ir.nets:
        if len(net.endpoints) < 1:
            continue
        clean_name = net.name.strip()
        if not clean_name or clean_name.startswith("$"):
            clean_name = f"N_AUTO_{auto_idx}"
            auto_idx += 1
        devs = {ep.designator for ep in net.endpoints if ep.designator in comp_map}
        for ep in net.endpoints:
            if ep.designator in pin_nets:
                pin_nets[ep.designator][ep.pin_number] = clean_name
        if not _is_power_or_gnd_net(clean_name) and len(devs) >= 2:
            net_peers[clean_name] = devs

    # Hub-MCU isolation: keep high-pin-count MCUs (>=14 pins) in their own dedicated core slot
    hub_mcus = {
        d for d in all_des
        if (comp_map[d].role == "mcu" or pin_count.get(d, 0) >= 14) and d.upper().startswith("U")
    }

    adj: dict[str, set[str]] = {d: set() for d in all_des}
    for devs in net_peers.values():
        non_hub = [d for d in devs if d not in hub_mcus]
        for a in non_hub:
            for b in non_hub:
                if a != b:
                    adj[a].add(b)

    visited: set[str] = set()
    raw_clusters: list[list[str]] = []
    for d in sorted(hub_mcus):
        visited.add(d)
        raw_clusters.append([d])
    for d in all_des:
        if d in visited:
            continue
        comp_list: list[str] = []
        queue = [d]
        visited.add(d)
        while queue:
            cur = queue.pop(0)
            comp_list.append(cur)
            for nxt in sorted(adj[cur]):
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        raw_clusters.append(sorted(comp_list))

    # Merge singleton passive caps/resistors sharing a power rail into a Power/Decoupling cluster
    passive_solos = [
        cl for cl in raw_clusters
        if len(cl) == 1 and cl[0].upper().startswith(("C", "R"))
    ]
    if len(passive_solos) >= 2:
        merged_passives = sorted(cl[0] for cl in passive_solos)
        raw_clusters = [cl for cl in raw_clusters if cl not in passive_solos]
        raw_clusters.insert(0, merged_passives)

    # Merge multiple passive-only Power/Reset clusters that map to the exact same module title
    pwr_rst_clusters = [
        cl for cl in raw_clusters
        if all(d.upper().startswith(("C", "R")) for d in cl)
        and _infer_cluster_title_py(cl, ir) == "电源去耦与复位电路"
    ]
    if len(pwr_rst_clusters) >= 2:
        merged_pr = sorted(d for cl in pwr_rst_clusters for d in cl)
        raw_clusters = [cl for cl in raw_clusters if cl not in pwr_rst_clusters]
        raw_clusters.insert(0, merged_pr)

    # Order modules: Power/Input -> Hub MCU -> I2C/Main ICs -> Peripherals
    def module_rank(des_list: list[str]) -> tuple[int, str]:
        title = _infer_cluster_title_py(des_list, ir)
        if any(k in title for k in ("USB-C", "电源去耦", "供电")):
            return (0, title)
        if "主控" in title or "充电" in title:
            return (1, title)
        if any(k in title for k in ("I2C", "555", "开关")):
            return (2, title)
        return (3, title)

    raw_clusters.sort(key=module_rank)

    # Split evenly into Row 0 (top: Y 470..790) and Row 1 (bottom: Y 205..425)
    n = len(raw_clusters)
    top_count = min(3, max(1, (n + 1) // 2)) if n >= 2 else n
    top_cls = raw_clusters[:top_count]
    bot_cls = raw_clusters[top_count:]

    def pack_horizontal(cls_list: list[list[str]], y0: int, y1: int) -> list[dict[str, Any]]:
        if not cls_list:
            return []
        x0, x1, gutter = 45, 1135, 20
        avail = (x1 - x0) - gutter * (len(cls_list) - 1)

        def is_mcu_part(d: str) -> bool:
            c = comp_map.get(d)
            return bool((c and c.role == "mcu") or pin_count.get(d, 2) >= 14)

        def cluster_min_width(cl: list[str]) -> int:
            if any(is_mcu_part(d) for d in cl):
                return 400  # High-pin-count MCU (ESP32/STM32/RP2040) needs body + left/right stubs + outward labels
            est = 60  # left/right internal label clearance
            for d in cl:
                pc = pin_count.get(d, 2)
                if pc >= 6:
                    est += 150
                elif pc >= 3:
                    est += 120
                else:
                    est += 85
            return max(180, min(est, 560))

        def cluster_weight(cl: list[str]) -> float:
            if any(is_mcu_part(d) for d in cl):
                return 4.2
            return max(1.0, sum(1.6 if pin_count.get(d, 2) >= 6 else (1.3 if pin_count.get(d, 2) >= 3 else 0.9) for d in cl))

        min_ws = [cluster_min_width(cl) for cl in cls_list]
        tot_min = sum(min_ws)
        if tot_min > avail and tot_min > 0:
            scale = avail / float(tot_min)
            min_ws = [max(130, int(round((w * scale) / 5.0) * 5)) for w in min_ws]
            tot_min = sum(min_ws)
        slack = max(0, avail - tot_min)
        weights = [cluster_weight(cl) for cl in cls_list]
        tot_w = sum(weights) or 1.0

        cur_x = x0
        out_slots: list[dict[str, Any]] = []
        for idx, (cl, mw, wt) in enumerate(zip(cls_list, min_ws, weights)):
            if idx == len(cls_list) - 1:
                end_x = x1
            else:
                raw_w = mw + slack * (wt / tot_w)
                rem_min = sum(min_ws[idx + 1 :]) + gutter * (len(cls_list) - 1 - idx)
                end_x = min(cur_x + int(round(raw_w / 5.0) * 5), x1 - rem_min)
                end_x = max(cur_x + mw, int(round(end_x / 5.0) * 5))
            out_slots.append(
                {
                    "title": _infer_cluster_title_py(cl, ir),
                    "designators": cl,
                    "targetBox": {"minX": cur_x, "minY": y0, "maxX": end_x, "maxY": y1},
                }
            )
            cur_x = end_x + gutter
        return out_slots

    top_slots = pack_horizontal(top_cls, 470, 790)
    bot_slots = pack_horizontal(bot_cls, 205, 425)
    # Cross-row column flush snap when counts match and every bottom slot stays wide enough
    if len(top_slots) == len(bot_slots) and top_slots:
        if all((ts["targetBox"]["maxX"] - ts["targetBox"]["minX"]) >= 200 for ts in top_slots):
            for ts, bs in zip(top_slots, bot_slots):
                bs["targetBox"]["minX"] = ts["targetBox"]["minX"]
                bs["targetBox"]["maxX"] = ts["targetBox"]["maxX"]

    part_lcsc: dict[str, str] = {}
    for d, comp in comp_map.items():
        sp = str(comp.properties.get("Supplier Part") or comp.properties.get("LCSC") or "").strip()
        if sp:
            part_lcsc[d] = sp

    return {
        "modules": top_slots + bot_slots,
        "pinNets": pin_nets,
        "partLcsc": part_lcsc,
    }


def generate_relayout_lceda_script(
    before_ir: HardwareIR,
    *,
    drafting_params: dict[str, Any] | None = None,
    page_name: str | None = None,
) -> str:
    """Generate a netlist-preserving modular two-row A4 auto-relayout script for any live JLCEDA schematic."""
    drafting = get_drafting_params(overrides=drafting_params)
    plan = plan_relayout_from_ir(before_ir)
    return render_js_template(
        "relayout_schematic.js",
        json_vars={
            "DRAFTING_JSON": drafting,
            "TARGET_PAGE_JSON": page_name or "",
            "RELAYOUT_PLAN_JSON": plan,
        },
    )


def tidy_live_schematic(
    *,
    out_dir: str | Path,
    session_id: str | None = None,
    project_hint: str | None = None,
    page_name: str | None = None,
    relayout: bool = False,
    max_refine_passes: int = 2,
    timeout_s: int = 180,
) -> TidyReport:
    """Audit and auto-tidy (or --relayout) a live JLCEDA Pro schematic with electrical equivalence proof & PMARS Refine loop."""
    binary = detect_eda_binary()
    if not binary:
        raise RuntimeError("lceda-pro / easyeda-pro not found on PATH.")

    target_session = resolve_live_session(
        binary,
        session_id=session_id,
        project_hint=project_hint,
        probe=True,
    )

    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    # 1. Capture BEFORE electrical netlist for strict equivalence proof
    before_ir = extract_live_session(session_id=target_session, page_name=page_name, timeout_s=timeout_s)
    before_ir.save(out_root / "before_tidy_ir.json")

    # 2. Execute Pass 1 + PMARS closed-loop Refine auto-heal if geometry gate detects fixable violations
    drafting_overrides: dict[str, Any] | None = None
    refine_passes = 0
    refine_history: list[dict[str, Any]] = []
    val: dict[str, Any] = {}
    before_png_path = ""
    after_png_path = ""
    script_path = out_root / ("relayout_schematic.js" if relayout else "tidy_schematic.js")
    audit = audit_schematic_geometry()

    for attempt in range(max(1, max_refine_passes + 1)):
        if relayout:
            script_text = generate_relayout_lceda_script(
                before_ir,
                drafting_params=drafting_overrides,
                page_name=page_name,
            )
        else:
            script_text = generate_tidy_lceda_script(
                drafting_params=drafting_overrides,
                page_name=page_name,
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
                str(timeout_s * 1000),
            ],
            timeout=timeout_s + 15,
        )
        if not invoked.get("ok"):
            raise RuntimeError(f"Live tidy invoke failed: {invoked.get('error')}")

        val = invoked.get("value") or {}
        if val.get("beforePngB64") and not before_png_path:
            p = out_root / "before_tidy.png"
            p.write_bytes(base64.b64decode(val["beforePngB64"]))
            before_png_path = str(p).replace("\\", "/")
        if val.get("afterPngB64"):
            p = out_root / "after_tidy.png"
            p.write_bytes(base64.b64decode(val["afterPngB64"]))
            after_png_path = str(p).replace("\\", "/")

        # Run full 10-rule live canvas geometry audit (merging labels_desired/labels_aligned from this pass)
        try:
            live_probe = audit_live_schematic(
                session_id=target_session,
                page_name=page_name or str(val.get("pageName", "") or "") or None,
                timeout_s=min(60, timeout_s),
            )
            audit = audit_schematic_geometry(
                frames=list(val.get("moduleGroups") or []),
                labels_desired=int(val.get("labelsDesired", 0)),
                labels_aligned=int(val.get("labelsAligned", 0)),
                drc_count=int(val.get("afterDrcCount", -1)),
                drc_warning_count=live_probe.drc_warning_count,
                drc_warnings=[v.details for v in live_probe.violations if v.code == "DRC_WARNING"],
                text_collisions=[v.details for v in live_probe.violations if v.code == "TEXT_COLLISION_DETECTED"],
                netlabel_overlaps=[v.details for v in live_probe.violations if v.code == "NETLABEL_TEXT_OVERLAP"],
                attr_collisions=[v.details for v in live_probe.violations if v.code == "COMPONENT_ATTR_COLLISION"],
                netflag_collisions=[v.details for v in live_probe.violations if v.code == "NETFLAG_BODY_COLLISION"],
                frame_escapes=[v.details for v in live_probe.violations if v.code == "COMPONENT_OUTSIDE_FRAME"],
                attr_frame_escapes=[v.details for v in live_probe.violations if v.code == "ATTR_OUTSIDE_FRAME"],
                wire_pin_overlaps=[v.details for v in live_probe.violations if v.code == "WIRE_PIN_OVERLAP"],
                project_name=str(val.get("projectName", before_ir.project_name)),
                page_name=str(val.get("pageName", before_ir.metadata.get("pageName", ""))),
                drafting_params=drafting_overrides,
            )
        except Exception:
            audit = audit_schematic_geometry(
                frames=list(val.get("moduleGroups") or []),
                labels_desired=int(val.get("labelsDesired", 0)),
                labels_aligned=int(val.get("labelsAligned", 0)),
                drc_count=int(val.get("afterDrcCount", -1)),
                project_name=str(val.get("projectName", before_ir.project_name)),
                page_name=str(val.get("pageName", before_ir.metadata.get("pageName", ""))),
                drafting_params=drafting_overrides,
            )

        if audit.passed or attempt >= max_refine_passes:
            break
        next_overrides = plan_geometry_refinement(audit, drafting_overrides)
        if not next_overrides:
            break
        refine_passes += 1
        refine_history.append(
            {
                "pass": refine_passes,
                "violations": [v.code for v in audit.violations],
                "appliedOverrides": dict(next_overrides),
            }
        )
        drafting_overrides = next_overrides

    # 3. Capture AFTER electrical netlist and verify 100% electrical equivalence
    after_ir = extract_live_session(session_id=target_session, page_name=page_name, timeout_s=timeout_s)
    after_ir.save(out_root / "after_tidy_ir.json")
    diffs = _compare_electrical_connectivity(before_ir, after_ir)

    report = TidyReport(
        project_name=str(val.get("projectName", before_ir.project_name)),
        before_drc_count=int(val.get("beforeDrcCount", -1)),
        after_drc_count=int(val.get("afterDrcCount", -1)),
        wires_cleaned=int(val.get("wiresCleaned", 0)),
        stubs_resized=int(val.get("stubsResized", 0)),
        labels_escaped=int(val.get("labelsEscaped", 0)),
        labels_desired=int(val.get("labelsDesired", 0)),
        labels_aligned=int(val.get("labelsAligned", 0)),
        attrs_repositioned=int(val.get("attrsRepositioned", 0)),
        repositioned_attrs=list(val.get("repositionedAttrs") or []),
        frames_drawn=int(val.get("framesDrawn", 0)),
        module_groups=list(val.get("moduleGroups") or []),
        relayout_applied=relayout,
        page_name=str(val.get("pageName", before_ir.metadata.get("pageName", ""))),
        electrical_equivalence_verified=(len(diffs) == 0),
        netlist_diffs=diffs,
        before_screenshot_path=before_png_path,
        after_screenshot_path=after_png_path,
        script_path=str(script_path).replace("\\", "/"),
        layout_audit_passed=audit.passed,
        layout_audit=audit.to_dict(),
        refine_passes=refine_passes,
        refine_history=refine_history,
        converged=(len(diffs) == 0 and int(val.get("afterDrcCount", -1)) == 0 and audit.passed),
    )
    (out_root / "tidy_report.json").write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report
