const DRAFTING = __DRAFTING_JSON__;
const TARGET_PAGE = __TARGET_PAGE_JSON__;
const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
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
