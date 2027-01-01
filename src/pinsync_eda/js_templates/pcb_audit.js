// Read-only JLCEDA Pro v4.1.118+ PCB Geometry, DRC & DFM Probe (`pinsync pcb-audit`)
// Collects native PCB DRC tree, unrouted ratlines, components, pads, vias, tracks,
// silkscreen text, and board outline polygons in mil (normalized to mm in Python).

const TARGET_PCB = __TARGET_PCB_JSON__;

const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
if (!projInfo) {
  throw new Error('No active project open in JLCEDA Pro');
}

const pcbs = (await eda.dmt_Pcb.getAllPcbsInfo()) || [];
if (!pcbs.length) {
  throw new Error('Active project contains no PCB documents.');
}

let chosenPcb = pcbs[0];
if (TARGET_PCB) {
  const needle = String(TARGET_PCB).trim().toLowerCase();
  chosenPcb =
    pcbs.find(p => String(p.name || '').trim().toLowerCase() === needle) ||
    pcbs.find(p => String(p.name || '').trim().toLowerCase().includes(needle));
  if (!chosenPcb) {
    throw new Error(`PCB '${TARGET_PCB}' not found. Available PCBs: ${pcbs.map(p => p.name).join(', ')}`);
  }
} else if (pcbs.length > 1) {
  try {
    const boards = (await eda.dmt_Board.getAllBoardsInfo()) || [];
    const primaryPcbUuid = boards[0] && boards[0].pcb ? boards[0].pcb.uuid : '';
    const byBoard = primaryPcbUuid ? pcbs.find(p => p.uuid === primaryPcbUuid) : null;
    if (byBoard) chosenPcb = byBoard;
  } catch (e) {}
}

let needOpen = Boolean(TARGET_PCB);
if (!needOpen) {
  try {
    const cur = await eda.dmt_Pcb.getCurrentPcbInfo();
    if (!cur || !cur.uuid) needOpen = true;
    else chosenPcb = cur;
  } catch (e) {
    needOpen = true;
  }
}
if (needOpen && chosenPcb && chosenPcb.uuid) {
  const tabId = await eda.dmt_EditorControl.openDocument(chosenPcb.uuid);
  if (tabId) {
    await eda.dmt_EditorControl.waitForDocumentReady(tabId, 30000);
  }
}

function safeCall(obj, fnName, fallback) {
  try {
    if (obj && typeof obj[fnName] === 'function') {
      const v = obj[fnName]();
      return v === undefined || v === null ? fallback : v;
    }
  } catch (e) {}
  return fallback;
}

function parsePadSizeMil(padDef) {
  // JLCEDA pad shape definition can be array [shape, w, h, ...] or object { width, height, diameter }
  if (Array.isArray(padDef)) {
    const nums = padDef.filter(v => typeof v === 'number' && Number.isFinite(v) && v > 0);
    if (nums.length >= 2) return [nums[0], nums[1]];
    if (nums.length === 1) return [nums[0], nums[0]];
  } else if (padDef && typeof padDef === 'object') {
    const w = Number(padDef.width || padDef.diameter || padDef.sizeX || 0);
    const h = Number(padDef.height || padDef.diameter || padDef.sizeY || w || 0);
    if (w > 0 || h > 0) return [w || h, h || w];
  }
  return [24, 24];
}

function extractPolyPoints(poly) {
  const pts = [];
  if (!poly) return pts;
  const src = typeof poly.getSource === 'function' ? poly.getSource() : poly;
  if (Array.isArray(src) && src[0] === 'R' && src.length >= 5) {
    const rx = Number(src[1]), ry = Number(src[2]), rw = Number(src[3]), rh = Number(src[4]);
    if (Number.isFinite(rx) && Number.isFinite(ry) && Number.isFinite(rw) && Number.isFinite(rh)) {
      pts.push([rx, ry], [rx + rw, ry], [rx + rw, ry - rh], [rx, ry - rh]);
      return pts;
    }
  }
  if (poly && typeof poly.discretize === 'function') {
    try {
      const dpts = poly.discretize() || [];
      for (const pt of dpts) {
        if (Array.isArray(pt) && pt.length >= 2 && typeof pt[0] === 'number' && typeof pt[1] === 'number') {
          pts.push([Number(pt[0]), Number(pt[1])]);
        }
      }
      if (pts.length >= 2) return pts;
    } catch (e) {}
  }
  const stack = [src];
  while (stack.length > 0) {
    const cur = stack.pop();
    if (!cur) continue;
    if (Array.isArray(cur)) {
      if (cur.length === 2 && typeof cur[0] === 'number' && typeof cur[1] === 'number') {
        pts.push([Number(cur[0]), Number(cur[1])]);
      } else if (cur.length >= 4 && typeof cur[0] === 'number' && typeof cur[1] === 'number') {
        for (let i = 0; i + 1 < cur.length; i += 2) {
          if (typeof cur[i] === 'number' && typeof cur[i + 1] === 'number') {
            pts.push([Number(cur[i]), Number(cur[i + 1])]);
          }
        }
      } else {
        for (let i = cur.length - 1; i >= 0; i -= 1) {
          const item = cur[i];
          if (Array.isArray(item) || (item && typeof item === 'object')) {
            stack.push(item);
          } else if (typeof item === 'number' && i > 0 && typeof cur[i - 1] === 'number') {
            // Handle flat token streams like ['L', x1, y1, x2, y2]
            const prev = cur[i - 1];
            const prev2 = i >= 2 ? cur[i - 2] : null;
            if (typeof prev2 === 'string') {
              pts.push([Number(prev), Number(item)]);
            }
          }
        }
      }
    } else if (typeof cur === 'object') {
      if (typeof cur.x === 'number' && typeof cur.y === 'number') {
        pts.push([Number(cur.x), Number(cur.y)]);
      } else if (Array.isArray(cur.polygon)) {
        stack.push(cur.polygon);
      } else if (Array.isArray(cur.points)) {
        stack.push(cur.points);
      }
    }
  }
  return pts;
}

// 1. Components & component-owned pads
const rawComps = (await eda.pcb_PrimitiveComponent.getAll()) || [];
const components = [];
const pads = [];
const seenPadIds = new Set();

for (const c of rawComps) {
  const pid = String(safeCall(c, 'getState_PrimitiveId', ''));
  const des = String(safeCall(c, 'getState_Designator', '') || '');
  const name = String(safeCall(c, 'getState_Name', '') || '');
  const fp = safeCall(c, 'getState_Footprint', null);
  const fpName = typeof fp === 'string' ? fp : (fp && (fp.name || fp.uuid) ? String(fp.name || fp.uuid) : '');
  const layer = Number(safeCall(c, 'getState_Layer', 1));
  const x = Number(safeCall(c, 'getState_X', 0));
  const y = Number(safeCall(c, 'getState_Y', 0));
  const rot = Number(safeCall(c, 'getState_Rotation', 0));
  const lcsc = String(safeCall(c, 'getState_SupplierId', '') || '');

  components.push({
    id: pid,
    designator: des,
    name,
    footprint: fpName,
    layer,
    xMil: x,
    yMil: y,
    rotation: rot,
    lcsc,
  });

  try {
    const compPads = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
    for (const p of compPads) {
      const padId = String(safeCall(p, 'getState_PrimitiveId', '') || `${pid}:${safeCall(p, 'getState_PadNumber', '')}`);
      if (seenPadIds.has(padId)) continue;
      seenPadIds.add(padId);
      const [wMil, hMil] = parsePadSizeMil(safeCall(p, 'getState_Pad', null));
      pads.push({
        id: padId,
        component: des,
        number: String(safeCall(p, 'getState_PadNumber', '') || ''),
        net: String(safeCall(p, 'getState_Net', '') || ''),
        layer: Number(safeCall(p, 'getState_Layer', layer)),
        xMil: Number(safeCall(p, 'getState_X', x)),
        yMil: Number(safeCall(p, 'getState_Y', y)),
        widthMil: wMil,
        heightMil: hMil,
      });
    }
  } catch (e) {}
}

// 2. Standalone / free pads not already captured under components
try {
  const allPads = (await eda.pcb_PrimitivePad.getAll()) || [];
  for (const p of allPads) {
    const padId = String(safeCall(p, 'getState_PrimitiveId', ''));
    if (padId && seenPadIds.has(padId)) continue;
    if (padId) seenPadIds.add(padId);
    const [wMil, hMil] = parsePadSizeMil(safeCall(p, 'getState_Pad', null));
    pads.push({
      id: padId,
      component: '',
      number: String(safeCall(p, 'getState_PadNumber', '') || ''),
      net: String(safeCall(p, 'getState_Net', '') || ''),
      layer: Number(safeCall(p, 'getState_Layer', 1)),
      xMil: Number(safeCall(p, 'getState_X', 0)),
      yMil: Number(safeCall(p, 'getState_Y', 0)),
      widthMil: wMil,
      heightMil: hMil,
    });
  }
} catch (e) {}

// 3. Vias
const vias = [];
try {
  const allVias = (await eda.pcb_PrimitiveVia.getAll()) || [];
  for (const v of allVias) {
    vias.push({
      id: String(safeCall(v, 'getState_PrimitiveId', '')),
      net: String(safeCall(v, 'getState_Net', '') || ''),
      xMil: Number(safeCall(v, 'getState_X', 0)),
      yMil: Number(safeCall(v, 'getState_Y', 0)),
      holeMil: Number(safeCall(v, 'getState_HoleDiameter', 0)),
      diameterMil: Number(safeCall(v, 'getState_Diameter', 0)),
    });
  }
} catch (e) {}

// 4. Copper tracks & board-outline line segments
const tracks = [];
const outlinePoints = [];
try {
  const allLines = (await eda.pcb_PrimitiveLine.getAll()) || [];
  for (const ln of allLines) {
    const layer = Number(safeCall(ln, 'getState_Layer', 1));
    const sx = Number(safeCall(ln, 'getState_StartX', 0));
    const sy = Number(safeCall(ln, 'getState_StartY', 0));
    const ex = Number(safeCall(ln, 'getState_EndX', 0));
    const ey = Number(safeCall(ln, 'getState_EndY', 0));
    const w = Number(safeCall(ln, 'getState_LineWidth', 0));
    const net = String(safeCall(ln, 'getState_Net', '') || '');
    if (layer === 11) {
      outlinePoints.push([sx, sy], [ex, ey]);
    } else if (layer === 1 || layer === 2 || (layer >= 15 && layer <= 22)) {
      tracks.push({
        id: String(safeCall(ln, 'getState_PrimitiveId', '')),
        net,
        layer,
        startXMil: sx,
        startYMil: sy,
        endXMil: ex,
        endYMil: ey,
        widthMil: w,
      });
    }
  }
} catch (e) {}

// 5. Board outline polylines (layer 11)
try {
  const allPolys = (await eda.pcb_PrimitivePolyline.getAll()) || [];
  for (const pl of allPolys) {
    const layer = Number(safeCall(pl, 'getState_Layer', 0));
    if (layer === 11) {
      const pts = extractPolyPoints(safeCall(pl, 'getState_Polygon', null));
      for (const pt of pts) outlinePoints.push(pt);
    }
  }
} catch (e) {}

// 6. Silkscreen strings & visible component Designator attributes (Top=3, Bottom=4)
const silkTexts = [];
const seenSilkIds = new Set();
try {
  const allStrings = (await eda.pcb_PrimitiveString.getAll()) || [];
  for (const s of allStrings) {
    const layer = Number(safeCall(s, 'getState_Layer', 0));
    if (layer !== 3 && layer !== 4) continue;
    const text = String(safeCall(s, 'getState_Text', '') || '').trim();
    if (!text) continue;
    const sid = String(safeCall(s, 'getState_PrimitiveId', ''));
    if (sid) seenSilkIds.add(sid);
    silkTexts.push({
      id: sid,
      layer,
      text,
      xMil: Number(safeCall(s, 'getState_X', 0)),
      yMil: Number(safeCall(s, 'getState_Y', 0)),
      fontSizeMil: Number(safeCall(s, 'getState_FontSize', 40)),
      lineWidthMil: Number(safeCall(s, 'getState_LineWidth', 6)),
      rotation: Number(safeCall(s, 'getState_Rotation', 0)),
    });
  }
} catch (e) {}
try {
  const allAttrs = (await eda.pcb_PrimitiveAttribute.getAll()) || [];
  for (const a of allAttrs) {
    const layer = Number(safeCall(a, 'getState_Layer', 0));
    if (layer !== 3 && layer !== 4) continue;
    if (!Boolean(safeCall(a, 'getState_ValueVisible', true))) continue;
    const text = String(safeCall(a, 'getState_Value', '') || '').trim();
    if (!text) continue;
    const aid = String(safeCall(a, 'getState_PrimitiveId', ''));
    if (aid && seenSilkIds.has(aid)) continue;
    if (aid) seenSilkIds.add(aid);
    silkTexts.push({
      id: aid,
      layer,
      text,
      xMil: Number(safeCall(a, 'getState_X', 0)),
      yMil: Number(safeCall(a, 'getState_Y', 0)),
      fontSizeMil: Number(safeCall(a, 'getState_FontSize', 40)),
      lineWidthMil: Number(safeCall(a, 'getState_LineWidth', 6)),
      rotation: Number(safeCall(a, 'getState_Rotation', 0)),
    });
  }
} catch (e) {}

// 7. Unrouted ratlines
let ratlineCount = 0;
let ratlineSample = [];
try {
  const rl = await eda.pcb_Document.getRatlines({ limit: 200 });
  if (rl && typeof rl === 'object') {
    const items = Array.isArray(rl.items) ? rl.items : [];
    ratlineCount = typeof rl.total === 'number' ? rl.total : items.length;
    ratlineSample = items.slice(0, 20).map(it => ({
      net: String((it && (it.net || it.netName)) || ''),
    }));
  }
} catch (e) {}

// 8. Native PCB DRC (note: includeVerboseError=true returns a grouped category tree)
let drcPassed = true;
let drcRaw = [];
try {
  const details = await eda.pcb_Drc.check(true, false, true);
  if (Array.isArray(details)) {
    drcRaw = details;
    drcPassed = details.length === 0;
  } else {
    drcPassed = Boolean(details);
  }
} catch (e) {
  drcRaw = [{ type: 'warn', rule: 'PCB_DRC_UNAVAILABLE', message: String(e) }];
}

return {
  ok: true,
  projectName: String(projInfo.friendlyName || projInfo.name || ''),
  pcbName: String((chosenPcb && chosenPcb.name) || ''),
  units: 'mil',
  components,
  pads,
  vias,
  tracks,
  silkTexts,
  outlinePointsMil: outlinePoints,
  ratlineCount,
  ratlineSample,
  drcPassed,
  drcRaw,
};
