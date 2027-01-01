"""PCB Finishing Pipeline (`pinsync pcb-finish`): Dual-Layer GND Copper Pour,
Non-Blocking Autorouting Orchestration, Silkscreen De-Overlap, and JLCPCB
Manufacturing Pack Export (Gerber.zip + PickAndPlace.csv + BOM.csv).

Inspired by open-source EDA tooling (`easyeda/eext-auto-copper-shape`,
`kicad-auto-silkscreen`, `XiangyuYue/boardwise`) and calibrated to JLCEDA Pro
v4.1.79+ official async job & manufacture APIs.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import tempfile
import time
from typing import Any
import zipfile

from pinsync_eda.extractors.lceda_cli import (
    _run_cli,
    detect_eda_binary,
    extract_live_session,
    resolve_live_session,
)
from pinsync_eda.ir import HardwareIR
from pinsync_eda.js_loader import render_js_template
from pinsync_eda.pcb_audit import PcbSnapshot, audit_live_pcb, audit_pcb_snapshot
from pinsync_eda.pcb_place import MM_PER_MIL, _extract_live_pcb_snapshot, _mm_to_mil


def build_gnd_pour_rect_mil(
    *,
    origin_mm: tuple[float, float],
    size_mm: tuple[float, float],
    edge_inset_mm: float = 0.4,
) -> dict[str, float]:
    """Compute JLCPCB-safe copper pour rectangle (in mil) inset >= 0.30 mm from board outline."""
    safe_inset = max(0.35, edge_inset_mm)
    ox, oy = origin_mm
    bw, bh = size_mm
    w_mm = max(1.0, bw - safe_inset * 2.0)
    h_mm = max(1.0, bh - safe_inset * 2.0)
    return {
        "minXMil": _mm_to_mil(ox + safe_inset),
        "minYMil": _mm_to_mil(oy + safe_inset),
        "maxYMil": _mm_to_mil(oy + bh - safe_inset),
        "widthMil": _mm_to_mil(w_mm),
        "heightMil": _mm_to_mil(h_mm),
        "edgeInsetMil": _mm_to_mil(safe_inset),
    }


def generate_pcb_finish_script(opts: dict[str, Any]) -> str:
    """Render standalone JLCEDA Pro JS script (`pcb_finish.js`) for a finishing action."""
    return render_js_template("pcb_finish.js", json_vars={"OPTS_JSON": opts})


def _invoke_pcb_js(
    binary: str,
    session_id: str,
    js_code: str,
    *,
    timeout_s: int = 60,
) -> dict[str, Any]:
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
        raise RuntimeError(f"Live PCB finishing invoke failed: {invoked.get('error')}")
    return invoked.get("value") or {}


@dataclass
class PcbFinishReport:
    project_name: str
    pcb_name: str
    autoroute_requested: bool = False
    autoroute_status: str = "skipped"
    autoroute_job_id: str = ""
    autoroute_progress: int = 0
    autoroute_error: str = ""
    autoroute_duration_s: float = 0.0
    bends_healed_acute: int = 0
    bends_healed_right: int = 0
    pour_gnd_requested: bool = False
    pours_created: list[dict[str, Any]] = field(default_factory=list)
    copper_rebuilt: bool = False
    tidy_silkscreen_requested: bool = False
    silkscreen_moved_count: int = 0
    export_preview_requested: bool = False
    preview_pdf_path: str = ""
    export_fab_requested: bool = False
    fab_blocked_reason: str = ""
    fab_files: dict[str, str] = field(default_factory=dict)
    fab_errors: list[str] = field(default_factory=list)
    gerber_release_audit: dict[str, Any] | None = None
    power_thermal_budget: dict[str, Any] | None = None
    after_audit: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "pcb_name": self.pcb_name,
            "autoroute_requested": self.autoroute_requested,
            "autoroute_status": self.autoroute_status,
            "autoroute_job_id": self.autoroute_job_id,
            "autoroute_progress": self.autoroute_progress,
            "autoroute_error": self.autoroute_error,
            "autoroute_duration_s": round(self.autoroute_duration_s, 1),
            "bends_healed_acute": self.bends_healed_acute,
            "bends_healed_right": self.bends_healed_right,
            "pour_gnd_requested": self.pour_gnd_requested,
            "pours_created": self.pours_created,
            "copper_rebuilt": self.copper_rebuilt,
            "tidy_silkscreen_requested": self.tidy_silkscreen_requested,
            "silkscreen_moved_count": self.silkscreen_moved_count,
            "export_preview_requested": self.export_preview_requested,
            "preview_pdf_path": self.preview_pdf_path,
            "export_fab_requested": self.export_fab_requested,
            "fab_blocked_reason": self.fab_blocked_reason,
            "fab_files": self.fab_files,
            "fab_errors": self.fab_errors,
            "gerber_release_audit": self.gerber_release_audit,
            "power_thermal_budget": self.power_thermal_budget,
            "after_audit": self.after_audit,
        }

    def to_markdown(self) -> str:
        lines = [
            f"## PinSync-EDA PCB Finishing Report — `{self.project_name}` ({self.pcb_name})",
        ]
        if self.autoroute_requested:
            err_note = f", err=`{self.autoroute_error}`" if self.autoroute_error else ""
            lines.append(
                f"- **Autorouting**: `{self.autoroute_status}` "
                f"(job=`{self.autoroute_job_id or 'N/A'}`, progress=`{self.autoroute_progress}%`, {self.autoroute_duration_s:.1f}s{err_note})"
            )
        if self.bends_healed_acute or self.bends_healed_right:
            lines.append(
                f"- **Rule 15 Trace Bend Auto-Heal**: `{self.bends_healed_acute}` acute (<85°) + `{self.bends_healed_right}` right-angle (90°) corner(s) converted to 135°/orthogonal"
            )
        if self.pour_gnd_requested:
            layers = ", ".join(f"L{p.get('layer')}({p.get('net')})" for p in self.pours_created) or "none"
            lines.append(f"- **GND Copper Pour**: `{len(self.pours_created)}` plane(s) [{layers}] | Rebuilt: `{self.copper_rebuilt}`")
        if self.tidy_silkscreen_requested:
            lines.append(f"- **Silkscreen Auto-Deoverlap**: `{self.silkscreen_moved_count}` text(s) moved/resized")
        if self.preview_pdf_path:
            lines.append(f"- **Visual Preview**: `{self.preview_pdf_path}`")
        if self.export_fab_requested:
            if self.fab_blocked_reason:
                lines.append(f"- **JLCPCB Fab Export BLOCKED (Safety Gate)**: {self.fab_blocked_reason}")
            elif self.fab_files:
                lines.append("- **JLCPCB Fab Pack Exported**:")
                for kind, path in self.fab_files.items():
                    lines.append(f"  - `{kind}`: `{path}`")
            if self.fab_errors:
                lines.append(f"- **Fab Export Warnings**: `{'; '.join(self.fab_errors)}`")
        if self.gerber_release_audit:
            ga = self.gerber_release_audit
            lines.append(
                f"- **Gerber Release Pack Audit**: Passed=`{ga.get('passed')}` | "
                f"Files=`{ga.get('file_count')}` | Missing Layers=`{ga.get('missing_layers') or 'none'}`"
            )
        if self.power_thermal_budget:
            pb = self.power_thermal_budget
            lines.append(
                f"- **IPC-2221 Power & Thermal Check**: "
                f"500mA Trace Min=`{pb['trace_500ma_min_mm']}mm` | "
                f"0.3mm Via Rating=`{pb['via_03mm_rating_a']}A` | "
                f"LDO Tj=`{pb['ldo_tj_c']}°C` (margin `{pb['ldo_margin_c']}°C`)"
            )
        if self.after_audit:
            stats = self.after_audit.get("stats") or {}
            lines.append(
                f"- **Post-Finish 15-Rule PCB Audit**: "
                f"Passed=`{self.after_audit.get('passed')}` | "
                f"Errors=`{self.after_audit.get('error_count')}` | "
                f"Warnings=`{self.after_audit.get('warning_count')}` | "
                f"Unrouted Ratlines=`{stats.get('ratlines', 'N/A')}`"
            )
        return "\n".join(lines) + "\n"


def compute_pcb_power_budget(
    *,
    rail_current_a: float = 0.5,
    copper_oz: float = 1.0,
    temp_rise_c: float = 10.0,
    via_drill_mm: float = 0.30,
    ldo_vin_v: float = 5.0,
    ldo_vout_v: float = 3.3,
    ldo_current_a: float = 0.20,
    ldo_theta_ja_c_per_w: float = 65.0,
    ambient_c: float = 25.0,
) -> dict[str, Any]:
    """Deterministic zero-dep IPC-2221 trace-width, via-current, and LDO thermal budget (inspired by `pcbcalc.py`)."""
    # IPC-2221 external layer: I = 0.048 * dT^0.44 * A_mil2^0.725
    area_mil2 = (max(0.05, rail_current_a) / (0.048 * (max(1.0, temp_rise_c) ** 0.44))) ** (1.0 / 0.725)
    thickness_mil = copper_oz * 1.378
    width_mil = area_mil2 / thickness_mil
    width_mm = width_mil * MM_PER_MIL
    rec_width_mm = width_mm * 1.25  # +25% engineering margin

    # Standard 0.30 mm plated barrel (25 um Cu plating, IPC-2221 internal constant 0.024, 0.7x derating)
    plating_mm = 0.025
    barrel_area_mm2 = math.pi * (via_drill_mm + plating_mm) * plating_mm
    barrel_area_mil2 = barrel_area_mm2 / (MM_PER_MIL ** 2)
    via_rating_a = 0.024 * (max(1.0, temp_rise_c) ** 0.44) * (barrel_area_mil2 ** 0.725) * 0.7

    # LDO thermal budget
    p_diss_w = max(0.0, (ldo_vin_v - ldo_vout_v) * ldo_current_a)
    tj_c = ambient_c + p_diss_w * ldo_theta_ja_c_per_w
    margin_c = 125.0 - tj_c

    return {
        "trace_500ma_min_mm": round(width_mm, 3),
        "trace_500ma_rec_mm": round(rec_width_mm, 3),
        "via_03mm_rating_a": round(via_rating_a, 3),
        "ldo_power_w": round(p_diss_w, 3),
        "ldo_tj_c": round(tj_c, 1),
        "ldo_margin_c": round(margin_c, 1),
        "thermal_pass": tj_c < 105.0,
    }


def audit_gerber_release_zip(zip_path: str | Path, *, expected_layers: int = 2) -> dict[str, Any]:
    """Verify exported JLCPCB Gerber.zip contains all required non-empty manufacturing layers (inspired by `audit_release.py`)."""
    p = Path(zip_path)
    if not p.exists():
        return {"passed": False, "file_count": 0, "missing_layers": ["gerber_zip_missing"], "errors": [f"Not found: {p}"]}

    found_kinds: dict[str, list[str]] = {
        "top_copper": [],
        "bottom_copper": [],
        "top_mask": [],
        "bottom_mask": [],
        "top_silk": [],
        "bottom_silk": [],
        "outline": [],
        "drill": [],
    }
    errors: list[str] = []
    file_count = 0

    try:
        with zipfile.ZipFile(p, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                file_count += 1
                name_u = Path(info.filename).name.upper()
                if info.file_size == 0:
                    errors.append(f"Empty Gerber file: {info.filename}")
                if name_u.endswith((".GTL", "_TOPLAYER.GER", "F_CU.GBR")) or "TOPLAYER" in name_u:
                    found_kinds["top_copper"].append(info.filename)
                elif name_u.endswith((".GBL", "_BOTTOMLAYER.GER", "B_CU.GBR")) or "BOTTOMLAYER" in name_u:
                    found_kinds["bottom_copper"].append(info.filename)
                elif name_u.endswith((".GTS", "_TOPSOLDERMASK.GER")) or "TOPSOLDERMASK" in name_u:
                    found_kinds["top_mask"].append(info.filename)
                elif name_u.endswith((".GBS", "_BOTTOMSOLDERMASK.GER")) or "BOTTOMSOLDERMASK" in name_u:
                    found_kinds["bottom_mask"].append(info.filename)
                elif name_u.endswith((".GTO", "_TOPSILKSCREEN.GER")) or "TOPSILKSCREEN" in name_u:
                    found_kinds["top_silk"].append(info.filename)
                elif name_u.endswith((".GBO", "_BOTTOMSILKSCREEN.GER")) or "BOTTOMSILKSCREEN" in name_u:
                    found_kinds["bottom_silk"].append(info.filename)
                elif name_u.endswith((".GKO", ".GM1", "_BOARDOUTLINE.GER")) or "OUTLINE" in name_u or "EDGE_CUTS" in name_u:
                    found_kinds["outline"].append(info.filename)
                elif name_u.endswith((".DRL", ".XLN", ".TXT")) and ("DRILL" in name_u or name_u.endswith((".DRL", ".XLN"))):
                    found_kinds["drill"].append(info.filename)
    except zipfile.BadZipFile as exc:
        return {"passed": False, "file_count": 0, "missing_layers": ["corrupt_zip"], "errors": [str(exc)]}

    required = ["top_copper", "top_mask", "outline", "drill"]
    if expected_layers >= 2:
        required.extend(["bottom_copper", "bottom_mask"])
    missing = [k for k in required if not found_kinds[k]]
    if missing:
        errors.append(f"Missing required manufacturing layer(s): {', '.join(missing)}")

    return {
        "passed": (len(errors) == 0),
        "file_count": file_count,
        "layer_counts": {k: len(v) for k, v in found_kinds.items()},
        "missing_layers": missing,
        "errors": errors,
    }


def evaluate_fab_export_gate(audit_dict: dict[str, Any] | None) -> str:
    """Return a non-empty blocking reason if critical PCB DFM/connectivity gates fail before Gerber export."""
    if not audit_dict:
        return ""
    reasons: list[str] = []
    stats = audit_dict.get("stats") or {}
    ratlines = int(stats.get("ratlines") or 0)
    if ratlines > 0:
        reasons.append(f"{ratlines} unrouted ratline(s) remain")
    blocking_codes = {
        "PCB_MOUNTING_HOLE_COLLISION": "mounting hole collision",
        "PCB_COMPONENT_COURTYARD_OVERLAP": "component courtyard overlap",
        "PCB_EDGE_CONNECTOR_NOT_AT_EDGE": "edge connector buried inside board",
        "PCB_CRYSTAL_LOAD_CAP_TOO_FAR": "crystal load capacitor too far",
    }
    findings = audit_dict.get("findings") or []
    for code, label in blocking_codes.items():
        cnt = sum(1 for f in findings if f.get("code") == code and f.get("severity") == "ERROR")
        if cnt > 0:
            reasons.append(f"{cnt} {label} error(s) ({code})")
    if not reasons:
        return ""
    return "; ".join(reasons) + " (fix issues first or pass --force-export-fab to override)"


def render_pcb_preview_svg(snapshot: PcbSnapshot) -> str:
    """Render a zero-dependency, true-scale vector SVG preview of the PCB (outline, holes, tracks, vias, pads, silkscreen)."""
    bo = snapshot.board_outline
    if bo is not None:
        min_x, min_y, max_x, max_y = bo.min_x_mm, bo.min_y_mm, bo.max_x_mm, bo.max_y_mm
    else:
        xs = [p.x_mm for p in snapshot.pads] or [0.0, 60.0]
        ys = [p.y_mm for p in snapshot.pads] or [0.0, 50.0]
        min_x, max_x = min(xs) - 5.0, max(xs) + 5.0
        min_y, max_y = min(ys) - 5.0, max(ys) + 5.0
    pad_m = 4.0
    w = max(10.0, (max_x - min_x) + pad_m * 2)
    h = max(10.0, (max_y - min_y) + pad_m * 2)
    scale = 12.0  # 12 px per mm

    def sx(x: float) -> float:
        return (x - min_x + pad_m) * scale

    def sy(y: float) -> float:
        return (max_y - y + pad_m) * scale  # Flip PCB +Y upward to SVG +Y downward

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w * scale:.0f}" height="{h * scale:.0f}" viewBox="0 0 {w * scale:.1f} {h * scale:.1f}">',
        f'<rect width="100%" height="100%" fill="#0f1117"/>',
    ]
    if bo is not None:
        parts.append(
            f'<rect x="{sx(bo.min_x_mm):.1f}" y="{sy(bo.max_y_mm):.1f}" '
            f'width="{bo.width_mm * scale:.1f}" height="{bo.height_mm * scale:.1f}" '
            f'rx="{2.0 * scale:.1f}" fill="#1a241f" stroke="#d946ef" stroke-width="2.5"/>'
        )
    # Bottom layer tracks (blue)
    for t in snapshot.tracks:
        if t.layer == 2:
            parts.append(
                f'<line x1="{sx(t.start_x_mm):.1f}" y1="{sy(t.start_y_mm):.1f}" '
                f'x2="{sx(t.end_x_mm):.1f}" y2="{sy(t.end_y_mm):.1f}" '
                f'stroke="#3b82f6" stroke-width="{max(1.8, t.width_mm * scale):.1f}" stroke-linecap="round" opacity="0.85"/>'
            )
    # Top layer tracks (red)
    for t in snapshot.tracks:
        if t.layer == 1:
            parts.append(
                f'<line x1="{sx(t.start_x_mm):.1f}" y1="{sy(t.start_y_mm):.1f}" '
                f'x2="{sx(t.end_x_mm):.1f}" y2="{sy(t.end_y_mm):.1f}" '
                f'stroke="#ef4444" stroke-width="{max(1.8, t.width_mm * scale):.1f}" stroke-linecap="round" opacity="0.9"/>'
            )
    # Vias
    for v in snapshot.vias:
        parts.append(
            f'<circle cx="{sx(v.x_mm):.1f}" cy="{sy(v.y_mm):.1f}" r="{max(2.0, v.diameter_mm * scale / 2):.1f}" fill="#cbd5e1"/>'
            f'<circle cx="{sx(v.x_mm):.1f}" cy="{sy(v.y_mm):.1f}" r="{max(1.0, v.hole_mm * scale / 2):.1f}" fill="#0f1117"/>'
        )
    # Pads & Mounting Holes
    for p in snapshot.pads:
        if not p.component and (p.layer == 12 or p.number.upper().startswith("MH")):
            r_out = max(p.width_mm, p.height_mm) * scale / 2.0
            r_in = r_out * 0.55
            parts.append(
                f'<circle cx="{sx(p.x_mm):.1f}" cy="{sy(p.y_mm):.1f}" r="{r_out:.1f}" fill="#64748b" stroke="#94a3b8" stroke-width="1.5"/>'
                f'<circle cx="{sx(p.x_mm):.1f}" cy="{sy(p.y_mm):.1f}" r="{r_in:.1f}" fill="#0f1117"/>'
                f'<text x="{sx(p.x_mm):.1f}" y="{sy(p.y_mm) + 4:.1f}" fill="#f8fafc" font-size="11" font-family="monospace" text-anchor="middle">{p.number}</text>'
            )
        else:
            pw = max(2.5, p.width_mm * scale)
            ph = max(2.5, p.height_mm * scale)
            color = "#eab308" if p.layer == 12 else ("#f87171" if p.layer == 1 else "#60a5fa")
            parts.append(
                f'<rect x="{sx(p.x_mm) - pw / 2:.1f}" y="{sy(p.y_mm) - ph / 2:.1f}" '
                f'width="{pw:.1f}" height="{ph:.1f}" rx="1.5" fill="{color}" stroke="#1e293b" stroke-width="0.6"/>'
            )
    # Silkscreen designators
    for st in snapshot.silk_texts:
        txt = st.text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        fsize = max(10.0, st.height_mm * scale * 0.95)
        parts.append(
            f'<text x="{sx(st.x_mm):.1f}" y="{sy(st.y_mm) + fsize * 0.35:.1f}" '
            f'fill="#fde047" font-size="{fsize:.1f}" font-family="monospace" font-weight="bold" text-anchor="middle">{txt}</text>'
        )
    parts.append("</svg>\n")
    return "\n".join(parts)


def finish_live_pcb(
    *,
    session_id: str | None = None,
    project_hint: str | None = None,
    pcb_name: str | None = None,
    schematic_ir: HardwareIR | None = None,
    autoroute: bool = False,
    autoroute_mode: str = "ultra_fast",
    clear_routing: bool = False,
    autoroute_timeout_s: int = 120,
    pour_gnd: bool = False,
    pour_net: str = "GND",
    pour_layers: list[int] | None = None,
    edge_inset_mm: float = 0.4,
    tidy_silkscreen: bool = False,
    export_preview: bool = False,
    export_fab: bool = False,
    force_export_fab: bool = False,
    out_dir: str | Path | None = None,
    timeout_s: int = 60,
) -> PcbFinishReport:
    """Execute live JLCEDA Pro PCB finishing pipeline (clear pours -> autoroute -> GND pour -> silkscreen -> 14-rule audit -> preview/fab)."""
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

    report = PcbFinishReport(
        project_name="",
        pcb_name=pcb_name or "",
        autoroute_requested=autoroute,
        pour_gnd_requested=pour_gnd,
        tidy_silkscreen_requested=tidy_silkscreen,
        export_preview_requested=export_preview,
        export_fab_requested=export_fab,
    )

    # 1. Optional Non-Blocking Autorouting (clear stale PinSync pours first; ignore GND when pour_gnd=True!)
    if autoroute:
        if pour_gnd:
            try:
                clear_p_js = generate_pcb_finish_script({"action": "clear_pours", "pcbName": pcb_name or ""})
                _invoke_pcb_js(binary, target_session, clear_p_js, timeout_s=30)
            except Exception:
                pass
        t0 = time.monotonic()
        start_opts: dict[str, Any] = {
            "action": "autoroute_start",
            "pcbName": pcb_name or "",
            "mode": autoroute_mode,
            "clearExisting": clear_routing,
        }
        if pour_gnd and pour_net:
            start_opts["ignoreNets"] = [pour_net]
        start_js = generate_pcb_finish_script(start_opts)
        start_res = _invoke_pcb_js(binary, target_session, start_js, timeout_s=timeout_s)
        report.project_name = str(start_res.get("projectName", report.project_name))
        report.pcb_name = str(start_res.get("pcbName", report.pcb_name))
        job_id = str(start_res.get("jobId", ""))
        report.autoroute_job_id = job_id
        if not job_id:
            report.autoroute_status = "failed_to_start"
        else:
            final_state = "running"
            deadline = time.monotonic() + max(15, autoroute_timeout_s)
            while time.monotonic() < deadline:
                time.sleep(2.5)
                st_js = generate_pcb_finish_script(
                    {"action": "autoroute_status", "pcbName": report.pcb_name, "jobId": job_id}
                )
                st_res = _invoke_pcb_js(binary, target_session, st_js, timeout_s=30)
                st_obj = st_res.get("status") or {}
                state_str = str(st_obj.get("state") or st_obj.get("status") or "").lower()
                if isinstance(st_obj.get("progress"), (int, float)):
                    report.autoroute_progress = int(st_obj["progress"])
                if st_obj.get("error"):
                    err = st_obj["error"]
                    report.autoroute_error = f"{err.get('code', '')}: {err.get('message', '')}".strip(": ") if isinstance(err, dict) else str(err)
                if state_str in {"completed", "success", "succeeded", "done"} or st_obj.get("done") is True:
                    final_state = "completed"
                    break
                if state_str in {"failed", "error", "cancelled", "canceled", "unsupported"}:
                    final_state = state_str
                    break
            if final_state == "running":
                cancel_js = generate_pcb_finish_script(
                    {"action": "autoroute_cancel", "pcbName": report.pcb_name, "jobId": job_id}
                )
                try:
                    _invoke_pcb_js(binary, target_session, cancel_js, timeout_s=20)
                except Exception:
                    pass
                final_state = "timeout_cancelled"
            report.autoroute_status = final_state
        report.autoroute_duration_s = time.monotonic() - t0

        # 1b. Post-route Rule 15 trace bend auto-healer (convert acute <85 deg & 90 deg corners to 135 deg/orthogonal)
        if report.autoroute_status == "completed":
            try:
                heal_js = generate_pcb_finish_script(
                    {
                        "action": "heal_trace_bends",
                        "pcbName": report.pcb_name or pcb_name or "",
                        "acuteErrDeg": 85.0,
                        "rightWarnDeg": 95.0,
                        "pourNet": pour_net if pour_gnd else "",
                    }
                )
                heal_res = _invoke_pcb_js(binary, target_session, heal_js, timeout_s=max(timeout_s, 90))
                report.bends_healed_acute = int(heal_res.get("healedAcute", 0))
                report.bends_healed_right = int(heal_res.get("healedRight", 0))
            except Exception:
                pass

    # 2. Optional Dual-Layer Solid GND Copper Pour (TOP + BOTTOM, >= 0.40 mm board-edge inset, no dead islands)
    if pour_gnd:
        pour_js = generate_pcb_finish_script(
            {
                "action": "pour_gnd",
                "pcbName": report.pcb_name or pcb_name or "",
                "pourNet": pour_net,
                "layers": pour_layers or [1, 2],
                "edgeInsetMil": round(max(0.35, edge_inset_mm) / MM_PER_MIL, 1),
            }
        )
        pour_res = _invoke_pcb_js(binary, target_session, pour_js, timeout_s=max(timeout_s, 90))
        report.project_name = str(pour_res.get("projectName", report.project_name))
        report.pcb_name = str(pour_res.get("pcbName", report.pcb_name))
        report.pours_created = list(pour_res.get("createdPours") or [])
        report.copper_rebuilt = bool(pour_res.get("rebuilt", False))

    # 3. Optional Standalone Silkscreen Auto-Deoverlap
    if tidy_silkscreen:
        silk_js = render_js_template(
            "pcb_place.js",
            json_vars={
                "PLAN_JSON": {
                    "pcbName": report.pcb_name or pcb_name or "",
                    "importChanges": False,
                    "placements": [],
                    "drawBoardOutline": False,
                    "mountingHoles": [],
                    "tidySilkscreen": True,
                }
            },
        )
        silk_res = _invoke_pcb_js(binary, target_session, silk_js, timeout_s=timeout_s)
        report.project_name = str(silk_res.get("projectName", report.project_name))
        report.pcb_name = str(silk_res.get("pcbName", report.pcb_name))
        report.silkscreen_moved_count = int(silk_res.get("silkscreenMovedCount", 0))

    # 4. Extract live snapshot & run 14-Rule PCB DFM Audit BEFORE fab export so safety gate can protect Gerber generation
    live_snap = _extract_live_pcb_snapshot(
        binary,
        target_session,
        pcb_name=report.pcb_name or pcb_name,
        timeout_s=max(timeout_s, 120),
    )
    after_rep = audit_pcb_snapshot(live_snap, schematic_ir=schematic_ir)
    report.after_audit = after_rep.to_dict()
    if not report.project_name:
        report.project_name = after_rep.project_name
    if not report.pcb_name:
        report.pcb_name = after_rep.pcb_name

    # 5. Optional Visual Preview SVG Export (instant, zero-hang true-scale vector inspection)
    if export_preview:
        prev_root = Path(out_dir) if out_dir else (Path.cwd() / "tmp")
        prev_root.mkdir(parents=True, exist_ok=True)
        svg_file = prev_root / "pcb_preview.svg"
        svg_file.write_text(render_pcb_preview_svg(live_snap), encoding="utf-8")
        report.preview_pdf_path = str(svg_file).replace("\\", "/")

    # 6. Optional JLCPCB Manufacturing Pack Export (gated by unrouted-ratline & critical collision check!)
    if export_fab:
        blocked = evaluate_fab_export_gate(report.after_audit) if not force_export_fab else ""
        if blocked:
            report.fab_blocked_reason = blocked
            report.fab_errors.append(f"blocked: {blocked}")
        else:
            fab_root = (Path(out_dir) / "fab") if out_dir else (Path.cwd() / "tmp" / "fab")
            fab_root.mkdir(parents=True, exist_ok=True)
            fab_js = generate_pcb_finish_script(
                {
                    "action": "export_fab",
                    "pcbName": report.pcb_name or pcb_name or "",
                }
            )
            fab_res = _invoke_pcb_js(binary, target_session, fab_js, timeout_s=max(timeout_s, 90))
            report.project_name = str(fab_res.get("projectName", report.project_name))
            report.pcb_name = str(fab_res.get("pcbName", report.pcb_name))
            report.fab_errors = list(fab_res.get("errors") or [])
            for key, b64_field, name_field, default_ext in [
                ("gerber", "gerberB64", "gerberName", ".zip"),
                ("pick_and_place", "cplB64", "cplName", ".csv"),
                ("bom", "bomB64", "bomName", ".csv"),
            ]:
                raw_b64 = str(fab_res.get(b64_field) or "")
                if raw_b64:
                    fname = Path(str(fab_res.get(name_field) or f"{key}{default_ext}")).name
                    if not fname.lower().endswith(default_ext):
                        fname = f"{fname}{default_ext}"
                    target_path = fab_root / fname
                    target_path.write_bytes(base64.b64decode(raw_b64))
                    report.fab_files[key] = str(target_path).replace("\\", "/")

            if report.fab_files.get("gerber"):
                report.gerber_release_audit = audit_gerber_release_zip(
                    report.fab_files["gerber"],
                    expected_layers=len(pour_layers or [1, 2]),
                )
    report.power_thermal_budget = compute_pcb_power_budget()

    if out_dir:
        out_root = Path(out_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        (out_root / "pcb_finish_report.json").write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return report
