async function repositionCollidingComponentAttributes(moduleGroups = null, extraFlatWires = null) {
  if (!DRAFTING.repositionCollidingComponentAttributes) {
    return { count: 0, moved: [] };
  }

  const moduleBoxByDes = new Map();
  if (Array.isArray(moduleGroups)) {
    for (const grp of moduleGroups) {
      if (grp && grp.targetBox && Array.isArray(grp.designators)) {
        for (const d of grp.designators) {
          moduleBoxByDes.set(String(d || '').trim(), grp.targetBox);
        }
      }
    }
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
  if (Array.isArray(extraFlatWires)) {
    for (const flat of extraFlatWires) {
      if (!Array.isArray(flat) || flat.length < 4) continue;
      for (let i = 0; i + 3 < flat.length; i += 2) {
        wireBoxes.push(segBox([Number(flat[i]), Number(flat[i + 1])], [Number(flat[i + 2]), Number(flat[i + 3])], wireMargin, wireMargin));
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

  // JLCEDA Pro 8pt component attributes render ~4.0u/char (measured on live PNG); use 4.3u/char (~8% safety margin)
  const compCharW = Math.min(charW, 4.3);

  function attrRect(x, y, text) {
    const w = Math.max(14, String(text || '').length * compCharW);
    return { minX: x - 1, minY: y, maxX: x + w, maxY: y + textH };
  }

  const placedAttrBoxes = [];

  function isAttrClear(rect, moduleBox = null) {
    if (rect.minX < 25 || rect.minY < 25) return false;
    if (moduleBox) {
      const mPad = 4;
      if (
        rect.minX < Number(moduleBox.minX) + mPad ||
        rect.maxX > Number(moduleBox.maxX) - mPad ||
        rect.minY < Number(moduleBox.minY) + mPad ||
        rect.maxY > Number(moduleBox.maxY) - mPad
      ) {
        return false;
      }
    }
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
    const moduleBox = moduleBoxByDes.get(part.designator) || null;
    const curRect = attrRect(attr.x, attr.y, text);
    if (isAttrClear(curRect, moduleBox)) {
      placedAttrBoxes.push(curRect);
      continue;
    }

    // Build clean 5-grid candidate positions near the parent component
    const bbox = part.bbox;
    const w = Math.max(14, text.length * compCharW);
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

    // 0. If constrained by moduleBox, include cleanly centered & left-fitted slots inside moduleBox
    if (moduleBox) {
      const boxMinX = Number(moduleBox.minX) + 6;
      const boxMaxX = Number(moduleBox.maxX) - 6;
      const centerFitX = Math.max(boxMinX, Math.min(boxMaxX - w, (boxMinX + boxMaxX - w) / 2));
      const rightFitX = Math.max(boxMinX, boxMaxX - w);
      for (const fy of [
        attr.y,
        bbox.minY - 15,
        bbox.minY - 25,
        bbox.minY - 35,
        bbox.maxY + 10,
        Number(moduleBox.minY) + 6,
        Number(moduleBox.minY) + 18,
        Number(moduleBox.maxY) - 18,
      ]) {
        pushCand(centerFitX, fy);
        pushCand(boxMinX, fy);
        pushCand(rightFitX, fy);
      }
    }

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
      if (isAttrClear(r, moduleBox)) {
        chosen = { ...cand, rect: r };
        break;
      }
    }
    // If a verbose LCSC part Name (>=14 chars) cannot fit inside a compact moduleBox, hide its
    // displayed Name value (preserving Designator & BOM binding) rather than overflowing the frame.
    if (!chosen && moduleBox && attr.key === 'Name' && text.length >= 14) {
      const hid = await eda.sch_SourcePrimitiveComponent.updateAttribute({
        ...identity,
        primitiveId: attr.parentId,
        key: attr.key,
        valueVisible: false,
      });
      if (hid && hid.ok) {
        moved.push({
          designator: part.designator,
          key: attr.key,
          text,
          action: 'hidden_overflow_name',
        });
        continue;
      }
    }
    // Fallback without moduleBox strict check only if no candidate fits inside moduleBox at all
    if (!chosen && moduleBox) {
      for (const cand of candidates) {
        const r = attrRect(cand.x, cand.y, text);
        if (isAttrClear(r, null)) {
          chosen = { ...cand, rect: r };
          break;
        }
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
