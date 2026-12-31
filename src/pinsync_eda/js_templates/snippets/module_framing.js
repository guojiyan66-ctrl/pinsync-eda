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
