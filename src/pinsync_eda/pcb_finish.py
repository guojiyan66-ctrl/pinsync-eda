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
from pathlib import Path
import tempfile
import time
from typing import Any

from pinsync_eda.extractors.lceda_cli import (
    _run_cli,
    detect_eda_binary,
    extract_live_session,
    resolve_live_session,
)
from pinsync_eda.ir import HardwareIR
from pinsync_eda.js_loader import render_js_template
from pinsync_eda.pcb_audit import audit_live_pcb
from pinsync_eda.pcb_place import MM_PER_MIL, _mm_to_mil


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
    pour_gnd_requested: bool = False
    pours_created: list[dict[str, Any]] = field(default_factory=list)
    copper_rebuilt: bool = False
    tidy_silkscreen_requested: bool = False
    silkscreen_moved_count: int = 0
    export_fab_requested: bool = False
    fab_files: dict[str, str] = field(default_factory=dict)
    fab_errors: list[str] = field(default_factory=list)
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
            "pour_gnd_requested": self.pour_gnd_requested,
            "pours_created": self.pours_created,
            "copper_rebuilt": self.copper_rebuilt,
            "tidy_silkscreen_requested": self.tidy_silkscreen_requested,
            "silkscreen_moved_count": self.silkscreen_moved_count,
            "export_fab_requested": self.export_fab_requested,
            "fab_files": self.fab_files,
            "fab_errors": self.fab_errors,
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
        if self.pour_gnd_requested:
            layers = ", ".join(f"L{p.get('layer')}({p.get('net')})" for p in self.pours_created) or "none"
            lines.append(f"- **GND Copper Pour**: `{len(self.pours_created)}` plane(s) [{layers}] | Rebuilt: `{self.copper_rebuilt}`")
        if self.tidy_silkscreen_requested:
            lines.append(f"- **Silkscreen Auto-Deoverlap**: `{self.silkscreen_moved_count}` text(s) moved/resized")
        if self.export_fab_requested:
            if self.fab_files:
                lines.append("- **JLCPCB Fab Pack Exported**:")
                for kind, path in self.fab_files.items():
                    lines.append(f"  - `{kind}`: `{path}`")
            if self.fab_errors:
                lines.append(f"- **Fab Export Warnings**: `{'; '.join(self.fab_errors)}`")
        if self.after_audit:
            stats = self.after_audit.get("stats") or {}
            lines.append(
                f"- **Post-Finish 10-Rule PCB Audit**: "
                f"Passed=`{self.after_audit.get('passed')}` | "
                f"Errors=`{self.after_audit.get('error_count')}` | "
                f"Warnings=`{self.after_audit.get('warning_count')}` | "
                f"Unrouted Ratlines=`{stats.get('ratlines', 'N/A')}`"
            )
        return "\n".join(lines) + "\n"


def finish_live_pcb(
    *,
    session_id: str | None = None,
    project_hint: str | None = None,
    pcb_name: str | None = None,
    schematic_ir: HardwareIR | None = None,
    autoroute: bool = False,
    autoroute_mode: str = "completion",
    clear_routing: bool = False,
    autoroute_timeout_s: int = 120,
    pour_gnd: bool = False,
    pour_net: str = "GND",
    pour_layers: list[int] | None = None,
    edge_inset_mm: float = 0.4,
    tidy_silkscreen: bool = False,
    export_fab: bool = False,
    out_dir: str | Path | None = None,
    timeout_s: int = 60,
) -> PcbFinishReport:
    """Execute live JLCEDA Pro PCB finishing pipeline (autoroute -> GND pour -> silkscreen -> Gerber/BOM/CPL -> audit)."""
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
        export_fab_requested=export_fab,
    )

    # 1. Optional Non-Blocking Autorouting (official startAutoRouting + getAutoJobStatus poll loop)
    if autoroute:
        t0 = time.monotonic()
        start_js = generate_pcb_finish_script(
            {
                "action": "autoroute_start",
                "pcbName": pcb_name or "",
                "mode": autoroute_mode,
                "clearExisting": clear_routing,
            }
        )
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
                # Cancel cleanly so JLCEDA isn't left running an orphan autoroute job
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

    # 3. Optional Standalone Silkscreen Auto-Deoverlap (reuses pcb_place.js silkscreen pass with 0 moves)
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

    # 4. Optional JLCPCB Manufacturing Pack Export (Gerber.zip + PickAndPlace.csv + BOM.csv)
    if export_fab:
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

    # 5. Final 10-Rule PCB DFM Audit
    after_rep = audit_live_pcb(
        session_id=target_session,
        pcb_name=report.pcb_name or pcb_name,
        schematic_ir=schematic_ir,
        timeout_s=timeout_s,
    )
    report.after_audit = after_rep.to_dict()
    if not report.project_name:
        report.project_name = after_rep.project_name
    if not report.pcb_name:
        report.pcb_name = after_rep.pcb_name

    if out_dir:
        out_root = Path(out_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        (out_root / "pcb_finish_report.json").write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return report
