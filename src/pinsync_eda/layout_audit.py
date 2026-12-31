"""Deterministic Schematic Geometry & Visual Quality Gate (`pinsync audit-layout`).

Closes the visual quality loop (inspired by tscircuit PMARS Refine & KiCad preflight)
so PinSync-EDA never claims `converged: true` when a generated or tidied JLCEDA Pro
schematic still contains visual or geometric defects:
1.  `FRAME_OVERLAP_OR_TIGHT_GUTTER`: Adjacent module frames in the same row overlap
    or violate the minimum inter-module horizontal gutter (`>= min_gutter`, default 15u).
2.  `FRAME_VERTICAL_OVERLAP`: Vertically stacked module frames crowd or overlap the
    lower module's section heading (`top.minY - bot.maxY < 15u`).
3.  `FRAME_A4_BORDER_VIOLATION`: Any module frame breaches the A4 inner drawing border
    (left `< 20`, right `> 1142` vs red border at `X=1150`, bottom `< 20`, top `> 815`).
4.  `FRAME_TITLE_BLOCK_VIOLATION`: Any module frame in the right zone (`maxX > 460`)
    encroaches on or sits too close to the A4 bottom-right title block (`minY < 205`).
5.  `NETLABEL_ALIGNMENT_INCOMPLETE`: Outward NetLabel alignment missed one or more
    labels (`labels_aligned < labels_desired`).
6.  `TEXT_COLLISION_DETECTED`: Live canvas geometry scan detects a NetLabel colliding
    with a component body or pin number.
7.  `DRC_NON_ZERO`: Electrical DRC reported one or more violations (`drc_count > 0`).
8.  `NETLABEL_TEXT_OVERLAP`: Two standalone NetLabels overlap each other visually.
9.  `COMPONENT_ATTR_COLLISION`: A visible component Designator/Name/Value attribute
    overlaps a schematic wire or another component's body.
10. `COMPONENT_OUTSIDE_FRAME`: When module frames are drawn, a component body extends
    outside every enclosing dashed module frame.
11. `NETFLAG_BODY_COLLISION`: A power/ground netflag symbol collides with a component body.
12. `ATTR_OUTSIDE_FRAME`: A visible component attribute extends outside its enclosing frame.
13. `WIRE_PIN_OVERLAP`: A schematic wire overlaps or slices through the interior shaft of a
    component pin instead of terminating cleanly at the pin endpoint.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import tempfile
from typing import Any

from pinsync_eda.extractors.lceda_cli import (
    _run_cli,
    detect_eda_binary,
    resolve_live_session,
)
from pinsync_eda.js_loader import render_js_template
from pinsync_eda.rules_loader import get_drafting_params


@dataclass
class LayoutViolation:
    code: str
    severity: str  # "ERROR" | "WARNING"
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LayoutAuditReport:
    project_name: str = ""
    page_name: str = ""
    passed: bool = True
    error_count: int = 0
    warning_count: int = 0
    frame_count: int = 0
    labels_desired: int = 0
    labels_aligned: int = 0
    drc_count: int | None = None
    drc_warning_count: int = 0
    text_collision_count: int = 0
    netlabel_overlap_count: int = 0
    attr_collision_count: int = 0
    netflag_collision_count: int = 0
    frame_escape_count: int = 0
    attr_frame_escape_count: int = 0
    wire_pin_overlap_count: int = 0
    violations: list[LayoutViolation] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_markdown(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        lines = [
            f"## PinSync-EDA Geometry Audit Gate — {status}",
            f"- **Project**: `{self.project_name or 'N/A'}` (Page: `{self.page_name or 'P1'}`)",
            (
                f"- **Frames Checked**: {self.frame_count} | **DRC Errors**: {self.drc_count if self.drc_count is not None else 'N/A'} | "
                f"**DRC Warnings**: {self.drc_warning_count} | "
                f"**Label/Body Collisions**: {self.text_collision_count} | **Label/Label Overlaps**: {self.netlabel_overlap_count} | "
                f"**Attr Collisions**: {self.attr_collision_count} | **NetFlag Collisions**: {self.netflag_collision_count} | "
                f"**Frame Escapes**: {self.frame_escape_count} | **Attr Frame Escapes**: {self.attr_frame_escape_count} | "
                f"**Wire/Pin Overlaps**: {self.wire_pin_overlap_count}"
            ),
        ]
        if self.labels_desired > 0:
            lines.append(f"- **Outward NetLabel Alignment**: {self.labels_aligned}/{self.labels_desired}")
        lines.append(f"- **Errors**: {self.error_count} | **Warnings**: {self.warning_count}")
        if self.violations:
            lines.append("")
            for v in self.violations:
                lines.append(f"- **[{v.severity}] `{v.code}`**: {v.message}")
        return "\n".join(lines) + "\n"


def _normalize_frame_box(raw: dict[str, Any], idx: int) -> dict[str, Any] | None:
    """Normalize frame dicts from either drawModularCircuitFrames or raw rectangle queries."""
    title = str(raw.get("title") or f"Frame#{idx + 1}")
    if "minX" in raw and "maxX" in raw and "minY" in raw and "maxY" in raw:
        min_x = float(raw["minX"])
        min_y = float(raw["minY"])
        max_x = float(raw["maxX"])
        max_y = float(raw["maxY"])
    elif "topLeftX" in raw and "topLeftY" in raw and "width" in raw and "height" in raw:
        min_x = float(raw["topLeftX"])
        max_y = float(raw["topLeftY"])
        max_x = min_x + float(raw["width"])
        min_y = max_y - float(raw["height"])
    else:
        return None
    return {
        "title": title,
        "minX": min_x,
        "minY": min_y,
        "maxX": max_x,
        "maxY": max_y,
    }


def audit_schematic_geometry(
    *,
    frames: list[dict[str, Any]] | None = None,
    labels_desired: int = 0,
    labels_aligned: int = 0,
    drc_count: int | None = None,
    drc_warning_count: int = 0,
    drc_warnings: list[dict[str, Any]] | None = None,
    text_collisions: list[dict[str, Any]] | None = None,
    netlabel_overlaps: list[dict[str, Any]] | None = None,
    attr_collisions: list[dict[str, Any]] | None = None,
    netflag_collisions: list[dict[str, Any]] | None = None,
    frame_escapes: list[dict[str, Any]] | None = None,
    attr_frame_escapes: list[dict[str, Any]] | None = None,
    wire_pin_overlaps: list[dict[str, Any]] | None = None,
    project_name: str = "",
    page_name: str = "",
    drafting_params: dict[str, Any] | None = None,
    a4_safe_bounds: tuple[float, float, float, float] = (20.0, 20.0, 1142.0, 815.0),
) -> LayoutAuditReport:
    """Deterministic mathematical audit of schematic frame geometry, labels, collisions, and DRC."""
    drafting = get_drafting_params(overrides=drafting_params)
    min_gutter = float(drafting.get("minFrameGutter", 15.0))
    title_block_y = float(drafting.get("titleBlockClearanceY", 205.0))
    # Bold 14pt CJK headings render ~21u tall above titleOffsetY (5u) -> require >= 32u vertical clearance!
    min_vert_gap = float(drafting.get("titleFontSize", 14.0)) * 1.5 + float(drafting.get("titleOffsetY", 5.0)) + 6.0

    safe_min_x, safe_min_y, safe_max_x, safe_max_y = a4_safe_bounds
    violations: list[LayoutViolation] = []

    norm_frames: list[dict[str, Any]] = []
    for idx, raw in enumerate(frames or []):
        nb = _normalize_frame_box(raw, idx)
        if nb is not None:
            norm_frames.append(nb)

    # 1. A4 Inner Border & Title Block Clearance checks
    for f in norm_frames:
        t = f["title"]
        if f["minX"] < safe_min_x or f["maxX"] > safe_max_x or f["minY"] < safe_min_y or f["maxY"] > safe_max_y:
            violations.append(
                LayoutViolation(
                    code="FRAME_A4_BORDER_VIOLATION",
                    severity="ERROR",
                    message=(
                        f"Module frame '{t}' ({f['minX']:.0f}..{f['maxX']:.0f}, {f['minY']:.0f}..{f['maxY']:.0f}) "
                        f"breaches A4 safe inner border ({safe_min_x:.0f}..{safe_max_x:.0f}, {safe_min_y:.0f}..{safe_max_y:.0f})."
                    ),
                    details={"frame": f, "safeBounds": list(a4_safe_bounds)},
                )
            )
        if f["maxX"] > 460.0 and f["minY"] < title_block_y:
            violations.append(
                LayoutViolation(
                    code="FRAME_TITLE_BLOCK_VIOLATION",
                    severity="ERROR",
                    message=(
                        f"Module frame '{t}' bottom Y={f['minY']:.0f} (maxX={f['maxX']:.0f}) "
                        f"encroaches on A4 title block clearance (requires minY >= {title_block_y:.0f})."
                    ),
                    details={"frame": f, "requiredMinY": title_block_y},
                )
            )

    # 2. Pairwise Horizontal & Vertical Inter-Module Clearance checks
    for i in range(len(norm_frames)):
        for j in range(i + 1, len(norm_frames)):
            a = norm_frames[i]
            b = norm_frames[j]
            v_overlap = min(a["maxY"], b["maxY"]) - max(a["minY"], b["minY"])
            h_overlap = min(a["maxX"], b["maxX"]) - max(a["minX"], b["minX"])

            if v_overlap > 0:
                left, right = (a, b) if a["minX"] <= b["minX"] else (b, a)
                gap = right["minX"] - left["maxX"]
                if gap < min_gutter:
                    kind = "overlaps" if gap <= 0 else "violates min gutter with"
                    violations.append(
                        LayoutViolation(
                            code="FRAME_OVERLAP_OR_TIGHT_GUTTER",
                            severity="ERROR",
                            message=(
                                f"Module frame '{left['title']}' (maxX={left['maxX']:.0f}) {kind} "
                                f"'{right['title']}' (minX={right['minX']:.0f}): gap={gap:.1f}u < {min_gutter:.0f}u."
                            ),
                            details={"left": left, "right": right, "gap": gap, "minGutter": min_gutter},
                        )
                    )
            elif h_overlap > 0:
                top, bot = (a, b) if a["minY"] >= b["minY"] else (b, a)
                v_gap = top["minY"] - bot["maxY"]
                if v_gap < min_vert_gap:
                    violations.append(
                        LayoutViolation(
                            code="FRAME_VERTICAL_OVERLAP",
                            severity="ERROR",
                            message=(
                                f"Upper frame '{top['title']}' (minY={top['minY']:.0f}) crowds lower frame "
                                f"'{bot['title']}' (maxY={bot['maxY']:.0f}): vertical gap={v_gap:.1f}u < {min_vert_gap:.0f}u."
                            ),
                            details={"upper": top, "lower": bot, "verticalGap": v_gap, "minVerticalGap": min_vert_gap},
                        )
                    )

    # 3. Outward NetLabel Alignment completeness check
    if labels_desired > 0 and labels_aligned < labels_desired:
        violations.append(
            LayoutViolation(
                code="NETLABEL_ALIGNMENT_INCOMPLETE",
                severity="ERROR",
                message=(
                    f"Outward NetLabel alignment incomplete: {labels_aligned}/{labels_desired} aligned "
                    f"({labels_desired - labels_aligned} labels still at default position and may overlap pins/wires)."
                ),
                details={"labelsDesired": labels_desired, "labelsAligned": labels_aligned},
            )
        )

    # 4. Live text/pin/wire/frame collision lists (supplied by live canvas geometry probe)
    collisions = list(text_collisions or [])
    for col in collisions:
        violations.append(
            LayoutViolation(
                code="TEXT_COLLISION_DETECTED",
                severity="ERROR",
                message=str(col.get("message") or f"Text collision on '{col.get('text', '?')}'"),
                details=col,
            )
        )

    nl_overlaps = list(netlabel_overlaps or [])
    for ov in nl_overlaps:
        violations.append(
            LayoutViolation(
                code="NETLABEL_TEXT_OVERLAP",
                severity="ERROR",
                message=str(
                    ov.get("message")
                    or f"NetLabel '{ov.get('a', '?')}' overlaps NetLabel '{ov.get('b', '?')}'."
                ),
                details=ov,
            )
        )

    attr_cols = list(attr_collisions or [])
    for ac in attr_cols:
        violations.append(
            LayoutViolation(
                code="COMPONENT_ATTR_COLLISION",
                severity="ERROR",
                message=str(
                    ac.get("message")
                    or f"Component attribute '{ac.get('designator', '?')}.{ac.get('key', '?')}' collides with {ac.get('target', 'geometry')}."
                ),
                details=ac,
            )
        )

    nf_cols = list(netflag_collisions or [])
    for nc in nf_cols:
        violations.append(
            LayoutViolation(
                code="NETFLAG_BODY_COLLISION",
                severity="ERROR",
                message=str(
                    nc.get("message")
                    or f"Power/Ground symbol '{nc.get('flagNet', '?')}' collides with component '{nc.get('designator', '?')}'."
                ),
                details=nc,
            )
        )

    escapes = list(frame_escapes or [])
    for esc in escapes:
        violations.append(
            LayoutViolation(
                code="COMPONENT_OUTSIDE_FRAME",
                severity="ERROR",
                message=str(
                    esc.get("message")
                    or f"Component '{esc.get('designator', '?')}' extends outside its module dashed frame."
                ),
                details=esc,
            )
        )

    attr_escapes = list(attr_frame_escapes or [])
    for aesc in attr_escapes:
        violations.append(
            LayoutViolation(
                code="ATTR_OUTSIDE_FRAME",
                severity="ERROR",
                message=str(
                    aesc.get("message")
                    or f"Component attribute '{aesc.get('designator', '?')}.{aesc.get('key', '?')}' extends outside its module dashed frame."
                ),
                details=aesc,
            )
        )

    wp_overlaps = list(wire_pin_overlaps or [])
    for wpo in wp_overlaps:
        violations.append(
            LayoutViolation(
                code="WIRE_PIN_OVERLAP",
                severity="ERROR",
                message=str(
                    wpo.get("message")
                    or f"Wire overlaps '{wpo.get('designator', '?')}' pin {wpo.get('pinNumber', '?')} shaft."
                ),
                details=wpo,
            )
        )

    # 5. Electrical DRC errors (0-tolerance) vs non-electrical BOM/attribute warnings (e.g. ATTRMATCHCODE)
    if drc_count is not None and drc_count > 0:
        violations.append(
            LayoutViolation(
                code="DRC_NON_ZERO",
                severity="ERROR",
                message=f"JLCEDA schematic DRC reported {drc_count} electrical error(s); expected 0.",
                details={"drcCount": drc_count},
            )
        )
    warn_items = list(drc_warnings or [])
    effective_drc_warns = max(int(drc_warning_count or 0), len(warn_items))
    if warn_items:
        for w in warn_items:
            rule = str(w.get("rule") or w.get("code") or "DRC_WARN")
            prims = w.get("primitives") or []
            prim_names = ", ".join(str(p.get("name") or "") for p in prims[:6] if isinstance(p, dict))
            suffix = f" ({prim_names})" if prim_names else ""
            violations.append(
                LayoutViolation(
                    code="DRC_WARNING",
                    severity="WARNING",
                    message=f"JLCEDA non-electrical DRC warning '{rule}'{suffix}.",
                    details=w,
                )
            )
    elif effective_drc_warns > 0:
        violations.append(
            LayoutViolation(
                code="DRC_WARNING",
                severity="WARNING",
                message=f"JLCEDA reported {effective_drc_warns} non-electrical DRC warning(s).",
                details={"drcWarningCount": effective_drc_warns},
            )
        )

    err_count = sum(1 for v in violations if v.severity == "ERROR")
    warn_count = sum(1 for v in violations if v.severity == "WARNING")
    return LayoutAuditReport(
        project_name=project_name,
        page_name=page_name,
        passed=(err_count == 0),
        error_count=err_count,
        warning_count=warn_count,
        frame_count=len(norm_frames),
        labels_desired=labels_desired,
        labels_aligned=labels_aligned,
        drc_count=drc_count,
        drc_warning_count=effective_drc_warns,
        text_collision_count=len(collisions),
        netlabel_overlap_count=len(nl_overlaps),
        attr_collision_count=len(attr_cols),
        netflag_collision_count=len(nf_cols),
        frame_escape_count=len(escapes),
        attr_frame_escape_count=len(attr_escapes),
        wire_pin_overlap_count=len(wp_overlaps),
        violations=violations,
    )


def plan_geometry_refinement(
    audit: LayoutAuditReport,
    current_overrides: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """PMARS-inspired Refine planner: translate audit failures into tightened drafting overrides.

    Returns a new drafting_params override dict for a closed-loop Refine retry pass,
    or `None` when the audit already passed or no geometric parameter can address the failure.
    """
    if audit.passed:
        return None
    codes = {v.code for v in audit.violations if v.severity == "ERROR"}
    base = get_drafting_params(overrides=current_overrides)
    next_ov: dict[str, Any] = dict(current_overrides or {})
    changed = False

    if codes & {"FRAME_OVERLAP_OR_TIGHT_GUTTER", "FRAME_A4_BORDER_VIOLATION"}:
        next_ov["framePaddingX"] = max(6.0, float(base.get("framePaddingX", 12.0)) - 4.0)
        next_ov["targetFrameGutter"] = max(20.0, float(base.get("targetFrameGutter", 20.0)) + 4.0)
        next_ov["leftStubLength"] = max(20, int(base.get("leftStubLength", 30)) - 5)
        next_ov["rightStubLength"] = max(20, int(base.get("rightStubLength", 30)) - 5)
        changed = True

    if codes & {"FRAME_VERTICAL_OVERLAP", "FRAME_TITLE_BLOCK_VIOLATION"}:
        next_ov["framePaddingY"] = max(6.0, float(base.get("framePaddingY", 12.0)) - 4.0)
        next_ov["titleBlockClearanceY"] = max(205.0, float(base.get("titleBlockClearanceY", 205.0)) + 5.0)
        changed = True

    if "COMPONENT_OUTSIDE_FRAME" in codes:
        next_ov["framePaddingX"] = min(20.0, float(next_ov.get("framePaddingX", base.get("framePaddingX", 12.0))) + 4.0)
        next_ov["framePaddingY"] = min(20.0, float(next_ov.get("framePaddingY", base.get("framePaddingY", 12.0))) + 4.0)
        changed = True

    if codes & {"TEXT_COLLISION_DETECTED", "NETLABEL_TEXT_OVERLAP", "COMPONENT_ATTR_COLLISION", "ATTR_OUTSIDE_FRAME"}:
        next_ov["netLabelAnchorGap"] = min(10.0, float(base.get("netLabelAnchorGap", 4.0)) + 2.0)
        next_ov["wireClearanceMargin"] = min(8.0, float(base.get("wireClearanceMargin", 3.0)) + 2.0)
        next_ov["repositionCollidingComponentAttributes"] = True
        changed = True

    if "NETLABEL_ALIGNMENT_INCOMPLETE" in codes:
        next_ov["outwardNetLabelAlignment"] = True
        changed = True

    return next_ov if changed else None


def generate_live_layout_audit_js(
    *,
    page_name: str | None = None,
    drafting_params: dict[str, Any] | None = None,
) -> str:
    """Generate a read-only JLCEDA Pro JS probe that collects frames, NetLabel collisions, and DRC."""
    drafting = get_drafting_params(overrides=drafting_params)
    return render_js_template(
        "audit_layout.js",
        json_vars={
            "DRAFTING_JSON": drafting,
            "TARGET_PAGE_JSON": page_name or "",
        },
        indent=None,
    )


def audit_live_schematic(
    *,
    session_id: str | None = None,
    project_hint: str | None = None,
    page_name: str | None = None,
    timeout_s: int = 60,
) -> LayoutAuditReport:
    """Run read-only 13-rule geometry & visual quality audit on a live JLCEDA Pro schematic."""
    binary = detect_eda_binary()
    if not binary:
        raise RuntimeError("lceda-pro / easyeda-pro not found on PATH.")
    target_session = resolve_live_session(
        binary,
        session_id=session_id,
        project_hint=project_hint,
        probe=True,
    )
    js_code = generate_live_layout_audit_js(page_name=page_name)
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
        tf.write(js_code)
        tmp_path = Path(tf.name)
    try:
        invoked = _run_cli(
            binary,
            [
                "invoke",
                "--session",
                target_session,
                "--code-file",
                str(tmp_path).replace("\\", "/"),
                "--timeout",
                str(timeout_s * 1000),
            ],
            timeout=timeout_s + 10,
        )
    finally:
        tmp_path.unlink(missing_ok=True)

    if not invoked.get("ok"):
        raise RuntimeError(f"Live layout audit failed: {invoked.get('error')}")
    val = invoked.get("value") or {}
    return audit_schematic_geometry(
        frames=val.get("frames") or [],
        drc_count=int(val.get("drcCount", -1)),
        drc_warning_count=int(val.get("drcWarningCount", 0)),
        drc_warnings=val.get("drcWarnings") or [],
        text_collisions=val.get("textCollisions") or [],
        netlabel_overlaps=val.get("netlabelOverlaps") or [],
        attr_collisions=val.get("attrCollisions") or [],
        netflag_collisions=val.get("netflagCollisions") or [],
        frame_escapes=val.get("frameEscapes") or [],
        attr_frame_escapes=val.get("attrFrameEscapes") or [],
        wire_pin_overlaps=val.get("wirePinOverlaps") or [],
        project_name=str(val.get("projectName", "")),
        page_name=str(val.get("pageName", "")),
    )
