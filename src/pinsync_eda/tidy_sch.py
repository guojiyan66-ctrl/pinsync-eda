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
    return r"""
async function repositionCollidingComponentAttributes() {
  if (!DRAFTING.repositionCollidingComponentAttributes) {
    return { count: 0, moved: [] };
  }

  const snapGrid = (v) => Math.round(Number(v) / (DRAFTING.fineGridStep || 5)) * (DRAFTING.fineGridStep || 5);
  const rectHit = (a, b) => !(a.maxX < b.minX || a.minX > b.maxX || a.maxY < b.minY || a.minY > b.maxY);
  const segBox = (a, b, mx, my) => ({
    minX: Math.min(a[0], b[0]) - mx,
    minY: Math.min(a[1], b[1]) - my,
    maxX: Math.max(a[0], b[0]) + mx,
    maxY: Math.max(a[1], b[1]) + my,
  });

  function extractLinePts(line) {
    const pts = [];
    if (!Array.isArray(line)) return pts;
    if (line.length > 0 && Array.isArray(line[0])) {
      for (const seg of line) {
        if (Array.isArray(seg) && seg.length >= 2) pts.push([Number(seg[0]), Number(seg[1])]);
      }
    } else {
      for (let i = 0; i + 1 < line.length; i += 2) {
        pts.push([Number(line[i]), Number(line[i + 1])]);
      }
    }
    return pts;
  }

  // 1. Collect all parts, their exact pin leads, and padded body boxes
  const parts = (await eda.sch_PrimitiveComponent.getAll('part')) || [];
  const partMap = new Map();
  const bodyBoxes = [];
  const pinLeadBoxes = [];
  const pinMargin = Number(DRAFTING.pinClearanceMargin || 5);
  const wireMargin = Number(DRAFTING.wireClearanceMargin || 3);
  const charW = Number(DRAFTING.attributeCharWidthUnits || 7.4);
  const textH = Number(DRAFTING.attributeTextHeightUnits || 9);

  for (const p of parts) {
    const pid = p.getState_PrimitiveId();
    const des = String(p.getState_Designator() || '');
    const gRes = await eda.sch_SourcePin.getGeometry({ ...identity, primitiveId: pid });
    if (!gRes.ok || !Array.isArray(gRes.value) || gRes.value.length === 0) continue;
    const pins = gRes.value;
    const bbox = pins[0].bodyBBox;
    if (!bbox) continue;

    // Multi-pin ICs/switches often draw their outer outline slightly past pin roots
    // when pin roots sit flush against bbox edges (e.g. TP4056 top edge or MSK12C02 bottom edge).
    const isMultiPin = pins.length >= 3;
    const hasTopPins = pins.some(pin => pin.side === 'top');
    const hasBotPins = pins.some(pin => pin.side === 'bottom');
    const sidePins = pins.filter(pin => pin.side === 'left' || pin.side === 'right');
    const maxSideY = sidePins.length ? Math.max(...sidePins.map(pin => Number(pin.y))) : -Infinity;
    const minSideY = sidePins.length ? Math.min(...sidePins.map(pin => Number(pin.y))) : Infinity;

    const padX = isMultiPin ? 2 : 1;
    const padTop = isMultiPin
      ? (!hasTopPins && (bbox.maxY - maxSideY) < 5 ? 20 : 3)
      : 1;
    const padBot = isMultiPin
      ? (!hasBotPins && (minSideY - bbox.minY) < 15 ? 10 : 3)
      : 1;
    const bBox = {
      partId: pid,
      designator: des,
      minX: bbox.minX - padX,
      minY: bbox.minY - padBot,
      maxX: bbox.maxX + padX,
      maxY: bbox.maxY + padTop,
    };
    bodyBoxes.push(bBox);
    partMap.set(pid, { id: pid, designator: des, bbox, pins, isMultiPin });

    for (const pin of pins) {
      const px = Number(pin.x), py = Number(pin.y);
      let rx = px, ry = py;
      if (pin.side === 'left') rx = bbox.minX;
      else if (pin.side === 'right') rx = bbox.maxX;
      else if (pin.side === 'top') ry = bbox.maxY;
      else if (pin.side === 'bottom') ry = bbox.minY;
      pinLeadBoxes.push(segBox([px, py], [rx, ry], pinMargin, pinMargin));
    }
  }

  // 2. Collect ALL final wire segments on the sheet
  const rawWires = (await eda.sch_PrimitiveWire.getAll()) || [];
  const wireBoxes = [];
  for (const w of rawWires) {
    const pts = extractLinePts(w.getState_Line());
    if (pts.length === 2) {
      wireBoxes.push(segBox(pts[0], pts[1], wireMargin, wireMargin));
    } else {
      for (let i = 0; i + 1 < pts.length; i += 2) {
        wireBoxes.push(segBox(pts[i], pts[i + 1], wireMargin, wireMargin));
      }
      // Also handle continuous polyline arrays (length >= 3 odd or chained)
      if (pts.length >= 3) {
        for (let i = 0; i + 1 < pts.length; i += 1) {
          const dx = Math.abs(pts[i][0] - pts[i + 1][0]);
          const dy = Math.abs(pts[i][1] - pts[i + 1][1]);
          if (dx < 0.5 || dy < 0.5) {
            wireBoxes.push(segBox(pts[i], pts[i + 1], wireMargin, wireMargin));
          }
        }
      }
    }
  }

  // 3. Collect Power/Ground flag boxes & lift Power NetFlag Name text clear of the T-bar
  const flags = (await eda.sch_PrimitiveComponent.getAll('netflag')) || [];
  const flagMap = new Map();
  const flagBoxes = [];
  for (const f of flags) {
    const fid = f.getState_PrimitiveId();
    const fx = Number(f.getState_X());
    const fy = Number(f.getState_Y());
    const frot = typeof f.getState_Rotation === 'function' ? Number(f.getState_Rotation() || 0) : 0;
    const fnet = String(f.getState_Net() || '');
    flagMap.set(fid, { id: fid, x: fx, y: fy, rot: frot, net: fnet });
    const isGndFlag = /^(A|D|P)?GND\d*$|^VSS\d*$/i.test(fnet);
    const fw = Math.max(24, fnet.length * 6.8);
    flagBoxes.push({
      minX: fx - fw / 2,
      minY: isGndFlag ? fy - 22 : fy - 12,
      maxX: fx + fw / 2,
      maxY: isGndFlag ? fy + 4 : fy + 22,
    });
  }

  // 4. Collect all attributes, separate NetLabels vs Component Attributes vs Power Flag Name Attributes
  const allAttrs = (await eda.sch_PrimitiveAttribute.getAll()) || [];
  const kvByParent = new Map();
  const visibleCompAttrs = [];
  const visibleFlagNameAttrs = [];
  const netLabelBoxes = [];

  for (const a of allAttrs) {
    const parentId = typeof a.getState_ParentPrimitiveId === 'function' ? a.getState_ParentPrimitiveId() : null;
    const key = String(a.getState_Key() || '');
    const val = String(a.getState_Value() || '');
    const ax = Number(a.getState_X());
    const ay = Number(a.getState_Y());
    const valVis = typeof a.getState_ValueVisible === 'function' ? Boolean(a.getState_ValueVisible()) : false;

    if (parentId && partMap.has(parentId)) {
      if (!kvByParent.has(parentId)) kvByParent.set(parentId, {});
      kvByParent.get(parentId)[key] = val;
      if (valVis && (key === 'Designator' || key === 'Name' || key === 'Value') && Number.isFinite(ax) && Number.isFinite(ay)) {
        visibleCompAttrs.push({
          id: a.getState_PrimitiveId(),
          parentId,
          key,
          rawVal: val,
          x: ax,
          y: ay,
        });
      }
    } else if (parentId && flagMap.has(parentId)) {
      if (valVis && key === 'Name' && val && Number.isFinite(ax) && Number.isFinite(ay)) {
        visibleFlagNameAttrs.push({
          id: a.getState_PrimitiveId(),
          parentId,
          key,
          val,
          x: ax,
          y: ay,
        });
      }
    } else if (key.toLowerCase() === 'name' && val && !val.startsWith('={') && Number.isFinite(ax) && Number.isFinite(ay)) {
      const lw = Math.max(24, val.length * charW + 4);
      const am = typeof a.getState_AlignMode === 'function' ? Number(a.getState_AlignMode() || 3) : 3;
      if (am === 7 || am === 8 || am === 9) {
        // Right-aligned NetLabel grows leftward from anchor (ax, ay)
        netLabelBoxes.push({ minX: ax - lw, minY: ay - 4, maxX: ax, maxY: ay + 5 });
      } else if (am === 4 || am === 5 || am === 6) {
        netLabelBoxes.push({ minX: ax - lw / 2, minY: ay - 4, maxX: ax + lw / 2, maxY: ay + 5 });
      } else if (am === 2) {
        netLabelBoxes.push({ minX: ax, minY: ay - 4, maxX: ax + lw, maxY: ay + 5 });
      } else {
        netLabelBoxes.push({ minX: ax - 1, minY: ay, maxX: ax + lw, maxY: ay + textH });
      }
    }
  }

  const moved = [];

  // 4b. Lift Power NetFlag `Name` attributes off the red T-bar (JLCEDA default is +10 which clips underscores like VBUS_5V)
  const flagTargetOffset = Number(DRAFTING.powerFlagLabelOffset || 15);
  for (const fa of visibleFlagNameAttrs) {
    const fl = flagMap.get(fa.parentId);
    if (!fl) continue;
    const isGnd = /^(A|D|P)?GND\d*$|^VSS\d*$/i.test(fl.net);
    if (isGnd) continue;
    const rad = (fl.rot * Math.PI) / 180;
    const nx = Math.round(-Math.sin(rad));
    const ny = Math.round(Math.cos(rad));
    // Project current offset along the flag's outward normal
    const curProj = (fa.x - fl.x) * nx + (fa.y - fl.y) * ny;
    if (curProj < flagTargetOffset - 0.5) {
      const tx = snapGrid(fl.x + nx * flagTargetOffset);
      const ty = snapGrid(fl.y + ny * flagTargetOffset);
      const upd = await eda.sch_SourcePrimitiveComponent.updateAttribute({
        ...identity,
        primitiveId: fl.id,
        key: 'Name',
        x: tx,
        y: ty,
        rotation: fl.rot || 0,
      });
      if (upd && upd.ok) {
        moved.push({
          designator: fl.net,
          key: 'NetFlag.Name',
          text: fa.val,
          from: [fa.x, fa.y],
          to: [tx, ty],
        });
      }
    }
  }

  function resolveText(parentId, rawVal) {
    const m = String(rawVal || '').match(/^=\{(.+)\}$/);
    if (!m) return String(rawVal || '');
    const kv = kvByParent.get(parentId) || {};
    return String(kv[m[1]] || rawVal);
  }

  function attrRect(x, y, text) {
    const w = Math.max(14, String(text || '').length * charW);
    return { minX: x - 1, minY: y, maxX: x + w, maxY: y + textH };
  }

  const placedAttrBoxes = [];

  function isAttrClear(rect) {
    if (rect.minX < 25 || rect.minY < 25) return false;
    for (const b of wireBoxes) if (rectHit(rect, b)) return false;
    for (const b of pinLeadBoxes) if (rectHit(rect, b)) return false;
    for (const b of bodyBoxes) if (rectHit(rect, b)) return false;
    for (const b of flagBoxes) if (rectHit(rect, b)) return false;
    for (const b of netLabelBoxes) if (rectHit(rect, b)) return false;
    for (const b of placedAttrBoxes) if (rectHit(rect, b)) return false;
    return true;
  }

  // Sort so Designator is evaluated before Name/Value for each component
  visibleCompAttrs.sort((a, b) => {
    if (a.parentId !== b.parentId) return a.parentId.localeCompare(b.parentId);
    const rank = { Designator: 0, Name: 1, Value: 2 };
    return (rank[a.key] ?? 9) - (rank[b.key] ?? 9);
  });

  for (const attr of visibleCompAttrs) {
    const part = partMap.get(attr.parentId);
    if (!part) continue;
    const text = resolveText(attr.parentId, attr.rawVal);
    if (!text) continue;
    const curRect = attrRect(attr.x, attr.y, text);
    if (isAttrClear(curRect)) {
      placedAttrBoxes.push(curRect);
      continue;
    }

    // Build clean 5-grid candidate positions near the parent component
    const bbox = part.bbox;
    const w = Math.max(14, text.length * charW);
    const candidates = [];
    const seen = new Set();
    const pushCand = (cx, cy) => {
      const sx = snapGrid(cx);
      const sy = snapGrid(cy);
      const k = `${sx},${sy}`;
      if (seen.has(k)) return;
      seen.add(k);
      candidates.push({ x: sx, y: sy, dist: Math.hypot(sx - attr.x, sy - attr.y) });
    };

    // 1. Horizontal slides along the current row (e.g., sliding TP4056-42-ESOP8 right past Pin 3 vertical wire)
    for (const dx of [10, 20, 30, 40, 50, 60, 70, 80, -10, -20, -30, -40, -50, -60, -80, -100, -120]) {
      pushCand(attr.x + dx, attr.y);
      pushCand(attr.x + dx, attr.y - 10);
      pushCand(attr.x + dx, attr.y + 10);
    }
    // 2. Above the component (for multi-pin ICs whose top side pin equals maxY, give generous 25u clearance)
    const topSidePins = part.pins.filter(p => p.side === 'left' || p.side === 'right');
    const topPinY = topSidePins.length ? Math.max(...topSidePins.map(p => Number(p.y))) : bbox.maxY;
    const aboveBase = (part.isMultiPin && Math.abs(topPinY - bbox.maxY) <= 2) ? bbox.maxY + 25 : bbox.maxY + 10;
    for (const dy of [0, 10, 20, 30]) {
      for (const cx of [bbox.minX, bbox.minX + 10, bbox.maxX + 10, bbox.minX - w - 10]) {
        pushCand(cx, aboveBase + dy);
      }
    }
    // 3. Below the component
    for (const dy of [15, 25, 35, 45]) {
      for (const cx of [bbox.minX, bbox.minX + 20, bbox.minX + 50, bbox.maxX + 10, bbox.minX - w - 10]) {
        pushCand(cx, bbox.minY - dy);
      }
    }
    // 4. Right and left of the component
    for (const cy of [bbox.maxY - 10, (bbox.minY + bbox.maxY) / 2, bbox.minY, bbox.minY - 15]) {
      pushCand(bbox.maxX + 10, cy);
      pushCand(bbox.maxX + 25, cy);
      pushCand(bbox.minX - w - 10, cy);
      pushCand(bbox.minX - w - 25, cy);
    }

    candidates.sort((a, b) => a.dist - b.dist);
    let chosen = null;
    for (const cand of candidates) {
      const r = attrRect(cand.x, cand.y, text);
      if (isAttrClear(r)) {
        chosen = { ...cand, rect: r };
        break;
      }
    }

    if (chosen) {
      const upd = await eda.sch_SourcePrimitiveComponent.updateAttribute({
        ...identity,
        primitiveId: attr.parentId,
        key: attr.key,
        x: chosen.x,
        y: chosen.y,
        rotation: 0,
      });
      if (upd && upd.ok) {
        placedAttrBoxes.push(chosen.rect);
        moved.push({
          designator: part.designator,
          key: attr.key,
          text,
          from: [attr.x, attr.y],
          to: [chosen.x, chosen.y],
        });
      } else {
        placedAttrBoxes.push(curRect);
      }
    } else {
      placedAttrBoxes.push(curRect);
    }
  }

  return { count: moved.length, moved };
}
"""


def build_module_framing_js_snippet() -> str:
    """Reusable JLCEDA Pro JS pass that classifies circuit modules by topology + semantics,
    encloses each functional block in a crisp dashed rounded frame (`SCH_PrimitiveRectangle`),
    and places a bold engineering section title (`SCH_PrimitiveText`) above its top-left corner.
    100% idempotent on repeat runs and purely graphical (0 netlist / 0 DRC impact).
    Expects `identity` and `DRAFTING` in scope.
    """
    return r"""
async function drawModularCircuitFrames(explicitGroups = null) {
  if (!DRAFTING.enableModuleFrames) {
    return { drawn: 0, skippedIdempotent: false, modules: [] };
  }

  const snapGrid = (v) => Math.round(Number(v) / (DRAFTING.fineGridStep || 5)) * (DRAFTING.fineGridStep || 5);
  const padX = Number(DRAFTING.framePaddingX ?? 12);
  const padY = Number(DRAFTING.framePaddingY ?? 12);
  const minGutter = Number(DRAFTING.minFrameGutter ?? 15);
  const targetGutter = Number(DRAFTING.targetFrameGutter ?? 20);
  const equalizeRowGutters = Boolean(DRAFTING.equalizeRowGutters ?? true);
  const titleBlockClearanceY = Number(DRAFTING.titleBlockClearanceY ?? 205);
  const frameLineType = Number(DRAFTING.frameLineType ?? 1);
  const frameLineWidth = Number(DRAFTING.frameLineWidth ?? 1);
  const frameCornerRadius = Number(DRAFTING.frameCornerRadius ?? 6);
  const frameColor = String(DRAFTING.frameColor || '#4A6B8A');
  const frameFillColor = String(DRAFTING.frameFillColor || 'none');
  const titleFontSize = Number(DRAFTING.titleFontSize ?? 14);
  const titleColor = String(DRAFTING.titleColor || '#1F4E79');
  const titleBold = Boolean(DRAFTING.titleBold ?? true);
  const titleOffsetY = Number(DRAFTING.titleOffsetY ?? 5);

  const isPowerRail = (net) => /^(VBUS|VBAT|VCC|VDD|VIN|VOUT|VSYS|3V3|5V|12V|1V8|2V8|\+\d)/i.test(String(net || ''));
  const isGroundRail = (net) => /^(A|D|P)?GND\d*$|^VSS\d*$/i.test(String(net || ''));

  function measureTextWidth(text, isNetLabel = false) {
    let w = 0;
    for (const ch of String(text || '')) {
      if (/[():\-., I1il|!]/.test(ch)) w += isNetLabel ? 4.4 : 2.8;
      else if (/[A-Z0-9_#]/.test(ch)) w += isNetLabel ? 7.4 : 4.3;
      else if (/[\u4e00-\u9fff]/.test(ch)) w += isNetLabel ? 11.0 : 10.2;
      else w += isNetLabel ? 6.0 : 3.6;
    }
    return Math.max(14, w + (isNetLabel ? 4 : 1));
  }

  function extractLinePts(line) {
    const pts = [];
    if (!Array.isArray(line)) return pts;
    if (line.length > 0 && Array.isArray(line[0])) {
      for (const seg of line) {
        if (Array.isArray(seg) && seg.length >= 2) pts.push([Number(seg[0]), Number(seg[1])]);
      }
    } else {
      for (let i = 0; i + 1 < line.length; i += 2) {
        pts.push([Number(line[i]), Number(line[i + 1])]);
      }
    }
    return pts;
  }

  function emptyBox() {
    return { minX: Infinity, minY: Infinity, maxX: -Infinity, maxY: -Infinity };
  }

  function expandPt(box, x, y, mx = 0, my = 0) {
    if (!Number.isFinite(x) || !Number.isFinite(y)) return;
    if (x - mx < box.minX) box.minX = x - mx;
    if (y - my < box.minY) box.minY = y - my;
    if (x + mx > box.maxX) box.maxX = x + mx;
    if (y + my > box.maxY) box.maxY = y + my;
  }

  function unionBox(a, b) {
    return {
      minX: Math.min(a.minX, b.minX),
      minY: Math.min(a.minY, b.minY),
      maxX: Math.max(a.maxX, b.maxX),
      maxY: Math.max(a.maxY, b.maxY),
    };
  }

  function boxesOverlap(a, b, margin = 0) {
    return !(
      a.maxX + margin < b.minX ||
      a.minX - margin > b.maxX ||
      a.maxY + margin < b.minY ||
      a.minY - margin > b.maxY
    );
  }

  function boxGap(a, b) {
    const dx = Math.max(0, b.minX - a.maxX, a.minX - b.maxX);
    const dy = Math.max(0, b.minY - a.maxY, a.minY - b.maxY);
    return Math.hypot(dx, dy);
  }

  function boxArea(b) {
    return Math.max(0, b.maxX - b.minX) * Math.max(0, b.maxY - b.minY);
  }

  async function collectSnapshotAndClusters() {
    const parts = (await eda.sch_PrimitiveComponent.getAll('part')) || [];
    if (parts.length < 2) return { clusters: [], partInfo: new Map() };

    const partInfo = new Map();
    const allPins = [];

    for (const p of parts) {
      const pid = p.getState_PrimitiveId();
      const des = String(p.getState_Designator() || '');
      const mfg = typeof p.getState_ManufacturerId === 'function' ? String(p.getState_ManufacturerId() || '') : '';
      const gRes = await eda.sch_SourcePin.getGeometry({ ...identity, primitiveId: pid });
      const pins = (gRes && gRes.ok && Array.isArray(gRes.value)) ? gRes.value : [];
      const box = emptyBox();
      if (pins.length > 0 && pins[0].bodyBBox) {
        const bb = pins[0].bodyBBox;
        expandPt(box, bb.minX, bb.minY, 2, 2);
        expandPt(box, bb.maxX, bb.maxY, 2, 2);
      } else {
        expandPt(box, Number(p.getState_X()), Number(p.getState_Y()), 15, 15);
      }
      for (const pin of pins) {
        expandPt(box, Number(pin.x), Number(pin.y), 5, 5);
        allPins.push({ ...pin, partId: pid });
      }
      partInfo.set(pid, {
        id: pid,
        designator: des,
        mfg,
        pinCount: pins.length,
        kv: {},
        box,
        nets: new Set(),
        powerNets: new Set(),
      });
    }

    // Collect NetFlags and visible attributes
    const flags = (await eda.sch_PrimitiveComponent.getAll('netflag')) || [];
    const flagMap = new Map();
    const flagList = [];
    for (const f of flags) {
      const fid = f.getState_PrimitiveId();
      const fx = Number(f.getState_X());
      const fy = Number(f.getState_Y());
      const fnet = String(f.getState_Net() || '');
      const obj = { id: fid, x: fx, y: fy, net: fnet, box: emptyBox() };
      const isGnd = isGroundRail(fnet);
      if (isGnd) {
        // JLCEDA Ground symbol bars hang ~19u below the pin anchor -> reserve 20u so dashed frame never touches GND
        expandPt(obj.box, fx - 12, fy - 20);
        expandPt(obj.box, fx + 12, fy + 4);
      } else {
        const fw = measureTextWidth(fnet, true);
        expandPt(obj.box, fx - fw / 2, fy - 4);
        expandPt(obj.box, fx + fw / 2, fy + 22);
      }
      flagMap.set(fid, obj);
      flagList.push(obj);
    }

    const attrs = (await eda.sch_PrimitiveAttribute.getAll()) || [];
    const standaloneLabels = [];
    for (const a of attrs) {
      const parentId = typeof a.getState_ParentPrimitiveId === 'function' ? a.getState_ParentPrimitiveId() : null;
      const key = String(a.getState_Key() || '');
      const val = String(a.getState_Value() || '');
      const ax = Number(a.getState_X());
      const ay = Number(a.getState_Y());
      const vis = typeof a.getState_ValueVisible === 'function' ? Boolean(a.getState_ValueVisible()) : false;
      const am = typeof a.getState_AlignMode === 'function' ? Number(a.getState_AlignMode() || 3) : 3;

      if (parentId && partInfo.has(parentId)) {
        partInfo.get(parentId).kv[key] = val;
      } else if (parentId && flagMap.has(parentId) && vis && key === 'Name' && val) {
        const fl = flagMap.get(parentId);
        const tw = measureTextWidth(val, true);
        if (am === 4 || am === 5 || am === 6) {
          expandPt(fl.box, ax - tw / 2, ay);
          expandPt(fl.box, ax + tw / 2, ay + 9);
        } else {
          expandPt(fl.box, ax, ay);
          expandPt(fl.box, ax + tw, ay + 9);
        }
      } else if (key.toLowerCase() === 'name' && val && !val.startsWith('={') && Number.isFinite(ax) && Number.isFinite(ay)) {
        const tw = measureTextWidth(val, true);
        const lbox = emptyBox();
        if (am === 7 || am === 8 || am === 9) {
          expandPt(lbox, ax - tw, ay - 4);
          expandPt(lbox, ax + 5, ay + 5);
        } else if (am === 4 || am === 5 || am === 6) {
          expandPt(lbox, ax - tw / 2, ay - 4);
          expandPt(lbox, ax + tw / 2, ay + 5);
        } else if (am === 2) {
          expandPt(lbox, ax - 5, ay - 4);
          expandPt(lbox, ax + tw, ay + 5);
        } else {
          expandPt(lbox, ax - 1, ay);
          expandPt(lbox, ax + tw, ay + 9);
        }
        standaloneLabels.push({ net: val, x: ax, y: ay, align: am, box: lbox });
      }
    }

    // Add visible component Designator/Name/Value rectangles to each part's visual box
    for (const a of attrs) {
      const parentId = typeof a.getState_ParentPrimitiveId === 'function' ? a.getState_ParentPrimitiveId() : null;
      if (!parentId || !partInfo.has(parentId)) continue;
      const key = String(a.getState_Key() || '');
      const rawVal = String(a.getState_Value() || '');
      const vis = typeof a.getState_ValueVisible === 'function' ? Boolean(a.getState_ValueVisible()) : false;
      if (!vis || (key !== 'Designator' && key !== 'Name' && key !== 'Value')) continue;
      const ax = Number(a.getState_X());
      const ay = Number(a.getState_Y());
      if (!Number.isFinite(ax) || !Number.isFinite(ay)) continue;
      const info = partInfo.get(parentId);
      const m = rawVal.match(/^=\{(.+)\}$/);
      const resolved = m ? String(info.kv[m[1]] || rawVal) : rawVal;
      if (!resolved) continue;
      const tw = measureTextWidth(resolved, false);
      expandPt(info.box, ax, ay);
      expandPt(info.box, ax + tw, ay + 9);
    }

    // Map wires -> connected wire components -> owning parts, flags, and NetLabels
    const rawWires = (await eda.sch_PrimitiveWire.getAll()) || [];
    const wireObjs = rawWires.map((w) => ({
      id: w.getState_PrimitiveId(),
      pts: extractLinePts(w.getState_Line()),
    }));

    const visitedWire = new Set();
    const ptTouch = (a, b, tol = 3.5) => Math.hypot(a[0] - b[0], a[1] - b[1]) <= tol;

    for (let i = 0; i < wireObjs.length; i += 1) {
      if (visitedWire.has(i) || wireObjs[i].pts.length === 0) continue;
      const queue = [i];
      visitedWire.add(i);
      const compPts = [];
      while (queue.length > 0) {
        const cur = queue.shift();
        const pts = wireObjs[cur].pts;
        for (const pt of pts) compPts.push(pt);
        for (let j = 0; j < wireObjs.length; j += 1) {
          if (visitedWire.has(j)) continue;
          const otherPts = wireObjs[j].pts;
          let linked = false;
          for (const p1 of pts) {
            for (const p2 of otherPts) {
              if (ptTouch(p1, p2, 3.0)) {
                linked = true;
                break;
              }
            }
            if (linked) break;
          }
          if (linked) {
            visitedWire.add(j);
            queue.push(j);
          }
        }
      }

      const ownerPartIds = new Set();
      for (const pin of allPins) {
        if (compPts.some((pt) => ptTouch(pt, [pin.x, pin.y], 3.0))) {
          ownerPartIds.add(pin.partId);
        }
      }
      if (ownerPartIds.size === 0) continue;

      const compBox = emptyBox();
      for (const pt of compPts) expandPt(compBox, pt[0], pt[1], 1, 1);

      const compNets = new Set();
      for (const fl of flagList) {
        if (compPts.some((pt) => ptTouch(pt, [fl.x, fl.y], 3.5))) {
          compNets.add(fl.net);
          expandPt(compBox, fl.box.minX, fl.box.minY);
          expandPt(compBox, fl.box.maxX, fl.box.maxY);
        }
      }
      const lblTol = Math.max(7, Number(DRAFTING.netLabelAnchorGap ?? 4) + 3.5);
      for (const nl of standaloneLabels) {
        if (compPts.some((pt) => ptTouch(pt, [nl.x, nl.y], lblTol))) {
          compNets.add(nl.net);
          expandPt(compBox, nl.box.minX, nl.box.minY);
          expandPt(compBox, nl.box.maxX, nl.box.maxY);
        }
      }

      for (const pid of ownerPartIds) {
        const info = partInfo.get(pid);
        info.box = unionBox(info.box, compBox);
        for (const n of compNets) {
          info.nets.add(n);
          if (isPowerRail(n)) info.powerNets.add(n.toUpperCase());
        }
      }
    }

    const clusters = [];

    if (Array.isArray(explicitGroups) && explicitGroups.length > 0) {
      const desToPid = new Map();
      for (const [pid, info] of partInfo.entries()) {
        desToPid.set(info.designator, pid);
      }
      for (const grp of explicitGroups) {
        const memParts = (grp.designators || [])
          .map((d) => desToPid.get(d))
          .filter((pid) => Boolean(pid));
        if (memParts.length === 0) continue;
        clusters.push({
          fgIds: new Set(),
          partIds: memParts,
          signalNets: new Set(),
          explicitTitle: grp.title || '',
          targetBox: grp.targetBox || null,
        });
      }
      for (const cl of clusters) {
        let b = emptyBox();
        for (const pid of cl.partIds) b = unionBox(b, partInfo.get(pid).box);
        cl.rawBox = b;
        cl.designators = cl.partIds.map((pid) => partInfo.get(pid).designator).sort();
      }
      return { clusters, partInfo };
    }

    // Seed clusters from JLCEDA's native topological getFunctionGroups
    // Hub-MCU guard: never let a high-pin-count MCU (>=14 pins, e.g. ESP32/STM32/RP2040)
    // swallow unrelated peripheral sub-circuits across long-distance NetLabels.
    const fgRes = await eda.sch_SourceDocument.getFunctionGroups(identity);
    const rawGroups = (fgRes && fgRes.ok && Array.isArray(fgRes.value)) ? fgRes.value : [];
    const assignedParts = new Set();

    for (const g of rawGroups) {
      const memParts = (g.members || []).filter((id) => partInfo.has(id) && !assignedParts.has(id));
      if (memParts.length === 0) continue;
      const hasHubMcu = memParts.some((id) => {
        const p = partInfo.get(id);
        return p && p.pinCount >= 14 && /^U\d+$/i.test(p.designator);
      });
      if (hasHubMcu && memParts.length > 6) {
        // Split into spatial/physical sub-clusters around the MCU instead of one giant sheet-wide box
        for (const id of memParts) {
          assignedParts.add(id);
          clusters.push({ fgIds: new Set(), partIds: [id], signalNets: new Set() });
        }
        continue;
      }
      for (const id of memParts) assignedParts.add(id);
      clusters.push({
        fgIds: new Set([g.groupId]),
        partIds: memParts,
        signalNets: new Set(g.nets || []),
      });
    }
    for (const pid of partInfo.keys()) {
      if (!assignedParts.has(pid)) {
        clusters.push({ fgIds: new Set(), partIds: [pid], signalNets: new Set() });
      }
    }

    function clusterBox(cl) {
      let b = emptyBox();
      for (const pid of cl.partIds) b = unionBox(b, partInfo.get(pid).box);
      return b;
    }

    function clusterPowerNets(cl) {
      const s = new Set();
      for (const pid of cl.partIds) {
        for (const n of partInfo.get(pid).powerNets) s.add(n);
      }
      return s;
    }

    function sharesPower(a, b) {
      const pa = clusterPowerNets(a);
      const pb = clusterPowerNets(b);
      for (const n of pa) if (pb.has(n)) return true;
      return false;
    }

    function mergeSafe(idxA, idxB) {
      const mergedBox = unionBox(clusterBox(clusters[idxA]), clusterBox(clusters[idxB]));
      for (let k = 0; k < clusters.length; k += 1) {
        if (k === idxA || k === idxB) continue;
        if (boxesOverlap(mergedBox, clusterBox(clusters[k]), 2)) return false;
      }
      return true;
    }

    function doMerge(idxTarget, idxSrc) {
      const tgt = clusters[idxTarget];
      const src = clusters[idxSrc];
      for (const id of src.fgIds) tgt.fgIds.add(id);
      for (const pid of src.partIds) tgt.partIds.push(pid);
      for (const n of src.signalNets) tgt.signalNets.add(n);
      clusters.splice(idxSrc, 1);
    }

    // Pass A: Merge adjacent non-capacitor singleton power/interface components sharing a power rail
    // (e.g., J2 battery connector + SW1 power switch both on VBAT)
    let mergedAny = true;
    while (mergedAny) {
      mergedAny = false;
      let bestPair = null;
      for (let i = 0; i < clusters.length; i += 1) {
        if (clusters[i].partIds.length !== 1) continue;
        const pA = partInfo.get(clusters[i].partIds[0]);
        if (/^C\d+$/i.test(pA.designator)) continue;
        for (let j = i + 1; j < clusters.length; j += 1) {
          if (clusters[j].partIds.length !== 1) continue;
          const pB = partInfo.get(clusters[j].partIds[0]);
          if (/^C\d+$/i.test(pB.designator)) continue;
          if (!sharesPower(clusters[i], clusters[j])) continue;
          const dist = boxGap(clusterBox(clusters[i]), clusterBox(clusters[j]));
          if (dist > 220) continue;
          if (!mergeSafe(i, j)) continue;
          if (!bestPair || dist < bestPair.dist) bestPair = { i, j, dist };
        }
      }
      if (bestPair) {
        doMerge(bestPair.i, bestPair.j);
        mergedAny = true;
      }
    }

    // Pass B: Merge standalone decoupling caps / passives (C*, R*, L*, FB*) into their nearest
    // power-rail-compatible module, strictly rejecting any merge that would overlap another module.
    mergedAny = true;
    while (mergedAny) {
      mergedAny = false;
      for (let i = 0; i < clusters.length; i += 1) {
        if (clusters[i].partIds.length !== 1) continue;
        const pSolo = partInfo.get(clusters[i].partIds[0]);
        if (!/^(C|R|L|FB)\d+$/i.test(pSolo.designator)) continue;
        const soloBox = clusterBox(clusters[i]);
        let bestIdx = -1;
        let bestScore = Infinity;
        for (let j = 0; j < clusters.length; j += 1) {
          if (i === j) continue;
          if (!sharesPower(clusters[i], clusters[j])) continue;
          const targetBox = clusterBox(clusters[j]);
          const dist = boxGap(soloBox, targetBox);
          if (dist > 240) continue;
          if (!mergeSafe(i, j)) continue;
          const mergedBox = unionBox(soloBox, targetBox);
          const waste = boxArea(mergedBox) - boxArea(targetBox) - boxArea(soloBox);
          const score = dist + waste * 0.002;
          if (score < bestScore) {
            bestScore = score;
            bestIdx = j;
          }
        }
        if (bestIdx >= 0) {
          doMerge(bestIdx, i);
          mergedAny = true;
          break;
        }
      }
    }

    // Pass C: Merge adjacent small power/interface sub-clusters (<= 2 parts, no active IC U*)
    // sharing a non-GND power rail (e.g., {J2, C2} + {SW1} both on VBAT -> Battery Interface & Power Switch)
    mergedAny = true;
    while (mergedAny) {
      mergedAny = false;
      let bestPair = null;
      const isPowerInterfaceCluster = (cl) =>
        cl.partIds.length <= 2 &&
        cl.partIds.every((pid) => !/^U\d+$/i.test(partInfo.get(pid).designator));
      for (let i = 0; i < clusters.length; i += 1) {
        if (!isPowerInterfaceCluster(clusters[i])) continue;
        for (let j = i + 1; j < clusters.length; j += 1) {
          if (!isPowerInterfaceCluster(clusters[j])) continue;
          if (!sharesPower(clusters[i], clusters[j])) continue;
          const dist = boxGap(clusterBox(clusters[i]), clusterBox(clusters[j]));
          if (dist > 180) continue;
          if (!mergeSafe(i, j)) continue;
          if (!bestPair || dist < bestPair.dist) bestPair = { i, j, dist };
        }
      }
      if (bestPair) {
        doMerge(bestPair.i, bestPair.j);
        mergedAny = true;
      }
    }

    for (const cl of clusters) {
      cl.rawBox = clusterBox(cl);
      cl.designators = cl.partIds.map((pid) => partInfo.get(pid).designator).sort();
    }

    return { clusters, partInfo };
  }

  let { clusters, partInfo } = await collectSnapshotAndClusters();
  if (clusters.length < 2) {
    return { drawn: 0, skippedIdempotent: false, modules: [] };
  }

  function inferModuleBaseName(cl) {
    const parts = cl.partIds.map((pid) => partInfo.get(pid));
    const textBlob = parts
      .map((p) => `${p.designator} ${p.mfg} ${Object.values(p.kv || {}).join(' ')}`)
      .join(' ')
      .toUpperCase();
    const netBlob = Array.from(
      new Set([
        ...Array.from(cl.signalNets),
        ...parts.flatMap((p) => Array.from(p.nets)),
      ])
    )
      .join(' ')
      .toUpperCase();
    const combined = `${textBlob} ${netBlob}`;

    if (/TYPE[-_\s]?C|USB[-_\s]?C|\bCC1\b.*\bCC2\b|\bUSB\b/.test(combined)) {
      return 'USB-C 电源输入';
    }
    if (/TP4056|BQ24|MCP738|IP5306|CHRG.*STDBY|TP_CHRG/.test(combined)) {
      const m = combined.match(/\b(TP4056|BQ24\w+|MCP738\d+|IP5306)\b/);
      return m ? `${m[1]} 锂电池充电电路` : '锂电池充电电路';
    }
    if (/(TLC555|NE555|LM555|\b555\b|N555_)/.test(combined)) {
      return /LED/.test(combined) ? '555 呼吸灯振荡与驱动电路' : '555 定时振荡电路';
    }
    if (/\bESP32\b|\bSTM32\b|\bRP2040\b/.test(combined)) {
      const m = combined.match(/\b(ESP32|STM32\w*|RP2040)\b/);
      return `${m[1]} 主控最小系统`;
    }
    const hasSwitch = parts.some((p) => /^SW\d+/i.test(p.designator) || /MSK12|SWITCH/.test(p.mfg.toUpperCase()));
    const hasBatHdr = parts.some((p) => /^J\d+/i.test(p.designator)) && /\bVBAT\b|\bBATT\b|B2B-PH|PH2/.test(combined);
    if (hasBatHdr && hasSwitch) return '电池接口与电源开关';
    if (hasBatHdr) return '锂电池接口电路';
    if (hasSwitch) return '电源开关电路';
    if (/\bOLED\b|SSD1306|SH1106|BME280/.test(combined)) return 'I2C 外设接口';
    if (/\bI2C\b|SDA.*SCL|SCL.*SDA/.test(combined)) return 'I2C 总线上拉电路';
    if (/\bSPI\b|MOSI.*MISO|SCK.*MOSI/.test(combined)) return 'SPI 外设接口';
    if (/\bI2S\b|BCLK.*LRC|MAX98357/.test(combined)) return 'I2S 音频接口';
    if (/ENC_A|ENC_B|EC11/.test(combined)) return '旋转编码器接口';
    if (/ADC|DIVIDER|VBAT_SENSE/.test(combined)) return '电池电压采样电路';
    if (/AMS1117|ME6211|RT9013|LDO|BUCK|DCDC/.test(combined)) return '电源稳压电路';
    if (parts.some((p) => /^LED\d+/i.test(p.designator))) return '状态指示灯电路';
    return '功能电路模块';
  }

  // Sort clusters in textbook reading order: top-to-bottom horizontal rows, left-to-right within each row
  const hasExplicitTargetBoxes = clusters.every((cl) => cl.targetBox && Number.isFinite(cl.targetBox.minX));
  if (hasExplicitTargetBoxes) {
    clusters.sort((a, b) => {
      if (Math.abs(b.targetBox.maxY - a.targetBox.maxY) > 20) return b.targetBox.maxY - a.targetBox.maxY;
      return a.targetBox.minX - b.targetBox.minX;
    });
  } else {
    const maxTopY = Math.max(...clusters.map((c) => c.rawBox.maxY));
    clusters.sort((a, b) => {
      const rowA = Math.floor((maxTopY - a.rawBox.maxY + 40) / 200);
      const rowB = Math.floor((maxTopY - b.rawBox.maxY + 40) / 200);
      if (rowA !== rowB) return rowA - rowB;
      return a.rawBox.minX - b.rawBox.minX;
    });
  }

  // Compute padded frame boxes (honoring packer targetBox when supplied while guaranteeing full enclosure of real primitives)
  const frames = clusters.map((cl, idx) => {
    const natural = {
      minX: snapGrid(cl.rawBox.minX - padX),
      minY: snapGrid(cl.rawBox.minY - padY),
      maxX: snapGrid(cl.rawBox.maxX + padX),
      maxY: snapGrid(cl.rawBox.maxY + padY),
    };
    const box = cl.targetBox
      ? {
          minX: Math.min(snapGrid(cl.targetBox.minX), snapGrid(cl.rawBox.minX - 8)),
          minY: Math.min(snapGrid(cl.targetBox.minY), snapGrid(cl.rawBox.minY - 8)),
          maxX: Math.max(snapGrid(cl.targetBox.maxX), snapGrid(cl.rawBox.maxX + 8)),
          maxY: Math.max(snapGrid(cl.targetBox.maxY), snapGrid(cl.rawBox.maxY + 8)),
        }
      : natural;
    return {
      idx,
      cl,
      title: `${idx + 1}. ${cl.explicitTitle || inferModuleBaseName(cl)}`,
      box,
    };
  });

  if (!hasExplicitTargetBoxes) {

  // Aesthetic grid alignment 1: align top edges (and optionally bottom edges when level) of frames in the same horizontal row
  const topMaxY = Math.max(...frames.map((f) => f.box.maxY));
  const topRowFrames = frames.filter((f) => topMaxY - f.box.maxY <= 45);
  for (const f of topRowFrames) {
    f.box.maxY = topMaxY;
  }
  const lowerFrames = frames.filter((f) => !topRowFrames.includes(f));
  if (DRAFTING.alignRowHeights && topRowFrames.length >= 2) {
    const shortTopFrames = topRowFrames.filter((f) => {
      const h = f.box.maxY - f.box.minY;
      return h <= 360;
    });
    if (shortTopFrames.length >= 2) {
      const sharedBotY = Math.min(...shortTopFrames.map((f) => f.box.minY));
      const maxSpread = Math.max(...shortTopFrames.map((f) => f.box.minY)) - sharedBotY;
      const needTitleGap = titleFontSize + titleOffsetY + 12;
      const clearOfLower = lowerFrames.every(
        (lf) =>
          Math.min(lf.box.maxX, Math.max(...shortTopFrames.map((sf) => sf.box.maxX))) <=
            Math.max(lf.box.minX, Math.min(...shortTopFrames.map((sf) => sf.box.minX))) ||
          sharedBotY >= lf.box.maxY + needTitleGap
      );
      if (maxSpread <= 80 && clearOfLower) {
        for (const f of shortTopFrames) {
          f.box.minY = sharedBotY;
        }
      }
    }
  }
  if (DRAFTING.alignRowHeights && lowerFrames.length >= 2) {
    const lowTopY = Math.max(...lowerFrames.map((f) => f.box.maxY));
    const lowBotY = Math.min(...lowerFrames.map((f) => f.box.minY));
    if (lowTopY - Math.min(...lowerFrames.map((f) => f.box.maxY)) <= 50) {
      for (const f of lowerFrames) f.box.maxY = lowTopY;
    }
    if (Math.max(...lowerFrames.map((f) => f.box.minY)) - lowBotY <= 60) {
      for (const f of lowerFrames) f.box.minY = lowBotY;
    }
  }

  // Aesthetic grid alignment 2: align left & right edges of vertically stacked frames (including wide bottom rows spanning multiple columns)
  for (let i = 0; i < frames.length; i += 1) {
    for (let j = i + 1; j < frames.length; j += 1) {
      const a = frames[i].box;
      const b = frames[j].box;
      const vertSep = a.minY > b.maxY + 5 || b.minY > a.maxY + 5;
      const horizOverlap = Math.min(a.maxX, b.maxX) - Math.max(a.minX, b.minX) > 80;
      if (!vertSep || !horizOverlap) continue;
      if (Math.abs(a.minX - b.minX) <= 50) {
        const sharedMinX = Math.min(a.minX, b.minX);
        a.minX = sharedMinX;
        b.minX = sharedMinX;
      }
      if (Math.abs(a.maxX - b.maxX) <= 80) {
        const sharedMaxX = Math.max(a.maxX, b.maxX);
        a.maxX = sharedMaxX;
        b.maxX = sharedMaxX;
      }
    }
  }

  // Enforce clean pairwise gutters so dashed frames NEVER touch or cross each other
  for (let i = 0; i < frames.length; i += 1) {
    for (let j = i + 1; j < frames.length; j += 1) {
      const a = frames[i];
      const b = frames[j];
      // Horizontal neighbors
      const vOverlap = Math.min(a.box.maxY, b.box.maxY) - Math.max(a.box.minY, b.box.minY) > -minGutter;
      if (vOverlap && a.cl.rawBox.maxX <= b.cl.rawBox.minX + 5) {
        const curGap = b.box.minX - a.box.maxX;
        if (curGap < minGutter) {
          const mid = snapGrid((a.cl.rawBox.maxX + b.cl.rawBox.minX) / 2);
          const halfG = Math.ceil(minGutter / 2 / 5) * 5;
          a.box.maxX = Math.max(snapGrid(a.cl.rawBox.maxX + 4), mid - halfG);
          b.box.minX = Math.min(snapGrid(b.cl.rawBox.minX - 4), mid + halfG);
          if (b.box.minX <= a.box.maxX + 4) {
            a.box.maxX = mid - 2;
            b.box.minX = mid + 2;
          }
        }
      }
      // Vertical neighbors (upper frame `topF`, lower frame `botF`)
      const hOverlap = Math.min(a.box.maxX, b.box.maxX) - Math.max(a.box.minX, b.box.minX) > -minGutter;
      if (hOverlap) {
        const [topF, botF] = a.cl.rawBox.minY >= b.cl.rawBox.maxY ? [a, b] : (b.cl.rawBox.minY >= a.cl.rawBox.maxY ? [b, a] : [null, null]);
        if (topF && botF) {
          const needVertGap = titleFontSize + titleOffsetY + 10;
          const curGap = topF.box.minY - botF.box.maxY;
          if (curGap < needVertGap) {
            const avail = topF.cl.rawBox.minY - botF.cl.rawBox.maxY;
            if (avail > needVertGap + 8) {
              botF.box.maxY = snapGrid(botF.cl.rawBox.maxY + 6);
              topF.box.minY = Math.max(snapGrid(topF.cl.rawBox.minY - 6), botF.box.maxY + needVertGap);
            }
          }
        }
      }
    }
  }

  // Equalize horizontal gutters between truly adjacent frames in the same visual row (never stretch across an intervening center column!)
  if (equalizeRowGutters && topRowFrames.length >= 2) {
    const rowSorted = [...topRowFrames].sort((a, b) => a.box.minX - b.box.minX);
    for (let i = 0; i + 1 < rowSorted.length; i += 1) {
      const leftF = rowSorted[i];
      const rightF = rowSorted[i + 1];
      const curGap = rightF.box.minX - leftF.box.maxX;
      // Skip if another frame (e.g., a central MCU column) sits between leftF and rightF, or gap is a full missing column
      const hasIntervening = frames.some(
        (other) =>
          other !== leftF &&
          other !== rightF &&
          other.box.minX < rightF.box.minX &&
          other.box.maxX > leftF.box.maxX
      );
      if (hasIntervening || curGap > 120) continue;
      if (curGap > targetGutter + 4) {
        // Distribute excess whitespace evenly into facing frame borders so adjacent gaps match targetGutter
        const extra = curGap - targetGutter;
        const growLeft = snapGrid(extra / 2);
        const growRight = snapGrid(extra - growLeft);
        leftF.box.maxX += growLeft;
        rightF.box.minX -= growRight;
      } else if (curGap < targetGutter) {
        const deficit = targetGutter - curGap;
        const leftSlack = Math.max(0, leftF.box.maxX - (leftF.cl.rawBox.maxX + 6));
        const rightSlack = Math.max(0, (rightF.cl.rawBox.minX - 6) - rightF.box.minX);
        const trimL = Math.min(leftSlack, snapGrid(deficit / 2));
        const trimR = Math.min(rightSlack, snapGrid(deficit - trimL));
        leftF.box.maxX -= trimL;
        rightF.box.minX += trimR;
      }
    }
  }

  // Keep inside standard A4 inner borders cleanly (left >= 25, right <= 1148, crisp clearance above A4 title block y=190)
  for (const f of frames) {
    if (f.cl.rawBox.minX >= 30) f.box.minX = Math.max(25, f.box.minX);
    if (f.cl.rawBox.maxX <= 1148) f.box.maxX = Math.min(1148, f.box.maxX);
    if (f.cl.rawBox.minY >= titleBlockClearanceY - 5 && f.box.maxX > 460) {
      f.box.minY = Math.max(titleBlockClearanceY, f.box.minY);
    }
  }
  // Re-sync left & right edges of stacked frames in the same column after gutter & A4 clamp
  for (let i = 0; i < frames.length; i += 1) {
    for (let j = i + 1; j < frames.length; j += 1) {
      const a = frames[i].box;
      const b = frames[j].box;
      const vertSep = a.minY > b.maxY + 5 || b.minY > a.maxY + 5;
      const horizOverlap = Math.min(a.maxX, b.maxX) - Math.max(a.minX, b.minX) > 100;
      if (!vertSep || !horizOverlap) continue;
      if (Math.abs(a.maxX - b.maxX) <= 80) {
        const sharedMaxX = Math.max(a.maxX, b.maxX);
        a.maxX = sharedMaxX;
        b.maxX = sharedMaxX;
      }
      if (Math.abs(a.minX - b.minX) <= 35) {
        const sharedMinX = Math.min(a.minX, b.minX);
        const safeLeft = frames.every((other, k) => {
          if (k === i || k === j) return true;
          const vHit =
            (Math.min(other.box.maxY, a.maxY) - Math.max(other.box.minY, a.minY) > -minGutter) ||
            (Math.min(other.box.maxY, b.maxY) - Math.max(other.box.minY, b.minY) > -minGutter);
          return !vHit || other.box.maxX + minGutter <= sharedMinX || other.box.minX >= Math.max(a.maxX, b.maxX);
        });
        if (safeLeft) {
          a.minX = sharedMinX;
          b.minX = sharedMinX;
        }
      }
    }
  }
  } // end if (!hasExplicitTargetBoxes)

  // Universal Hard Boundary & Non-Overlap Guard (applies to BOTH auto-framed and explicit targetBox layouts!):
  // 1. Clamp strictly inside A4 inner drawing border (X: 25..1138, >=12u clear of red A4 border at X=1150) & clear of title block (Y >= 205)
  const a4SafeMinX = 25;
  const a4SafeMaxX = 1138;
  for (const f of frames) {
    f.box.minX = Math.max(a4SafeMinX, f.box.minX);
    f.box.maxX = Math.min(a4SafeMaxX, f.box.maxX);
    if (f.box.maxX > 460 && f.cl.rawBox.minY >= titleBlockClearanceY - 15) {
      f.box.minY = Math.max(titleBlockClearanceY, f.box.minY);
    }
  }
  // 2. Guarantee ZERO horizontal overlap or touching between any two frames sharing a vertical band
  const sortedByX = [...frames].sort((a, b) => a.box.minX - b.box.minX);
  for (let i = 0; i < sortedByX.length; i += 1) {
    for (let j = i + 1; j < sortedByX.length; j += 1) {
      const leftF = sortedByX[i];
      const rightF = sortedByX[j];
      const vOverlap = Math.min(leftF.box.maxY, rightF.box.maxY) - Math.max(leftF.box.minY, rightF.box.minY);
      if (vOverlap <= 0) continue;
      const curGap = rightF.box.minX - leftF.box.maxX;
      if (curGap < minGutter) {
        // First pull any overshoot back toward planned targetBox boundaries if available
        if (leftF.cl.targetBox && leftF.box.maxX > leftF.cl.targetBox.maxX) {
          leftF.box.maxX = Math.max(leftF.cl.targetBox.maxX, Math.min(leftF.box.maxX, rightF.box.minX - minGutter));
        }
        if (rightF.cl.targetBox && rightF.box.minX < rightF.cl.targetBox.minX) {
          rightF.box.minX = Math.min(rightF.cl.targetBox.minX, Math.max(rightF.box.minX, leftF.box.maxX + minGutter));
        }
        const gapAfter = rightF.box.minX - leftF.box.maxX;
        if (gapAfter < minGutter) {
          const mid = snapGrid((leftF.box.maxX + rightF.box.minX) / 2);
          const halfG = Math.ceil(minGutter / 2 / 5) * 5;
          leftF.box.maxX = Math.min(leftF.box.maxX, mid - halfG);
          rightF.box.minX = Math.max(rightF.box.minX, mid + halfG);
        }
      }
    }
  }

  const targetSpecs = frames.map((f) => ({
    title: f.title,
    designators: f.cl.designators,
    topLeftX: f.box.minX,
    topLeftY: f.box.maxY,
    width: Math.max(40, f.box.maxX - f.box.minX),
    height: Math.max(40, f.box.maxY - f.box.minY),
    titleX: f.box.minX + 4,
    titleY: f.box.maxY + titleOffsetY,
  }));

  // Idempotency check against existing PinSync-managed frames & titles
  const normColor = (c) => String(c || '').trim().toLowerCase();
  const existingRects = (await eda.sch_PrimitiveRectangle.getAll()) || [];
  const existingTexts = (await eda.sch_PrimitiveText.getAll()) || [];

  const managedRects = existingRects.filter((r) => {
    const lt = typeof r.getState_LineType === 'function' ? Number(r.getState_LineType()) : -1;
    const col = typeof r.getState_Color === 'function' ? normColor(r.getState_Color()) : '';
    const fill = typeof r.getState_FillColor === 'function' ? normColor(r.getState_FillColor()) : '';
    return lt === frameLineType && col === normColor(frameColor) && (fill === normColor(frameFillColor) || fill === '' || fill === 'none');
  });

  const managedTexts = existingTexts.filter((t) => {
    const col = typeof t.getState_TextColor === 'function' ? normColor(t.getState_TextColor()) : '';
    const fs = typeof t.getState_FontSize === 'function' ? Number(t.getState_FontSize()) : -1;
    const bold = typeof t.getState_Bold === 'function' ? Boolean(t.getState_Bold()) : false;
    return col === normColor(titleColor) && Math.abs(fs - titleFontSize) < 0.5 && bold === titleBold;
  });

  const alreadyMatches =
    managedRects.length === targetSpecs.length &&
    managedTexts.length === targetSpecs.length &&
    targetSpecs.every((s) =>
      managedRects.some(
        (r) =>
          Math.abs(Number(r.getState_TopLeftX()) - s.topLeftX) <= 1.5 &&
          Math.abs(Number(r.getState_TopLeftY()) - s.topLeftY) <= 1.5 &&
          Math.abs(Number(r.getState_Width()) - s.width) <= 1.5 &&
          Math.abs(Number(r.getState_Height()) - s.height) <= 1.5
      ) &&
      managedTexts.some(
        (t) =>
          String(t.getState_Content() || '') === s.title &&
          Math.abs(Number(t.getState_X()) - s.titleX) <= 1.5 &&
          Math.abs(Number(t.getState_Y()) - s.titleY) <= 1.5
      )
    );

  if (alreadyMatches) {
    return {
      drawn: 0,
      skippedIdempotent: true,
      modules: targetSpecs,
    };
  }

  // Delete outdated PinSync-managed frames & titles, then draw fresh crisp dashed frames + bold headings
  if (managedRects.length > 0) {
    await eda.sch_PrimitiveRectangle.delete(managedRects.map((r) => r.getState_PrimitiveId()));
  }
  if (managedTexts.length > 0) {
    await eda.sch_PrimitiveText.delete(managedTexts.map((t) => t.getState_PrimitiveId()));
  }

  let drawn = 0;
  for (const s of targetSpecs) {
    await eda.sch_PrimitiveRectangle.create(
      s.topLeftX,
      s.topLeftY,
      s.width,
      s.height,
      frameCornerRadius,
      0,
      frameColor,
      frameFillColor,
      frameLineWidth,
      frameLineType,
      null,
      null
    );
    await eda.sch_PrimitiveText.create(
      s.titleX,
      s.titleY,
      s.title,
      0,
      titleColor,
      null,
      titleFontSize,
      titleBold,
      false,
      false,
      3
    );
    drawn += 1;
  }

  return {
    drawn,
    skippedIdempotent: false,
    modules: targetSpecs,
  };
}
"""


def generate_tidy_lceda_script(
    *,
    drafting_params: dict[str, Any] | None = None,
    page_name: str | None = None,
) -> str:
    """Return a runnable JLCEDA Pro v4.1.148 Source API script enforcing drafting_standards.yaml."""
    drafting = get_drafting_params(overrides=drafting_params)
    drafting_json = json.dumps(drafting, ensure_ascii=False, indent=2)
    target_page_json = json.dumps(page_name or "", ensure_ascii=False)
    header = (
        "// Auto-generated by PinSync-EDA Schematic Anti-Overlap Optimizer (`pinsync tidy`)\n"
        "// Enforces rules/drafting_standards.yaml (dynamically injected) on any existing JLCEDA Pro schematic.\n\n"
        f"const DRAFTING = {drafting_json};\n"
        f"const TARGET_PAGE = {target_page_json};\n\n"
    )
    body = r"""const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
if (!projInfo) throw new Error('No active project open in JLCEDA Pro');
const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
if (!schs || !schs.length || !schs[0].page || !schs[0].page.length) {
  throw new Error('No schematic page found in active project');
}
const allPages = [];
for (const s of schs) {
  for (const p of (s.page || [])) {
    allPages.push({ sch: s, page: p });
  }
}
let chosenEntry = allPages[0];
if (TARGET_PAGE && String(TARGET_PAGE).toLowerCase() !== 'all') {
  const needle = String(TARGET_PAGE).trim().toLowerCase();
  chosenEntry =
    allPages.find(e => String(e.page.name || '').trim().toLowerCase() === needle) ||
    allPages.find(e => String(e.page.name || '').trim().toLowerCase().includes(needle));
  if (!chosenEntry) {
    throw new Error(`Schematic page '${TARGET_PAGE}' not found. Available: ${allPages.map(e => e.page.name).join(', ')}`);
  }
}
const sch = chosenEntry.sch;
const page = chosenEntry.page;
const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
if (tabId) {
  await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
}
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });

const identity = {
  projectId: projInfo.uuid,
  schematicName: sch.name,
  pageName: page.name,
};

function snap5(v) {
  return Math.round(Number(v) / DRAFTING.fineGridStep) * DRAFTING.fineGridStep;
}

function estimateLabelWidth(net) {
  const len = String(net || '').length;
  return Math.max(
    DRAFTING.minLeftStubLength,
    Math.ceil((len * DRAFTING.charWidthUnits + DRAFTING.paddingUnits) / DRAFTING.gridStep) * DRAFTING.gridStep
  );
}

function parseLinePts(line) {
  const pts = [];
  if (!Array.isArray(line)) return pts;
  if (line.length > 0 && Array.isArray(line[0])) {
    for (const seg of line) {
      if (Array.isArray(seg) && seg.length >= 2) pts.push([Number(seg[0]), Number(seg[1])]);
    }
  } else {
    for (let i = 0; i + 1 < line.length; i += 2) {
      pts.push([Number(line[i]), Number(line[i + 1])]);
    }
  }
  return pts;
}

function samePt(a, b, tol = 2.5) {
  return Math.hypot(a[0] - b[0], a[1] - b[1]) <= tol;
}

function rectIntersects(a, b) {
  return !(a.maxX < b.minX || a.minX > b.maxX || a.maxY < b.minY || a.minY > b.maxY);
}

async function exportPngB64(name) {
  try {
    const blob = await Promise.race([
      eda.sch_ManufactureData.getPngFile(name, 1),
      new Promise((resolve) => setTimeout(() => resolve(null), 20000)),
    ]);
    if (!blob) return '';
    return await new Promise((resolve) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
      reader.readAsDataURL(blob);
    });
  } catch (e) {
    return '';
  }
}

const beforeDrc = await eda.sch_Drc.check(true, false, true);
const beforePngB64 = await exportPngB64('pinsync_tidy_before');

// 1. Collect all component pins and padded body bounding boxes
const parts = (await eda.sch_PrimitiveComponent.getAll('part')) || [];
const allPins = [];
const compBoxes = [];
for (const p of parts) {
  const pid = p.getState_PrimitiveId();
  const des = p.getState_Designator();
  const gRes = await eda.sch_SourcePin.getGeometry({ ...identity, primitiveId: pid });
  if (!gRes.ok || !Array.isArray(gRes.value)) continue;
  let boxAdded = false;
  for (const pin of gRes.value) {
    allPins.push({ ...pin, designator: des, compId: pid });
    if (!boxAdded && pin.bodyBBox) {
      compBoxes.push({
        designator: des,
        minX: pin.bodyBBox.minX - 4,
        minY: pin.bodyBBox.minY - 8,
        maxX: pin.bodyBBox.maxX + 4,
        maxY: pin.bodyBBox.maxY + 8,
      });
      boxAdded = true;
    }
  }
}

// 2. Collect all Power/Ground flags and explicit NetLabels
const flags = (await eda.sch_PrimitiveComponent.getAll('netflag')) || [];
const flagPts = flags.map(f => ({
  id: f.getState_PrimitiveId(),
  x: Number(f.getState_X()),
  y: Number(f.getState_Y()),
  net: String(f.getState_Net() || ''),
  rotation: typeof f.getState_Rotation === 'function' ? Number(f.getState_Rotation() || 0) : 0,
  subType: typeof f.getState_SubPartName === 'function' ? String(f.getState_SubPartName() || '') : '',
}));

// Snap any off-5-grid Power/Ground flags first so wire endpoints & flags meet cleanly (fixes NETOBJECTONGRID + SHOWDANDLING)
for (const f of flagPts) {
  const sx = snap5(f.x);
  const sy = snap5(f.y);
  if (Math.abs(sx - f.x) > 0.1 || Math.abs(sy - f.y) > 0.1) {
    const isGnd = /^(A|D|P)?GND\d*$|^VSS\d*$/i.test(f.net);
    const flagType = isGnd ? 'Ground' : 'Power';
    const rmF = await eda.sch_SourcePrimitiveComponent.removeNetFlag({ ...identity, primitiveId: f.id });
    if (rmF && rmF.ok) {
      const addF = await eda.sch_SourcePrimitiveComponent.addNetFlag({
        ...identity,
        type: flagType,
        net: f.net,
        x: sx,
        y: sy,
        rotation: f.rotation || 0,
        mirror: false,
      });
      if (addF && addF.ok) {
        f.x = sx;
        f.y = sy;
      }
    }
  }
}

const attrs = (await eda.sch_PrimitiveAttribute.getAll()) || [];
const netLabels = [];
for (const a of attrs) {
  const key = String(a.getState_Key() || '');
  const val = String(a.getState_Value() || '');
  const ax = Number(a.getState_X());
  const ay = Number(a.getState_Y());
  const align = typeof a.getState_AlignMode === 'function' ? Number(a.getState_AlignMode() || 3) : 3;
  if (key.toLowerCase() === 'name' && val && !val.startsWith('={') && Number.isFinite(ax) && Number.isFinite(ay)) {
    netLabels.push({ id: a.getState_PrimitiveId(), net: val, x: ax, y: ay, align });
  }
}

// 3. Collect all wires
const rawWires = (await eda.sch_PrimitiveWire.getAll()) || [];
const wires = rawWires.map(w => ({
  id: w.getState_PrimitiveId(),
  net: String(w.getState_Net() || ''),
  pts: parseLinePts(w.getState_Line()),
}));

function findPinAt(pt) {
  return allPins.find(p => samePt([p.x, p.y], pt, 2.5)) || null;
}

function findFlagAt(pt) {
  return flagPts.find(f => samePt([f.x, f.y], pt, 2.5)) || null;
}

function findLabelAt(pt, net) {
  return netLabels.find(l => samePt([l.x, l.y], pt, 4) && (!net || l.net === net)) || null;
}

// Track occupied label boxes, wire segments, pin leads, and flags so labels NEVER collide with wires or components
const occupiedBoxes = [...compBoxes];

function segBox(a, b, mx, my) {
  return {
    minX: Math.min(a[0], b[0]) - mx,
    minY: Math.min(a[1], b[1]) - my,
    maxX: Math.max(a[0], b[0]) + mx,
    maxY: Math.max(a[1], b[1]) + my,
  };
}

// Build live wire segment table (updated whenever a wire is re-routed)
const wireSegMap = new Map();
function setWireSegs(wireId, pts) {
  const segs = [];
  if (pts.length === 2) {
    segs.push([pts[0], pts[1]]);
  } else if (pts.length >= 3) {
    for (let i = 0; i + 1 < pts.length; i += 1) {
      const dx = Math.abs(pts[i][0] - pts[i + 1][0]);
      const dy = Math.abs(pts[i][1] - pts[i + 1][1]);
      if ((dx < 0.5 || dy < 0.5) && !samePt(pts[i], pts[i + 1], 0.5)) {
        segs.push([pts[i], pts[i + 1]]);
      }
    }
  }
  wireSegMap.set(wireId, segs);
}
for (const w of wires) {
  setWireSegs(w.id, w.pts);
}

// Power/Ground flag boxes so NetLabels never overlap Power/Ground symbols
const flagObsBoxes = flagPts.map(f => {
  const fw = Math.max(20, f.net.length * 6.5);
  return { minX: f.x - fw / 2, minY: f.y - 12, maxX: f.x + fw / 2, maxY: f.y + 16 };
});

const LEFT_ALIGN = DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.leftNetLabelAlignMode || 8) : 3;
const RIGHT_ALIGN = DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.rightNetLabelAlignMode || 2) : 3;
const LEFT_STUB = Number(DRAFTING.leftStubLength || 30);
const RIGHT_STUB = Number(DRAFTING.rightStubLength || 30);
const ANCHOR_GAP = DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.netLabelAnchorGap ?? 4) : 0;
const LABEL_MATCH_TOL = Math.max(6, ANCHOR_GAP + 3);

function textPosForTip(tipX, tipY, alignMode) {
  if (!DRAFTING.outwardNetLabelAlignment || ANCHOR_GAP <= 0) {
    return { textX: tipX, textY: tipY };
  }
  if (alignMode === 7 || alignMode === 8 || alignMode === 9) {
    return { textX: tipX - ANCHOR_GAP, textY: tipY };
  }
  if (alignMode === 1 || alignMode === 2 || alignMode === 3) {
    return { textX: tipX + ANCHOR_GAP, textY: tipY };
  }
  return { textX: tipX, textY: tipY };
}

function labelBox(tipX, tipY, net, alignMode = RIGHT_ALIGN) {
  const w = Math.max(22, String(net || '').length * 6.4 + 2);
  const { textX, textY } = textPosForTip(tipX, tipY, alignMode);
  if (alignMode === 7 || alignMode === 8 || alignMode === 9) {
    // Outward leftward (RIGHT_MIDDLE) shifted left by ANCHOR_GAP: text sits strictly left of gray dot
    return { minX: textX - w, minY: textY - 3.2, maxX: textX, maxY: textY + 3.2 };
  }
  if (alignMode === 2) {
    // Outward rightward (LEFT_MIDDLE) shifted right by ANCHOR_GAP: text sits strictly right of gray dot
    return { minX: textX, minY: textY - 3.2, maxX: textX + w, maxY: textY + 3.2 };
  }
  // Legacy LEFT_BOTTOM fallback
  return { minX: textX, minY: textY + 1.5, maxX: textX + w, maxY: textY + 7.5 };
}

function segsFromPolyline(pts) {
  const segs = [];
  for (let i = 0; i + 1 < pts.length; i += 1) {
    if (!samePt(pts[i], pts[i + 1], 0.5)) {
      segs.push([pts[i], pts[i + 1]]);
    }
  }
  return segs;
}

function countWireCrossings(candSegs, ignoreWireId, pin) {
  let penalty = 0;
  for (let si = 0; si < candSegs.length; si += 1) {
    const [a, b] = candSegs[si];
    const aVert = Math.abs(a[0] - b[0]) < 0.5;
    const ab = segBox(a, b, 0.5, 0.5);

    // 1. Check against all other wires on the sheet
    for (const [wid, segs] of wireSegMap.entries()) {
      if (ignoreWireId && wid === ignoreWireId) continue;
      for (const [c, d] of segs) {
        const cb = segBox(c, d, 0.5, 0.5);
        if (!rectIntersects(ab, cb)) continue;
        const cVert = Math.abs(c[0] - d[0]) < 0.5;
        if (aVert === cVert) {
          // Collinear overlap would short two nets — strictly forbidden
          penalty += 100;
        } else {
          // Orthogonal wire crossing — strongly avoided unless impossible
          penalty += 1;
        }
      }
    }

    // 2. Check against component bodies (skip own parent on the first segment leaving the pin)
    for (const box of compBoxes) {
      if (si === 0 && pin && box.designator === pin.designator) continue;
      if (rectIntersects(ab, box)) penalty += 50;
    }

    // 3. Check against other pins (prevents wire running through neighboring pins or NC marks)
    const pinHitBox = segBox(a, b, 2, 2);
    for (const p of allPins) {
      if (pin && p.compId === pin.compId && p.pinId === pin.pinId) continue;
      if (p.x >= pinHitBox.minX && p.x <= pinHitBox.maxX && p.y >= pinHitBox.minY && p.y <= pinHitBox.maxY) {
        penalty += 20;
      }
    }

    // 4. Never allow a wire segment to slice through an already-placed or existing NetLabel text box
    for (const occ of occupiedBoxes) {
      if (occ.designator) continue; // component boxes already checked in step 2
      if (rectIntersects(ab, occ)) penalty += 50;
    }
    for (const otherLbl of netLabels) {
      if (ignoreWireId && labelOwnerWire.get(otherLbl.id) === ignoreWireId) continue;
      const tipV = labelTipMap.get(otherLbl.id);
      const tx = tipV ? tipV[0] : otherLbl.x;
      const ty = tipV ? tipV[1] : otherLbl.y;
      const ob = labelBox(tx, ty, otherLbl.net, otherLbl.align || RIGHT_ALIGN);
      if (rectIntersects(ab, ob)) penalty += 50;
    }
  }
  return penalty;
}

function polylineLength(pts) {
  let total = 0;
  for (let i = 0; i + 1 < pts.length; i += 1) {
    total += Math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]);
  }
  return total;
}

function pickBestRoute(candidates, ignoreWireId, pin, net, preferredStubLen) {
  let best = null;
  for (const cand of candidates) {
    const b = labelBox(cand.lx, cand.ly, net, cand.align);
    if (b.minX < 30 || !boxFree(b, null, ignoreWireId)) continue;
    const segs = segsFromPolyline(cand.line);
    const crossings = DRAFTING.avoidWireCrossings ? countWireCrossings(segs, ignoreWireId, pin) : 0;
    if (crossings >= 50) continue; // never short collinear wires or slice through component bodies
    const bentRank = cand.isBent ? 1 : 0;
    const len = polylineLength(cand.line);
    const lenCost = cand.isBent ? len : Math.abs(len - preferredStubLen);
    if (
      !best ||
      crossings < best.crossings ||
      (crossings === best.crossings && bentRank < best.bentRank) ||
      (crossings === best.crossings && bentRank === best.bentRank && lenCost < best.lenCost)
    ) {
      best = { ...cand, crossings, bentRank, lenCost };
    }
  }
  return best;
}

function boxFree(box, ignoreDesignator, ignoreWireId) {
  for (const occ of occupiedBoxes) {
    if (ignoreDesignator && occ.designator === ignoreDesignator) continue;
    if (rectIntersects(box, occ)) return false;
  }
  for (const fb of flagObsBoxes) {
    if (rectIntersects(box, fb)) return false;
  }
  if (DRAFTING.forbidTextWireOverlap) {
    for (const [wid, segs] of wireSegMap.entries()) {
      if (ignoreWireId && wid === ignoreWireId) continue;
      for (const [a, b] of segs) {
        const isVert = Math.abs(a[0] - b[0]) < 0.5;
        // Vertical crossing wires get generous 3u X clearance; horizontal wires get 1.5u Y clearance (preserves 10-grid IC pin spacing)
        const sb = isVert ? segBox(a, b, 3, 1) : segBox(a, b, 1, 1.5);
        if (rectIntersects(box, sb)) return false;
      }
    }
  }
  return true;
}

// Chain unordered orthogonal segment pairs [[a,b], [b,c], ...] from JLCEDA getState_Line()
// into single continuous polylines so Source API preserves elbow connectivity with 0 DRC!
function chainSegmentPairs(segPairs) {
  const remaining = segPairs.map(s => [s[0], s[1]]);
  const chains = [];
  while (remaining.length > 0) {
    // Prefer starting from a degree-1 endpoint
    const deg = new Map();
    const keyOf = (p) => `${p[0]},${p[1]}`;
    for (const [a, b] of remaining) {
      deg.set(keyOf(a), (deg.get(keyOf(a)) || 0) + 1);
      deg.set(keyOf(b), (deg.get(keyOf(b)) || 0) + 1);
    }
    let startIdx = remaining.findIndex(([a, b]) => deg.get(keyOf(a)) === 1 || deg.get(keyOf(b)) === 1);
    if (startIdx < 0) startIdx = 0;
    const [firstA, firstB] = remaining.splice(startIdx, 1)[0];
    const chain = deg.get(keyOf(firstA)) === 1 ? [firstA, firstB] : [firstB, firstA];

    let extended = true;
    while (extended) {
      extended = false;
      const tail = chain[chain.length - 1];
      for (let i = 0; i < remaining.length; i++) {
        const [a, b] = remaining[i];
        if (samePt(tail, a, 0.5)) {
          chain.push(b);
          remaining.splice(i, 1);
          extended = true;
          break;
        }
        if (samePt(tail, b, 0.5)) {
          chain.push(a);
          remaining.splice(i, 1);
          extended = true;
          break;
        }
      }
    }
    chains.push(chain);
  }
  return chains;
}

let wiresCleaned = 0;
let stubsResized = 0;
let labelsEscaped = 0;
const handledLabelIds = new Set();
const desiredNetLabelAligns = [];

// Pre-index each NetLabel -> owning wireId & wire tip vertex so wire-crossing checks are order-independent
const labelOwnerWire = new Map();
const labelTipMap = new Map();
for (const w of wires) {
  for (const l of netLabels) {
    if (labelOwnerWire.has(l.id)) continue;
    let bestPt = null;
    let bestD = Infinity;
    for (const pt of w.pts) {
      const d = Math.hypot(pt[0] - l.x, pt[1] - l.y);
      if (d <= LABEL_MATCH_TOL && d < bestD) {
        bestD = d;
        bestPt = pt;
      }
    }
    if (bestPt) {
      labelOwnerWire.set(l.id, w.id);
      labelTipMap.set(l.id, bestPt);
    }
  }
}

function findLabelTipVertex(pts, lbl) {
  let best = null;
  let bestD = Infinity;
  for (let i = 0; i < pts.length; i += 1) {
    const d = Math.hypot(pts[i][0] - lbl.x, pts[i][1] - lbl.y);
    if (d <= LABEL_MATCH_TOL && d < bestD) {
      bestD = d;
      best = { pt: pts[i], idx: i };
    }
  }
  return best;
}

function inferOutwardAlign(pts, lbl) {
  if (!DRAFTING.outwardNetLabelAlignment) return 3;
  const hit = findLabelTipVertex(pts, lbl);
  if (hit) {
    const i = hit.idx;
    const tip = hit.pt;
    const neighbor = i > 0 ? pts[i - 1] : (i + 1 < pts.length ? pts[i + 1] : null);
    if (neighbor) {
      if (neighbor[0] > tip[0] + 1) return LEFT_ALIGN;  // wire enters from right -> grow leftward
      if (neighbor[0] < tip[0] - 1) return RIGHT_ALIGN; // wire enters from left  -> grow rightward
    }
  }
  return RIGHT_ALIGN;
}

// First pass: handle single-pin NetLabel stubs (resize stubs, L-bend vertical stubs, escape wire/body collisions)
for (const w of wires) {
  if (w.pts.length < 2) continue;
  const pStart = w.pts[0];
  const pEnd = w.pts[w.pts.length - 1];

  const attachedPins = [];
  for (const pt of w.pts) {
    const p = findPinAt(pt);
    if (p && !attachedPins.some(ep => ep.compId === p.compId && ep.pinId === p.pinId)) {
      attachedPins.push(p);
    }
  }
  const attachedFlags = w.pts.filter(pt => Boolean(findFlagAt(pt)));
  const attachedLabels = netLabels.filter(l => w.pts.some(pt => samePt([l.x, l.y], pt, LABEL_MATCH_TOL)));

  // Case A: Single-pin NetLabel wire (2-point OR existing multi-segment L-bend)
  // Re-evaluates against component bodies, flags, AND all other wires (forbid_text_wire_overlap).
  const singleStub =
    attachedPins.length === 1 &&
    attachedFlags.length === 0 &&
    attachedLabels.length === 1 &&
    !handledLabelIds.has(attachedLabels[0].id);

  if (singleStub) {
    const pin = attachedPins[0];
    const lbl = attachedLabels[0];
    handledLabelIds.add(lbl.id);

    const sx = snap5(pin.x);
    const sy = snap5(pin.y);
    const net = lbl.net;
    const wNeed = estimateLabelWidth(net);
    const tipHit = findLabelTipVertex(w.pts, lbl);
    const tipX = tipHit ? tipHit.pt[0] : lbl.x;
    const tipY = tipHit ? tipHit.pt[1] : lbl.y;
    const curExpectedAlign = inferOutwardAlign(w.pts, lbl);
    const expectedText = textPosForTip(tipX, tipY, curExpectedAlign);

    // Check if this stub is already clean (wire tip 5-grid aligned, clears pin/body, 0 wire crossings, and does NOT overlap ANY other wire)
    const alreadyCleanLeft = DRAFTING.outwardNetLabelAlignment
      ? (pin.side === 'left' && (sx - tipX) >= 15 && (sx - tipX) <= 35 && Math.abs(sy - tipY) <= 1 && curExpectedAlign === LEFT_ALIGN)
      : (pin.side === 'left' && Math.abs(sx - tipX) >= wNeed - 1 && Math.abs(sy - tipY) <= 1);
    const alreadyCleanRight = pin.side === 'right' && (tipX - sx) >= 15 && (tipX - sx) <= 35 && Math.abs(sy - tipY) <= 1;
    const alreadyCleanMulti = w.pts.length > 2 && Math.abs(tipX - snap5(tipX)) <= 0.1 && Math.abs(tipY - snap5(tipY)) <= 0.1;
    const curBox = labelBox(tipX, tipY, net, curExpectedAlign);
    const tipOnGrid = Math.abs(tipX - snap5(tipX)) <= 0.1 && Math.abs(tipY - snap5(tipY)) <= 0.1;
    const curCrossings = DRAFTING.avoidWireCrossings ? countWireCrossings(wireSegMap.get(w.id) || [], w.id, pin) : 0;
    const midX = (sx + tipX) / 2, midY = (sy + tipY) / 2;
    const hasExtraMidAttr = netLabels.some(other => other.id !== lbl.id && other.net === net && samePt([other.x, other.y], [midX, midY], 12));
    if (!hasExtraMidAttr && tipOnGrid && curCrossings === 0 && (alreadyCleanLeft || alreadyCleanRight || alreadyCleanMulti) && curBox.minX >= 25 && boxFree(curBox, null, w.id)) {
      occupiedBoxes.push(curBox);
      if (
        lbl.align !== curExpectedAlign ||
        Math.abs(lbl.x - expectedText.textX) > 0.5 ||
        Math.abs(lbl.y - expectedText.textY) > 0.5
      ) {
        desiredNetLabelAligns.push({
          tipX,
          tipY,
          textX: expectedText.textX,
          textY: expectedText.textY,
          net,
          alignMode: curExpectedAlign,
        });
      }
      continue;
    }

    let newLine = null;
    let newLx = snap5(tipX);
    let newLy = snap5(tipY);
    let chosenAlign = RIGHT_ALIGN;
    let escaped = false;

    if (pin.side === 'left') {
      const primaryLen = DRAFTING.outwardNetLabelAlignment ? LEFT_STUB : wNeed;
      const cands = [];
      for (const stub of [primaryLen, 25, 20, 15]) {
        cands.push({ line: [[sx, sy], [sx - stub, sy]], lx: sx - stub, ly: sy, align: LEFT_ALIGN, isBent: false });
      }
      for (const ex of [15, 20, 25, 30, 10]) {
        for (const dy of [20, -20, 25, -25, 30, -30, 35, -35, 40, -40, 50, -50]) {
          const x0 = sx - ex;
          const ly = sy + dy;
          cands.push({ line: [[sx, sy], [x0, sy], [x0, ly], [x0 + 15, ly]], lx: x0 + 15, ly, align: RIGHT_ALIGN, isBent: true });
          cands.push({ line: [[sx, sy], [x0, sy], [x0, ly], [x0 - 15, ly]], lx: x0 - 15, ly, align: LEFT_ALIGN, isBent: true });
        }
      }
      const picked = pickBestRoute(cands, w.id, pin, net, primaryLen);
      if (picked) {
        newLine = picked.line;
        newLx = picked.lx;
        newLy = picked.ly;
        chosenAlign = picked.align;
        escaped = picked.isBent;
      } else {
        newLine = [[sx, sy], [sx - primaryLen, sy]];
        newLx = sx - primaryLen;
        newLy = sy;
        chosenAlign = LEFT_ALIGN;
      }
    } else if (pin.side === 'right') {
      const cands = [];
      for (const stub of [RIGHT_STUB, 25, 20, 15]) {
        cands.push({ line: [[sx, sy], [sx + stub, sy]], lx: sx + stub, ly: sy, align: RIGHT_ALIGN, isBent: false });
      }
      for (const ex of [10, 15, 20, 25, 30, 35]) {
        for (const dy of [15, -15, 20, -20, 25, -25, 30, -30, 35, -35, 40, -40, 45, -45, 55, -55]) {
          const x0 = sx + ex;
          const ly = sy + dy;
          cands.push({ line: [[sx, sy], [x0, sy], [x0, ly], [x0 + 10, ly]], lx: x0 + 10, ly, align: RIGHT_ALIGN, isBent: true });
          cands.push({ line: [[sx, sy], [x0, sy], [x0, ly], [x0 + 15, ly]], lx: x0 + 15, ly, align: RIGHT_ALIGN, isBent: true });
          cands.push({ line: [[sx, sy], [x0, sy], [x0, ly], [x0 - 15, ly]], lx: x0 - 15, ly, align: LEFT_ALIGN, isBent: true });
        }
      }
      const picked = pickBestRoute(cands, w.id, pin, net, RIGHT_STUB);
      if (picked) {
        newLine = picked.line;
        newLx = picked.lx;
        newLy = picked.ly;
        chosenAlign = picked.align;
        escaped = picked.isBent;
      } else {
        newLine = [[sx, sy], [sx + RIGHT_STUB, sy]];
        newLx = sx + RIGHT_STUB;
        newLy = sy;
        chosenAlign = RIGHT_ALIGN;
      }
    } else if (pin.side === 'top') {
      const cands = [];
      for (const dy of [20, 25, 30, 35]) {
        cands.push({ line: [[sx, sy], [sx, sy + dy], [sx + 15, sy + dy]], lx: sx + 15, ly: sy + dy, align: RIGHT_ALIGN, isBent: true });
        cands.push({ line: [[sx, sy], [sx, sy + dy], [sx - 15, sy + dy]], lx: sx - 15, ly: sy + dy, align: LEFT_ALIGN, isBent: true });
      }
      const picked = pickBestRoute(cands, w.id, pin, net, 35);
      if (picked) {
        newLine = picked.line;
        newLx = picked.lx;
        newLy = picked.ly;
        chosenAlign = picked.align;
      } else {
        newLine = [[sx, sy], [sx, sy + 20], [sx + 15, sy + 20]];
        newLx = sx + 15;
        newLy = sy + 20;
        chosenAlign = RIGHT_ALIGN;
      }
    } else {
      const cands = [];
      for (const dy of [-20, -25, -30, -35]) {
        cands.push({ line: [[sx, sy], [sx, sy + dy], [sx + 15, sy + dy]], lx: sx + 15, ly: sy + dy, align: RIGHT_ALIGN, isBent: true });
        cands.push({ line: [[sx, sy], [sx, sy + dy], [sx - 15, sy + dy]], lx: sx - 15, ly: sy + dy, align: LEFT_ALIGN, isBent: true });
      }
      const picked = pickBestRoute(cands, w.id, pin, net, 35);
      if (picked) {
        newLine = picked.line;
        newLx = picked.lx;
        newLy = picked.ly;
        chosenAlign = picked.align;
      } else {
        newLine = [[sx, sy], [sx, sy - 20], [sx + 15, sy - 20]];
        newLx = sx + 15;
        newLy = sy - 20;
        chosenAlign = RIGHT_ALIGN;
      }
    }

    occupiedBoxes.push(labelBox(newLx, newLy, net, chosenAlign));
    setWireSegs(w.id, newLine);
    labelTipMap.set(lbl.id, [newLx, newLy]);
    lbl.align = chosenAlign;
    const tp = textPosForTip(newLx, newLy, chosenAlign);
    desiredNetLabelAligns.push({
      tipX: newLx,
      tipY: newLy,
      textX: tp.textX,
      textY: tp.textY,
      net,
      alignMode: chosenAlign,
    });

    // Replace wire (omitting `net` so no duplicate wire text is stamped) and update/recreate NetLabel
    const rmRes = await eda.sch_SourcePrimitiveWire.remove({ ...identity, primitiveId: w.id });
    if (!rmRes.ok) throw new Error('Wire remove failed: ' + rmRes.error.message);
    const addRes = await eda.sch_SourcePrimitiveWire.add({ ...identity, line: newLine });
    if (!addRes.ok) throw new Error('Wire add failed: ' + addRes.error.message);

    // Note: in JLCEDA Pro, removing a wire may cascade-delete a wire-bound NetLabel.
    // Try updateNetLabel first; if already deleted with the wire, create a fresh NetLabel at the new tip.
    const updRes = await eda.sch_SourcePrimitiveAttribute.updateNetLabel({
      ...identity,
      primitiveId: lbl.id,
      net,
      x: newLx,
      y: newLy,
      rotation: 0,
    });
    if (!updRes.ok) {
      const nlRes = await eda.sch_SourcePrimitiveAttribute.addNetLabel({
        ...identity,
        net,
        x: newLx,
        y: newLy,
        rotation: 0,
        mirror: false,
      });
      if (!nlRes.ok) throw new Error('addNetLabel fallback failed: ' + nlRes.error.message);
    }

    wiresCleaned += 1;
    stubsResized += 1;
    if (escaped) labelsEscaped += 1;
    continue;
  }

  // Case B: Any other wire that has a wire-level `net` (e.g., flag-connected or pin-to-pin wire, including multi-segment polylines)
  const anyPinCount = attachedPins.length;
  const anyFlagCount = attachedFlags.length;
  const hasOffGridPt = w.pts.some(([px, py]) => Math.abs(px - snap5(px)) > 0.1 || Math.abs(py - snap5(py)) > 0.1);
  const nearSnappedFlag = w.pts.some(pt => flagPts.some(f => samePt([f.x, f.y], pt, 4.5) && !samePt([f.x, f.y], pt, 0.2)));

  // Skip already-clean L-bend / multi-segment NetLabel wires (100% idempotent!)
  if (attachedLabels.length > 0 && !hasOffGridPt && !nearSnappedFlag) {
    for (const l of attachedLabels) occupiedBoxes.push(labelBox(l.x, l.y, l.net));
    continue;
  }

  // Only recreate a non-label wire if it has an explicit wire-level net text or off-grid vertex/flag
  const hasWireNetAttr = Boolean(w.net) && !w.net.startsWith('$') && attachedLabels.length === 0;
  if ((hasWireNetAttr && (anyFlagCount > 0 || anyPinCount >= 2)) || hasOffGridPt || nearSnappedFlag) {
    // Reconstruct exact orthogonal segments cleanly without `net`, snapping endpoints to any snapped flag within 4.5u
    const rmRes = await eda.sch_SourcePrimitiveWire.remove({ ...identity, primitiveId: w.id });
    if (!rmRes.ok) throw new Error('Wire remove failed: ' + rmRes.error.message);

    function snapPt(pt) {
      const nf = flagPts.find(f => samePt([f.x, f.y], pt, 4.5));
      if (nf) return [snap5(nf.x), snap5(nf.y)];
      return [snap5(pt[0]), snap5(pt[1])];
    }

    const segPairs = [];
    for (let i = 0; i + 1 < w.pts.length; i += 2) {
      const a = snapPt(w.pts[i]);
      const b = snapPt(w.pts[i + 1]);
      if (!samePt(a, b, 0.5)) segPairs.push([a, b]);
    }
    if (w.pts.length === 2) {
      const addRes = await eda.sch_SourcePrimitiveWire.add({
        ...identity,
        line: [snapPt(w.pts[0]), snapPt(w.pts[1])],
      });
      if (!addRes.ok) throw new Error('Wire add failed: ' + addRes.error.message);
    } else if (segPairs.length > 0) {
      const chains = chainSegmentPairs(segPairs);
      for (const chain of chains) {
        const addRes = await eda.sch_SourcePrimitiveWire.add({ ...identity, line: chain });
        if (!addRes.ok) throw new Error('Wire chain add failed: ' + addRes.error.message);
      }
    }
    // Restore any attached standalone NetLabels that JLCEDA cascade-deleted when removing the wire
    for (const l of attachedLabels) {
      const [lx, ly] = snapPt([l.x, l.y]);
      await eda.sch_SourcePrimitiveAttribute.addNetLabel({
        ...identity,
        net: l.net,
        x: lx,
        y: ly,
        rotation: 0,
        mirror: false,
      });
    }
    wiresCleaned += 1;
  }
}

// Phase 1b: Apply outward alignMode (RIGHT_MIDDLE=8 / LEFT_MIDDLE=2) + outward child text gap (netlabel_anchor_gap=4)
// so neither the green wire nor the gray connection dot ever overlaps blue NetLabel characters!
if (wiresCleaned > 0 || desiredNetLabelAligns.length > 0) {
  await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 });
}
let labelsAligned = 0;
if (desiredNetLabelAligns.length > 0) {
  const refreshedAttrs = (await eda.sch_PrimitiveAttribute.getAll()) || [];
  const usedIds = new Set();
  for (const target of desiredNetLabelAligns) {
    let best = null;
    let bestD = Infinity;
    for (const a of refreshedAttrs) {
      const aid = a.getState_PrimitiveId();
      if (usedIds.has(aid)) continue;
      const k = String(a.getState_Key() || '').toLowerCase();
      const v = String(a.getState_Value() || '');
      const ax = Number(a.getState_X());
      const ay = Number(a.getState_Y());
      if (k !== 'name' || v !== target.net) continue;
      const d = Math.hypot(ax - target.tipX, ay - target.tipY);
      if (d <= LABEL_MATCH_TOL && d < bestD) {
        bestD = d;
        best = { a, aid, ax, ay };
      }
    }
    if (best) {
      usedIds.add(best.aid);
      const curAm = typeof best.a.getState_AlignMode === 'function' ? Number(best.a.getState_AlignMode() || 3) : 3;
      const needsMod =
        curAm !== target.alignMode ||
        Math.abs(best.ax - target.textX) > 0.5 ||
        Math.abs(best.ay - target.textY) > 0.5;
      if (needsMod) {
        await eda.sch_PrimitiveAttribute.modify(best.aid, {
          x: target.textX,
          y: target.textY,
          alignMode: target.alignMode,
        });
        labelsAligned += 1;
      }
    }
  }
  if (labelsAligned > 0) {
    await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 });
  }
}

// Phase 2: Relocate any component Designator/Name/Value or Power NetFlag Name
// that collides with wires, pin leads, component bodies, flags, or outward-aligned NetLabels.
const attrPass = await repositionCollidingComponentAttributes();
if (attrPass.count > 0) {
  await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 });
}

// Phase 3: Classify circuit modules by function, enclose each module in a dashed border frame,
// and add a bold section title above its top-left corner (100% idempotent, 0 electrical impact).
// Always runs AFTER waitForAllDocsConsistent so Source-to-Canvas sync never wipes canvas frames.
const framePass = await drawModularCircuitFrames();

await eda.sch_Document.save();
const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 });
const afterDrc = await eda.sch_Drc.check(true, false, true);
const afterPngB64 = await exportPngB64('pinsync_tidy_after');

return {
  ok: true,
  projectName: projInfo.friendlyName || projInfo.name,
  beforeDrcCount: Array.isArray(beforeDrc) ? beforeDrc.length : -1,
  afterDrcCount: Array.isArray(afterDrc) ? afterDrc.length : -1,
  afterDrc,
  consistent,
  wiresCleaned,
  stubsResized,
  labelsEscaped,
  labelsAligned,
  attrsRepositioned: attrPass.count,
  repositionedAttrs: attrPass.moved,
  framesDrawn: framePass.drawn,
  moduleGroups: framePass.modules,
  beforePngB64,
  afterPngB64,
};
"""
    return header + build_attribute_clearance_js_snippet() + "\n" + build_module_framing_js_snippet() + "\n" + body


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
    header = (
        "// Auto-generated by PinSync-EDA Universal Modular Auto-Relayout Engine (`pinsync tidy --relayout`)\n"
        "// Re-packs existing components onto an aligned two-row A4 grid while preserving 100% electrical connectivity.\n\n"
        f"const DRAFTING = {json.dumps(drafting, ensure_ascii=False, indent=2)};\n"
        f"const TARGET_PAGE = {json.dumps(page_name or '', ensure_ascii=False)};\n"
        f"const RELAYOUT_PLAN = {json.dumps(plan, ensure_ascii=False, indent=2)};\n\n"
    )
    body = r"""const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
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
const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
if (tabId) await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 12000 });

const identity = { projectId: projInfo.uuid, schematicName: sch.name, pageName: page.name };
const snap5 = (v) => Math.round(Number(v) / (DRAFTING.fineGridStep || 5)) * (DRAFTING.fineGridStep || 5);
const snap10 = (v) => Math.round(Number(v) / (DRAFTING.gridStep || 10)) * (DRAFTING.gridStep || 10);

async function exportPngB64(name) {
  try {
    return await Promise.race([
      (async () => {
        const blob = await eda.sch_ManufactureData.getPngFile(name, 1);
        if (!blob) return '';
        return await new Promise((resolve) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || '').split(',')[1] || '');
          reader.onerror = () => resolve('');
          reader.onabort = () => resolve('');
          reader.readAsDataURL(blob);
        });
      })(),
      new Promise((resolve) => setTimeout(() => resolve(''), 15000)),
    ]);
  } catch (e) { return ''; }
}

const beforeDrc = await eda.sch_Drc.check(true, false, true);
const beforePngB64 = ''; // Skip pre-relayout PNG export so relayout finishes fast without double-blocking getPngFile

// 1. Clear old graphical frames, titles, wires, netflags, and standalone NetLabels (preserve all LCSC parts!)
const oldRects = (await eda.sch_PrimitiveRectangle.getAll()) || [];
if (oldRects.length) await eda.sch_PrimitiveRectangle.delete(oldRects.map(r => r.getState_PrimitiveId()));
const oldTexts = (await eda.sch_PrimitiveText.getAll()) || [];
if (oldTexts.length) await eda.sch_PrimitiveText.delete(oldTexts.map(t => t.getState_PrimitiveId()));
const oldWires = (await eda.sch_PrimitiveWire.getAll()) || [];
for (const w of oldWires) {
  await eda.sch_SourcePrimitiveWire.remove({ ...identity, primitiveId: w.getState_PrimitiveId() });
}
const oldFlags = (await eda.sch_PrimitiveComponent.getAll('netflag')) || [];
const parts = (await eda.sch_PrimitiveComponent.getAll('part')) || [];
const partIds = new Set(parts.map(p => p.getState_PrimitiveId()));
const flagIds = new Set(oldFlags.map(f => f.getState_PrimitiveId()));
const oldAttrs = (await eda.sch_PrimitiveAttribute.getAll()) || [];
const removedNlIds = new Set();
for (const a of oldAttrs) {
  const pid = typeof a.getState_ParentPrimitiveId === 'function' ? a.getState_ParentPrimitiveId() : null;
  const k = String(a.getState_Key() || '').toLowerCase();
  const v = String(a.getState_Value() || '');
  if ((!pid || (!partIds.has(pid) && !flagIds.has(pid))) && k === 'name' && v && !v.startsWith('={')) {
    const nlId = pid || a.getState_PrimitiveId();
    if (nlId && !removedNlIds.has(nlId)) {
      removedNlIds.add(nlId);
      await eda.sch_SourcePrimitiveAttribute.removeNetLabel({ ...identity, primitiveId: nlId });
    }
  }
}
for (const f of oldFlags) {
  await eda.sch_SourcePrimitiveComponent.removeNetFlag({ ...identity, primitiveId: f.getState_PrimitiveId() });
}

// 2. Reposition each part neatly inside its allocated two-row A4 slot.
// Prefer 100% Source API (remove + re-add via LCSC Supplier Part) so JLCEDA Pro v4.1.148
// keeps Device/Footprint/Library bindings intact and avoids beta canvas `modify()` cmdKey errors;
// fall back to canvas `modify()` only for custom parts without an LCSC Supplier Part.
const partByDes = new Map();
const partRotByDes = new Map();
for (const p of parts) {
  const des = String(p.getState_Designator() || '');
  partByDes.set(des, p);
  partRotByDes.set(des, typeof p.getState_Rotation === 'function' ? Number(p.getState_Rotation() || 0) : 0);
}
const devCache = {};
async function getDevByLcsc(lcscId) {
  if (!devCache[lcscId]) {
    const res = await eda.lib_Device.getByLcscIds(lcscId);
    const d = Array.isArray(res) ? res[0] : res;
    if (d && d.libraryUuid && d.name) devCache[lcscId] = d;
  }
  return devCache[lcscId] || null;
}
const partIdByDes = new Map();
for (const mod of RELAYOUT_PLAN.modules) {
  const tb = mod.targetBox;
  const validDes = (mod.designators || []).filter(d => partByDes.has(d));
  const count = validDes.length;
  if (count === 0) continue;
  // Reserve generous left (45u) and right (95u) margins inside each slot so rightward NetLabels
  // (e.g. STATUS_LED / ESP_EN) never push dashed module borders into neighbor frames or A4 red border (X=1150).
  const isSoloMcu = count === 1 && /^U\d+$/i.test(validDes[0]);
  const leftPad = isSoloMcu ? 30 : 45;
  const rightPad = isSoloMcu ? 30 : 95;
  const usableW = Math.max(60, (tb.maxX - tb.minX) - leftPad - rightPad);
  const cols = Math.min(count, Math.max(1, Math.floor(usableW / 95)));
  const rows = Math.ceil(count / cols);
  const cellW = usableW / cols;
  const cellH = (tb.maxY - tb.minY - 50) / rows;
  for (let i = 0; i < count; i += 1) {
    const des = validDes[i];
    const p = partByDes.get(des);
    const oldId = p.getState_PrimitiveId();
    const col = i % cols;
    const row = Math.floor(i / cols);
    const tx = isSoloMcu
      ? snap10((tb.minX + tb.maxX) / 2 + 10)
      : snap10(tb.minX + leftPad + cellW * (col + 0.5));
    const ty = snap10(tb.maxY - 25 - cellH * (row + 0.5));
    const rot = partRotByDes.get(des) || 0;
    const lcscId = (RELAYOUT_PLAN.partLcsc && RELAYOUT_PLAN.partLcsc[des]) || '';
    const dev = lcscId ? await getDevByLcsc(lcscId) : null;
    if (dev) {
      await eda.sch_SourcePrimitiveComponent.remove({ ...identity, primitiveId: oldId });
      const added = await eda.sch_SourcePrimitiveComponent.add({
        ...identity,
        libraryUuid: dev.libraryUuid,
        name: dev.name,
        x: tx,
        y: ty,
        designator: des,
        rotation: rot,
        mirror: false,
      });
      if (!added.ok) throw new Error('relayout addPart ' + des + ' failed: ' + added.error.message);
      partIdByDes.set(des, added.value.primitiveId);
    } else {
      await eda.sch_PrimitiveComponent.modify(oldId, { x: tx, y: ty, rotation: rot });
      partIdByDes.set(des, oldId);
    }
  }
}
await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 12000 });

// 3. Reconnect every pin cleanly to its exact original net from RELAYOUT_PLAN.pinNets
const isPowerNet = (n) => /^(VBUS|VBAT|VCC|VDD|VIN|VOUT|VSYS|3V3|5V|12V|1V8)/i.test(String(n || ''));
const isGndNet = (n) => /^(A|D|P)?GND\d*$|^VSS\d*$/i.test(String(n || ''));
const leftAlign = Number(DRAFTING.leftNetLabelAlignMode || 8);
const rightAlign = Number(DRAFTING.rightNetLabelAlignMode || 2);
const desiredAligns = [];
let wiresRebuilt = 0;

async function addW(pts) {
  const r = await eda.sch_SourcePrimitiveWire.add({ ...identity, line: pts.map(([x, y]) => [snap5(x), snap5(y)]) });
  if (!r.ok) throw new Error('addW failed: ' + r.error.message);
  wiresRebuilt += 1;
}
async function addL(net, x, y, am) {
  const sx = snap5(x), sy = snap5(y);
  const r = await eda.sch_SourcePrimitiveAttribute.addNetLabel({ ...identity, net, x: sx, y: sy, rotation: 0, mirror: false });
  if (!r.ok) throw new Error('addL failed: ' + r.error.message);
  const parentId = r.value && r.value.primitiveId ? String(r.value.primitiveId) : '';
  desiredAligns.push({ parentId, net, x: sx, y: sy, alignMode: am });
}
async function addF(type, net, x, y) {
  const r = await eda.sch_SourcePrimitiveComponent.addNetFlag({ ...identity, type, net, x: snap5(x), y: snap5(y), rotation: 0, mirror: false });
  if (!r.ok) throw new Error('addF failed: ' + r.error.message);
}

for (const [des, pid] of partIdByDes.entries()) {
  const gRes = await eda.sch_SourcePin.getGeometry({ ...identity, primitiveId: pid });
  if (!gRes.ok || !Array.isArray(gRes.value)) continue;
  const pNets = RELAYOUT_PLAN.pinNets[des] || {};
  for (const pin of gRes.value) {
    const net = pNets[String(pin.pinNumber)] || '';
    const sx = snap5(pin.x), sy = snap5(pin.y);
    if (!net) {
      if (pin.noConnect !== true) {
        await eda.sch_SourcePin.setNoConnect({ ...identity, primitiveId: pid, pinId: pin.pinId, noConnect: true });
      }
      continue;
    }
    if (pin.side === 'top' && isPowerNet(net)) {
      await addW([[sx, sy], [sx, sy + 20]]);
      await addF('Power', net, sx, sy + 20);
    } else if (pin.side === 'bottom' && isGndNet(net)) {
      await addW([[sx, sy], [sx, sy - 20]]);
      await addF('Ground', net, sx, sy - 20);
    } else if (pin.side === 'left') {
      await addW([[sx, sy], [sx - 25, sy]]);
      await addL(net, sx - 25, sy, leftAlign);
    } else if (pin.side === 'right') {
      await addW([[sx, sy], [sx + 25, sy]]);
      await addL(net, sx + 25, sy, rightAlign);
    } else if (pin.side === 'top') {
      await addW([[sx, sy], [sx, sy + 20], [sx + 20, sy + 20]]);
      await addL(net, sx + 20, sy + 20, rightAlign);
    } else {
      await addW([[sx, sy], [sx, sy - 20], [sx + 20, sy - 20]]);
      await addL(net, sx + 20, sy - 20, rightAlign);
    }
  }
}

await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 12000 });
let labelsAligned = 0;
if (desiredAligns.length > 0) {
  const gap = Number(DRAFTING.netLabelAnchorGap ?? 4);
  const used = new Set();
  const pendingTargets = desiredAligns.map(t => ({ ...t, _done: false }));
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const allNl = (await eda.sch_PrimitiveAttribute.getAll()) || [];
    const curParts = (await eda.sch_PrimitiveComponent.getAll('part')) || [];
    const curFlags = (await eda.sch_PrimitiveComponent.getAll('netflag')) || [];
    const curPartIds = new Set(curParts.map(p => p.getState_PrimitiveId()));
    const curFlagIds = new Set(curFlags.map(f => f.getState_PrimitiveId()));
    const standaloneNl = allNl.filter(a => {
      const pid = typeof a.getState_ParentPrimitiveId === 'function' ? a.getState_ParentPrimitiveId() : null;
      return (!pid || (!curPartIds.has(pid) && !curFlagIds.has(pid))) && String(a.getState_Key() || '').toLowerCase() === 'name';
    });
    for (const t of pendingTargets) {
      if (t._done) continue;
      let m = null;
      if (t.parentId) {
        m = standaloneNl.find(a =>
          !used.has(a.getState_PrimitiveId()) &&
          typeof a.getState_ParentPrimitiveId === 'function' &&
          String(a.getState_ParentPrimitiveId() || '') === t.parentId
        );
      }
      if (!m) {
        m = standaloneNl.find(a =>
          !used.has(a.getState_PrimitiveId()) &&
          String(a.getState_Value() || '') === t.net &&
          Math.hypot(Number(a.getState_X()) - t.x, Number(a.getState_Y()) - t.y) <= 15
        );
      }
      if (m) {
        used.add(m.getState_PrimitiveId());
        t._done = true;
        const dx = (t.alignMode === 7 || t.alignMode === 8 || t.alignMode === 9) ? -gap : gap;
        await eda.sch_PrimitiveAttribute.modify(m.getState_PrimitiveId(), { x: t.x + dx, y: t.y, alignMode: t.alignMode });
        labelsAligned += 1;
      }
    }
    if (pendingTargets.every(t => t._done)) break;
    await new Promise(resolve => setTimeout(resolve, 450));
    await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 12000 });
  }
  await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 12000 });
}

const attrPass = await repositionCollidingComponentAttributes();
if (attrPass.count > 0) {
  await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 12000 });
}
const framePass = await drawModularCircuitFrames(RELAYOUT_PLAN.modules);

await eda.sch_Document.save();
const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 12000 });
const afterDrc = await eda.sch_Drc.check(true, false, true);
const afterPngB64 = await exportPngB64('pinsync_relayout_after');

return {
  ok: true,
  projectName: projInfo.friendlyName || projInfo.name,
  pageName: page.name,
  beforeDrcCount: Array.isArray(beforeDrc) ? beforeDrc.length : -1,
  afterDrcCount: Array.isArray(afterDrc) ? afterDrc.length : -1,
  afterDrc,
  consistent,
  wiresCleaned: wiresRebuilt,
  stubsResized: 0,
  labelsEscaped: 0,
  labelsDesired: desiredAligns.length,
  labelsAligned,
  attrsRepositioned: attrPass.count,
  repositionedAttrs: attrPass.moved,
  framesDrawn: framePass.drawn,
  moduleGroups: framePass.modules,
  beforePngB64,
  afterPngB64,
};
"""
    return header + build_attribute_clearance_js_snippet() + "\n" + build_module_framing_js_snippet() + "\n" + body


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
                text_collisions=[v.details for v in live_probe.violations if v.code == "TEXT_COLLISION_DETECTED"],
                netlabel_overlaps=[v.details for v in live_probe.violations if v.code == "NETLABEL_TEXT_OVERLAP"],
                attr_collisions=[v.details for v in live_probe.violations if v.code == "COMPONENT_ATTR_COLLISION"],
                frame_escapes=[v.details for v in live_probe.violations if v.code == "COMPONENT_OUTSIDE_FRAME"],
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
