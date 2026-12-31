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
    netlabel_overlap_count: int = 0
    attr_collision_count: int = 0
    frame_escape_count: int = 0
    violations: list[LayoutViolation] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_markdown(self) -> str:
        status = "PASS" if self.passed else "FAIL"
        lines = [
            f"## PinSync-EDA Geometry Audit Gate — {status}",
            f"- **Project**: `{self.project_name or 'N/A'}` (Page: `{self.page_name or 'P1'}`)",
            (
                f"- **Frames Checked**: {self.frame_count} | **DRC**: {self.drc_count if self.drc_count is not None else 'N/A'} | "
                f"**Label/Body Collisions**: {self.text_collision_count} | **Label/Label Overlaps**: {self.netlabel_overlap_count} | "
                f"**Attr Collisions**: {self.attr_collision_count} | **Frame Escapes**: {self.frame_escape_count}"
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
    text_collisions: list[dict[str, Any]] | None = None,
    netlabel_overlaps: list[dict[str, Any]] | None = None,
    attr_collisions: list[dict[str, Any]] | None = None,
    frame_escapes: list[dict[str, Any]] | None = None,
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
        netlabel_overlap_count=len(nl_overlaps),
        attr_collision_count=len(attr_cols),
        frame_escape_count=len(escapes),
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

    if codes & {"TEXT_COLLISION_DETECTED", "NETLABEL_TEXT_OVERLAP", "COMPONENT_ATTR_COLLISION"}:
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
const allWires = (await eda.sch_PrimitiveWire.getAll()) || [];
const charW = Number(DRAFTING.attributeCharWidthUnits || 7.4);
const textH = Number(DRAFTING.attributeTextHeightUnits || 9);
const rectHit = (a, b) => !(a.maxX <= b.minX || a.minX >= b.maxX || a.maxY <= b.minY || a.minY >= b.maxY);
const shrinkRect = (r, m) => ({ minX: r.minX + m, minY: r.minY + m, maxX: r.maxX - m, maxY: r.maxY - m });

const wireSegs = [];
for (const w of allWires) {
  const line = typeof w.getState_Line === 'function' ? w.getState_Line() : null;
  if (!Array.isArray(line)) continue;
  const flat = Array.isArray(line[0]) ? line.flat(2) : line;
  for (let i = 0; i + 3 < flat.length; i += 2) {
    const x1 = Number(flat[i]), y1 = Number(flat[i + 1]), x2 = Number(flat[i + 2]), y2 = Number(flat[i + 3]);
    if ([x1, y1, x2, y2].every(Number.isFinite)) {
      wireSegs.push({ minX: Math.min(x1, x2), maxX: Math.max(x1, x2), minY: Math.min(y1, y2), maxY: Math.max(y1, y2) });
    }
  }
}

const partDesById = new Map();
for (const p of parts) {
  partDesById.set(p.getState_PrimitiveId(), String(p.getState_Designator() || ''));
}

const textCollisions = [];
const netlabelOverlaps = [];
const attrCollisions = [];
const frameEscapes = [];
const standaloneLabelBoxes = [];

function attrBox(ax, ay, text, am) {
  const lw = Math.max(14, text.length * charW);
  if (am === 7 || am === 8 || am === 9) {
    return { minX: ax - lw, minY: ay - 4, maxX: ax, maxY: ay + 4 };
  }
  if (am === 4 || am === 5 || am === 6) {
    return { minX: ax - lw / 2, minY: ay - 4, maxX: ax + lw / 2, maxY: ay + 4 };
  }
  if (am === 2) {
    return { minX: ax, minY: ay - 4, maxX: ax + lw, maxY: ay + 4 };
  }
  return { minX: ax, minY: ay, maxX: ax + lw, maxY: ay + textH };
}

for (const a of allAttrs) {
  const pid = typeof a.getState_ParentPrimitiveId === 'function' ? a.getState_ParentPrimitiveId() : null;
  const vis = typeof a.getState_Visible === 'function' ? a.getState_Visible() : true;
  if (vis === false) continue;
  const k = String(a.getState_Key() || '').toLowerCase();
  const v = String(a.getState_Value() || '');
  if (!v || v.startsWith('={')) continue;
  const ax = Number(a.getState_X());
  const ay = Number(a.getState_Y());
  if (!Number.isFinite(ax) || !Number.isFinite(ay)) continue;
  const am = typeof a.getState_AlignMode === 'function' ? Number(a.getState_AlignMode() || 3) : 3;
  const box = attrBox(ax, ay, v, am);

  if (pid && partIds.has(pid)) {
    if (k !== 'designator' && k !== 'name' && k !== 'value') continue;
    const ownerDes = partDesById.get(pid) || '';
    const inner = shrinkRect(box, 1.5);
    if (inner.maxX <= inner.minX || inner.maxY <= inner.minY) continue;
    for (const bb of bodyBoxes) {
      if (bb.designator === ownerDes) continue;
      if (rectHit(inner, bb)) {
        attrCollisions.push({
          kind: 'attr_on_other_body',
          designator: ownerDes,
          key: k,
          text: v,
          target: bb.designator,
          message: `Attribute '${ownerDes}.${k}' ('${v}') overlaps component '${bb.designator}' body.`,
        });
        break;
      }
    }
    for (const ws of wireSegs) {
      if (rectHit(inner, ws)) {
        attrCollisions.push({
          kind: 'attr_on_wire',
          designator: ownerDes,
          key: k,
          text: v,
          target: 'wire',
          message: `Attribute '${ownerDes}.${k}' ('${v}') at (${ax},${ay}) crosses a schematic wire.`,
        });
        break;
      }
    }
    continue;
  }

  if (pid && flagIds.has(pid)) continue;
  if (k !== 'name') continue;

  standaloneLabelBoxes.push({ text: v, x: ax, y: ay, am, box });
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

// 3. Pairwise standalone NetLabel overlap check (Rule 8)
for (let i = 0; i < standaloneLabelBoxes.length; i += 1) {
  for (let j = i + 1; j < standaloneLabelBoxes.length; j += 1) {
    const la = standaloneLabelBoxes[i];
    const lb = standaloneLabelBoxes[j];
    const sa = shrinkRect(la.box, 1.0);
    const sb = shrinkRect(lb.box, 1.0);
    if (sa.maxX > sa.minX && sb.maxX > sb.minX && rectHit(sa, sb)) {
      netlabelOverlaps.push({
        a: la.text,
        b: lb.text,
        message: `NetLabel '${la.text}' at (${la.x},${la.y}) overlaps NetLabel '${lb.text}' at (${lb.x},${lb.y}).`,
      });
    }
  }
}

// 4. Component-outside-module-frame check (Rule 10)
if (frames.length > 0) {
  const fRects = frames.map(f => ({
    title: f.title,
    minX: f.topLeftX - 2,
    maxX: f.topLeftX + f.width + 2,
    minY: f.topLeftY - f.height - 2,
    maxY: f.topLeftY + 2,
  }));
  for (const bb of bodyBoxes) {
    const insideAny = fRects.some(
      fr => bb.minX >= fr.minX && bb.maxX <= fr.maxX && bb.minY >= fr.minY && bb.maxY <= fr.maxY
    );
    if (!insideAny) {
      frameEscapes.push({
        designator: bb.designator,
        bodyBox: bb,
        message: `Component '${bb.designator}' (${Math.round(bb.minX)}..${Math.round(bb.maxX)}, ${Math.round(bb.minY)}..${Math.round(bb.maxY)}) extends outside every module dashed frame.`,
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
  netlabelOverlaps,
  attrCollisions,
  frameEscapes,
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
    """Run read-only 10-rule geometry & visual quality audit on a live JLCEDA Pro schematic."""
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
        netlabel_overlaps=val.get("netlabelOverlaps") or [],
        attr_collisions=val.get("attrCollisions") or [],
        frame_escapes=val.get("frameEscapes") or [],
        project_name=str(val.get("projectName", "")),
        page_name=str(val.get("pageName", "")),
    )
