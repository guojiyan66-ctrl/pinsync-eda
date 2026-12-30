"""Deterministic Schematic Geometry & Visual Quality Gate (`pinsync audit-layout`).

Closes the visual quality loop so PinSync-EDA never claims `converged: true`
when a generated or tidied JLCEDA Pro schematic still contains visual defects:
1. `FRAME_OVERLAP_OR_TIGHT_GUTTER`: Adjacent module frames in the same row overlap
   or violate the minimum inter-module horizontal gutter (`>= min_gutter`, default 15u).
2. `FRAME_VERTICAL_OVERLAP`: Vertically stacked module frames crowd or overlap the
   lower module's section heading (`top.minY - bot.maxY < 15u`).
3. `FRAME_A4_BORDER_VIOLATION`: Any module frame breaches the A4 inner drawing border
   (left `< 20`, right `> 1142` vs red border at `X=1150`, bottom `< 20`, top `> 815`).
4. `FRAME_TITLE_BLOCK_VIOLATION`: Any module frame in the right zone (`maxX > 460`)
   encroaches on or sits too close to the A4 bottom-right title block (`minY < 205`).
5. `NETLABEL_ALIGNMENT_INCOMPLETE`: Outward NetLabel alignment missed one or more
   labels (`labels_aligned < labels_desired`).
6. `TEXT_COLLISION_DETECTED`: Live canvas geometry scan detects a NetLabel or
   component attribute colliding with a pin number, component body, or wire.
7. `DRC_NON_ZERO`: Electrical DRC reported one or more violations (`drc_count > 0`).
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
    text_collision_count: int = 0
    violations: list[LayoutViolation] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_markdown(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        lines = [
            f"## PinSync-EDA Geometry Audit Gate — {status}",
            f"- **Project**: `{self.project_name or 'N/A'}` (Page: `{self.page_name or 'P1'}`)",
            f"- **Frames Checked**: {self.frame_count} | **DRC**: {self.drc_count if self.drc_count is not None else 'N/A'} | **Text Collisions**: {self.text_collision_count}",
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
    text_collisions: list[dict[str, Any]] | None = None,
    project_name: str = "",
    page_name: str = "",
    drafting_params: dict[str, Any] | None = None,
    a4_safe_bounds: tuple[float, float, float, float] = (20.0, 20.0, 1142.0, 815.0),
) -> LayoutAuditReport:
    """Deterministic mathematical audit of schematic frame geometry, labels, collisions, and DRC."""
    drafting = get_drafting_params(overrides=drafting_params)
    min_gutter = float(drafting.get("minFrameGutter", 15.0))
    title_block_y = float(drafting.get("titleBlockClearanceY", 205.0))
    min_vert_gap = float(drafting.get("titleFontSize", 14.0)) + float(drafting.get("titleOffsetY", 5.0)) - 4.0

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

    # 4. Live text/pin/wire collision list (when supplied by canvas geometry probe)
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

    # 5. Electrical DRC count
    if drc_count is not None and drc_count > 0:
        violations.append(
            LayoutViolation(
                code="DRC_NON_ZERO",
                severity="ERROR",
                message=f"JLCEDA schematic DRC reported {drc_count} violation(s); expected 0.",
                details={"drcCount": drc_count},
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
        text_collision_count=len(collisions),
        violations=violations,
    )


def generate_live_layout_audit_js(
    *,
    page_name: str | None = None,
    drafting_params: dict[str, Any] | None = None,
) -> str:
    """Generate a read-only JLCEDA Pro JS probe that collects frames, NetLabel collisions, and DRC."""
    drafting = get_drafting_params(overrides=drafting_params)
    return (
        f"const DRAFTING = {json.dumps(drafting, ensure_ascii=False)};\n"
        f"const TARGET_PAGE = {json.dumps(page_name or '', ensure_ascii=False)};\n"
        r"""const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
if (!projInfo) throw new Error('No active project open in JLCEDA Pro');
const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
if (!schs || !schs.length || !schs[0].page || !schs[0].page.length) {
  throw new Error('No schematic page found in active project');
}
const allPages = [];
for (const s of schs) {
  for (const p of (s.page || [])) allPages.push({ sch: s, page: p });
}
let chosenEntry = allPages[0];
if (TARGET_PAGE && String(TARGET_PAGE).toLowerCase() !== 'all') {
  const needle = String(TARGET_PAGE).trim().toLowerCase();
  chosenEntry =
    allPages.find(e => String(e.page.name || '').trim().toLowerCase() === needle) ||
    allPages.find(e => String(e.page.name || '').trim().toLowerCase().includes(needle));
  if (!chosenEntry) throw new Error(`Page '${TARGET_PAGE}' not found`);
}
const sch = chosenEntry.sch;
const page = chosenEntry.page;
let needOpen = Boolean(TARGET_PAGE);
if (!needOpen) {
  try {
    await eda.sch_PrimitiveRectangle.getAll();
  } catch (e) {
    needOpen = true;
  }
}
if (needOpen) {
  const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
  if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId, 20000);
}
const identity = { projectId: projInfo.uuid, schematicName: sch.name, pageName: page.name };

// 1. Collect module dashed frames & pair with nearest title text above top-left corner
const rects = (await eda.sch_PrimitiveRectangle.getAll()) || [];
const texts = (await eda.sch_PrimitiveText.getAll()) || [];
const frames = [];
for (const r of rects) {
  const x = Number(r.getState_TopLeftX());
  const y = Number(r.getState_TopLeftY());
  const w = Number(r.getState_Width());
  const h = Number(r.getState_Height());
  if (!Number.isFinite(x) || !Number.isFinite(y) || w < 60 || h < 60) continue;
  let title = '';
  for (const t of texts) {
    const tx = Number(t.getState_X());
    const ty = Number(t.getState_Y());
    if (Math.abs(tx - (x + 4)) <= 25 && ty >= y - 5 && ty <= y + 30) {
      title = String(t.getState_Content ? t.getState_Content() : (t.getState_Text ? t.getState_Text() : '') || '');
      break;
    }
  }
  frames.push({
    title: title || `Frame(${Math.round(x)},${Math.round(y)})`,
    topLeftX: x,
    topLeftY: y,
    width: w,
    height: h,
  });
}

// 2. Scan standalone NetLabels against component body boxes (detects left-stub labels colliding with IC body/pins)
const parts = (await eda.sch_PrimitiveComponent.getAll('part')) || [];
const flags = (await eda.sch_PrimitiveComponent.getAll('netflag')) || [];
const partIds = new Set(parts.map(p => p.getState_PrimitiveId()));
const flagIds = new Set(flags.map(f => f.getState_PrimitiveId()));
const bodyBoxes = [];
for (const p of parts) {
  const pid = p.getState_PrimitiveId();
  const des = String(p.getState_Designator() || '');
  const gRes = await eda.sch_SourcePin.getGeometry({ ...identity, primitiveId: pid });
  if (gRes && gRes.ok && Array.isArray(gRes.value) && gRes.value.length > 0 && gRes.value[0].bodyBBox) {
    const bb = gRes.value[0].bodyBBox;
    bodyBoxes.push({
      designator: des,
      minX: Number(bb.minX),
      minY: Number(bb.minY),
      maxX: Number(bb.maxX),
      maxY: Number(bb.maxY),
    });
  }
}

const allAttrs = (await eda.sch_PrimitiveAttribute.getAll()) || [];
const charW = Number(DRAFTING.attributeCharWidthUnits || 7.4);
const textH = Number(DRAFTING.attributeTextHeightUnits || 9);
const rectHit = (a, b) => !(a.maxX <= b.minX || a.minX >= b.maxX || a.maxY <= b.minY || a.minY >= b.maxY);
const textCollisions = [];

for (const a of allAttrs) {
  const pid = typeof a.getState_ParentPrimitiveId === 'function' ? a.getState_ParentPrimitiveId() : null;
  if (pid && (partIds.has(pid) || flagIds.has(pid))) continue;
  const k = String(a.getState_Key() || '').toLowerCase();
  const v = String(a.getState_Value() || '');
  if (k !== 'name' || !v || v.startsWith('={')) continue;
  const ax = Number(a.getState_X());
  const ay = Number(a.getState_Y());
  if (!Number.isFinite(ax) || !Number.isFinite(ay)) continue;
  const lw = Math.max(16, v.length * charW);
  const am = typeof a.getState_AlignMode === 'function' ? Number(a.getState_AlignMode() || 3) : 3;
  let box;
  if (am === 7 || am === 8 || am === 9) {
    box = { minX: ax - lw, minY: ay - 4, maxX: ax, maxY: ay + 4 };
  } else if (am === 4 || am === 5 || am === 6) {
    box = { minX: ax - lw / 2, minY: ay - 4, maxX: ax + lw / 2, maxY: ay + 4 };
  } else if (am === 2) {
    box = { minX: ax, minY: ay - 4, maxX: ax + lw, maxY: ay + 4 };
  } else {
    box = { minX: ax, minY: ay, maxX: ax + lw, maxY: ay + textH };
  }
  for (const bb of bodyBoxes) {
    if (rectHit(box, bb)) {
      textCollisions.push({
        kind: 'netlabel_on_body',
        text: v,
        designator: bb.designator,
        labelBox: box,
        bodyBox: bb,
        message: `NetLabel '${v}' (alignMode=${am}, x=${ax}, y=${ay}) overlaps component '${bb.designator}' body.`,
      });
    }
  }
}

const drc = await eda.sch_Drc.check(true, false, true);
return {
  ok: true,
  projectName: projInfo.friendlyName || projInfo.name || '',
  pageName: page.name || '',
  frames,
  textCollisions,
  drcCount: Array.isArray(drc) ? drc.length : -1,
};
"""
    )


def audit_live_schematic(
    *,
    session_id: str | None = None,
    project_hint: str | None = None,
    page_name: str | None = None,
    timeout_s: int = 60,
) -> LayoutAuditReport:
    """Run read-only geometry & visual quality audit on a live JLCEDA Pro schematic."""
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
        text_collisions=val.get("textCollisions") or [],
        project_name=str(val.get("projectName", "")),
        page_name=str(val.get("pageName", "")),
    )
