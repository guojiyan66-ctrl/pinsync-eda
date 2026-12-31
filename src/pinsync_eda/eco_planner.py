"""ECO (Engineering Change Order) planner, safety guardrail, and JLCEDA Source API script generator (G5).

Converts MCU lint findings (and optional AI Agent proposals) into:
1. Deterministically validated ECO actions (no hallucinated or conflicting pins).
2. An offline patched `HardwareIR` so closed-loop re-linting can verify 0 errors.
3. A real, runnable JLCEDA Pro Source API JavaScript ECO script (10-grid aligned,
   awaiting `waitForAllDocsConsistent` and running `sch_Drc.check`).
"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import tempfile
from typing import Any

from pinsync_eda.extractors.lceda_cli import _run_cli, detect_eda_binary, resolve_live_session
from pinsync_eda.ir import ComponentIR, HardwareIR, NetIR, PinRef
from pinsync_eda.linter import LintResult, lint_hardware_ir
from pinsync_eda.rules_loader import get_drafting_params, load_mcu_rules

_ESP32_ADC1_PINS = ["GPIO32", "GPIO33", "GPIO34", "GPIO35", "GPIO36", "GPIO39"]


@dataclass
class EcoAction:
    action_type: str  # REMAP_GPIO | ADD_I2C_PULLUP
    target_net: str
    old_gpio: str = ""
    new_gpio: str = ""
    component_designator: str = ""
    part_lcsc: str = ""
    part_value: str = ""
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EcoPlan:
    project_name: str
    mcu: str
    actions: list[EcoAction] = field(default_factory=list)
    rejected_proposals: list[str] = field(default_factory=list)
    source: str = "deterministic"  # deterministic | llm-verified

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_name": self.project_name,
            "mcu": self.mcu,
            "source": self.source,
            "action_count": len(self.actions),
            "actions": [a.to_dict() for a in self.actions],
            "rejected_proposals": self.rejected_proposals,
        }


def _find_mcu_designator(ir: HardwareIR) -> str:
    for c in ir.components:
        if c.role == "mcu":
            return c.designator
    for c in ir.components:
        if any(p.gpio for p in c.pins):
            return c.designator
    return "U1"


def _next_resistor_designator(ir: HardwareIR, extra_used: set[str]) -> str:
    used = {c.designator.upper() for c in ir.components} | {d.upper() for d in extra_used}
    idx = 1
    while f"R{idx}" in used:
        idx += 1
    ref = f"R{idx}"
    extra_used.add(ref)
    return ref


def validate_remap_candidate(
    *,
    finding_code: str,
    new_gpio: str,
    used_gpios: set[str],
    rules: dict[str, Any],
    wifi_enabled: bool,
) -> tuple[bool, str]:
    """Deterministic safety guardrail rejecting unsafe LLM pin remap proposals."""
    gpio = new_gpio.strip().upper()
    if not gpio:
        return False, "Empty GPIO proposal"
    if gpio in used_gpios:
        return False, f"{gpio} is already occupied by another net"
    if gpio in set(rules.get("flash_reserved_pins", [])):
        return False, f"{gpio} is reserved for internal SPI Flash"

    strapping = rules.get("strapping_pins", {})
    if gpio in strapping and isinstance(strapping[gpio], dict):
        if str(strapping[gpio].get("severity", "")).upper() in ("ERROR", "WARNING"):
            return False, f"{gpio} is a restricted strapping/boot pin"

    if finding_code == "MCU_ADC2_WIFI_CONFLICT":
        if wifi_enabled and gpio in set(rules.get("adc2_pins", [])):
            return False, f"{gpio} is also an ADC2 pin (still conflicts with Wi-Fi)"
        adc1_list = list(rules.get("adc1_pins") or _ESP32_ADC1_PINS)
        if str(rules.get("family", "")).lower() == "esp32" and gpio not in adc1_list:
            return False, f"{gpio} is not an ADC1 channel on {rules.get('mcu', 'ESP32')}"
    elif finding_code == "MCU_PSRAM_PIN_CONFLICT":
        if gpio in set(rules.get("octal_psram_reserved_pins", [])):
            return False, f"{gpio} is also reserved for Octal SPI PSRAM"
    else:
        if gpio in set(rules.get("input_only_pins", [])):
            return False, f"{gpio} is input-only and cannot drive outputs"

    return True, "OK"


def build_eco_plan(
    ir: HardwareIR,
    lint_result: LintResult,
    *,
    llm_proposals: dict[str, Any] | None = None,
    wifi_enabled: bool = False,
    rules_dir: str | Path | None = None,
) -> EcoPlan:
    """Build a verified ECO plan from lint findings, optionally incorporating LLM proposals."""
    rules = load_mcu_rules(lint_result.mcu, rules_dir=rules_dir)
    mcu_des = _find_mcu_designator(ir)
    used_gpios = set(lint_result.used_gpios)
    safe_pool = list(lint_result.available_safe_gpios)
    extra_refs: set[str] = set()

    # Map LLM proposals by target_net if provided
    llm_remaps: dict[str, tuple[str, str]] = {}
    llm_pullup_nets: set[str] = set()
    if isinstance(llm_proposals, dict):
        for item in llm_proposals.get("pin_remaps", []) or []:
            if isinstance(item, dict) and item.get("target_net") and item.get("new_gpio"):
                llm_remaps[str(item["target_net"])] = (
                    str(item["new_gpio"]).strip().upper(),
                    str(item.get("reason", "")),
                )
        for item in llm_proposals.get("add_pullups", []) or []:
            if isinstance(item, dict) and item.get("target_net"):
                llm_pullup_nets.add(str(item["target_net"]))
            elif isinstance(item, str):
                llm_pullup_nets.add(item)

    actions: list[EcoAction] = []
    rejected: list[str] = []
    used_llm = False

    for finding in lint_result.findings:
        if finding.code in ("MCU_INPUT_ONLY_OUTPUT_MISUSE", "MCU_STRAPPING_PIN_CONFLICT", "MCU_FLASH_PIN_CONFLICT", "MCU_ADC2_WIFI_CONFLICT"):
            # Extract net and old GPIO from location string "U1.6(GPIO34) -> NET:STATUS_LED_CTRL"
            target_net = finding.location.split("NET:", 1)[-1].strip() if "NET:" in finding.location else ""
            old_gpio = ""
            if "(" in finding.location and ")" in finding.location:
                old_gpio = finding.location.split("(", 1)[1].split(")", 1)[0].strip().upper()
            if not target_net:
                continue

            chosen_gpio = ""
            reason = finding.message

            # Prefer LLM proposal if valid under deterministic guardrails
            if target_net in llm_remaps:
                cand, llm_reason = llm_remaps[target_net]
                ok, why = validate_remap_candidate(
                    finding_code=finding.code,
                    new_gpio=cand,
                    used_gpios=used_gpios,
                    rules=rules,
                    wifi_enabled=wifi_enabled,
                )
                if ok:
                    chosen_gpio = cand
                    used_llm = True
                    if llm_reason:
                        reason = llm_reason
                else:
                    rejected.append(f"Rejected LLM remap {target_net} -> {cand}: {why}")

            # Deterministic fallback selection
            if not chosen_gpio:
                candidates = _ESP32_ADC1_PINS if finding.code == "MCU_ADC2_WIFI_CONFLICT" else safe_pool
                for cand in candidates:
                    ok, _ = validate_remap_candidate(
                        finding_code=finding.code,
                        new_gpio=cand,
                        used_gpios=used_gpios,
                        rules=rules,
                        wifi_enabled=wifi_enabled,
                    )
                    if ok:
                        chosen_gpio = cand
                        break

            if chosen_gpio:
                used_gpios.add(chosen_gpio)
                if chosen_gpio in safe_pool:
                    safe_pool.remove(chosen_gpio)
                actions.append(
                    EcoAction(
                        action_type="REMAP_GPIO",
                        target_net=target_net,
                        old_gpio=old_gpio,
                        new_gpio=chosen_gpio,
                        component_designator=mcu_des,
                        reason=reason,
                    )
                )

        elif finding.code == "I2C_MISSING_PULLUP":
            target_net = finding.location.split("NET:", 1)[-1].strip() if "NET:" in finding.location else ""
            if not target_net:
                continue
            if target_net in llm_pullup_nets:
                used_llm = True
            ref = _next_resistor_designator(ir, extra_refs)
            actions.append(
                EcoAction(
                    action_type="ADD_I2C_PULLUP",
                    target_net=target_net,
                    component_designator=ref,
                    part_lcsc="C17673",  # LCSC Basic 4.7kOhm 0805 1%
                    part_value="4.7kOhm",
                    reason=f"Add 4.7kOhm pull-up resistor {ref} from {target_net} to 3V3",
                )
            )

    return EcoPlan(
        project_name=ir.project_name,
        mcu=lint_result.mcu,
        actions=actions,
        rejected_proposals=rejected,
        source="llm-verified" if used_llm else "deterministic",
    )


def apply_eco_plan_to_ir(ir: HardwareIR, plan: EcoPlan) -> HardwareIR:
    """Apply ECO actions to a deep copy of `HardwareIR` for deterministic closed-loop verification."""
    patched = copy.deepcopy(ir)
    comp_map = {c.designator: c for c in patched.components}
    net_map = {n.name: n for n in patched.nets}

    power_net = next((n for n in patched.nets if n.is_power and "3V3" in n.name.upper()), None)
    if power_net is None:
        power_net = next((n for n in patched.nets if n.is_power), None)

    for act in plan.actions:
        if act.action_type == "REMAP_GPIO":
            net = net_map.get(act.target_net)
            if not net:
                continue
            for ep in net.endpoints:
                if ep.designator == act.component_designator and (not act.old_gpio or ep.gpio == act.old_gpio):
                    ep.gpio = act.new_gpio
                    ep.pin_name = act.new_gpio
            comp = comp_map.get(act.component_designator)
            if comp:
                for p in comp.pins:
                    if p.gpio == act.old_gpio:
                        p.gpio = act.new_gpio
                        p.pin_name = act.new_gpio
        elif act.action_type == "ADD_I2C_PULLUP":
            ref = act.component_designator
            p1 = PinRef(designator=ref, pin_number="1", pin_name="1")
            p2 = PinRef(designator=ref, pin_number="2", pin_name="2")
            res_comp = ComponentIR(
                designator=ref,
                name=act.part_value or "4.7kOhm",
                device="0805W8F4701T5E",
                value=act.part_value or "4.7kOhm",
                footprint="R0805",
                role="passive",
                properties={"Supplier Part": act.part_lcsc or "C17673", "ecoAdded": "true"},
                pins=[p1, p2],
            )
            patched.components.append(res_comp)
            comp_map[ref] = res_comp
            if act.target_net in net_map:
                net_map[act.target_net].endpoints.append(p1)
            if power_net is not None:
                power_net.endpoints.append(p2)

    patched.metadata["ecoApplied"] = len(plan.actions)
    return patched


def generate_lceda_eco_script(
    plan: EcoPlan,
    *,
    drafting_params: dict[str, Any] | None = None,
) -> str:
    """Generate a runnable JLCEDA Pro v4.1.118+ Source API JavaScript ECO script (10-grid aligned)."""
    actions_json = json.dumps([a.to_dict() for a in plan.actions], ensure_ascii=False, indent=2)
    drafting = get_drafting_params(overrides=drafting_params)
    drafting_json = json.dumps(drafting, ensure_ascii=False, indent=2)
    return f"""// Auto-generated by PinSync-EDA (G5 Closed-Loop ECO Writeback)
// Project: {plan.project_name} | MCU: {plan.mcu} | Source: {plan.source}
// Verified against JLCEDA Pro v4.1.148 Source APIs (10-grid aligned, NC hygiene, NetLabel cleanup).

const DRAFTING = {drafting_json};
const ECO_ACTIONS = {actions_json};

const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
if (!projInfo) throw new Error('No active project open in JLCEDA Pro');
const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
if (!schs || !schs.length || !schs[0].page || !schs[0].page.length) {{
  throw new Error('No schematic page found in active project');
}}
const page = schs[0].page[0];
const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
if (tabId) {{
  await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
}}

const identity = {{
  projectId: projInfo.uuid,
  schematicName: schs[0].name,
  pageName: page.name,
}};

const report = {{ applied: [], skipped: [], removedWires: [], removedLabels: [] }};

function normalizePinGpio(pinName) {{
  const raw = String(pinName || '').toUpperCase().trim();
  if (!raw) return '';
  if (raw === 'SENSOR_VP' || raw.includes('SENSOR_VP')) return 'GPIO36';
  if (raw === 'SENSOR_VN' || raw.includes('SENSOR_VN')) return 'GPIO39';
  let m = raw.match(/(?:^|[^A-Z0-9])GPIO(\\d{{1,2}})(?:$|[^0-9])/);
  if (m) return 'GPIO' + m[1];
  m = raw.match(/(?:^|[^A-Z0-9])IO(\\d{{1,2}})(?:$|[^0-9])/);
  if (m) return 'GPIO' + m[1];
  m = raw.match(/(?:^|[^A-Z0-9])GP(\\d{{1,2}})(?:$|[^0-9])/);
  if (m) return 'GPIO' + m[1];
  m = raw.match(/(?:^|[^A-Z0-9])(P[A-G]\\d{{1,2}})(?:$|[^0-9])/);
  if (m) return m[1];
  return '';
}}

function findPinByGpio(pins, targetGpio) {{
  const want = String(targetGpio || '').toUpperCase().trim();
  return pins.find(p => normalizePinGpio(p.pinName) === want) || null;
}}

async function findComponentId(designator) {{
  const want = String(designator || '').toUpperCase().trim();
  const all = await eda.sch_PrimitiveComponent.getAll('part');
  for (const item of all || []) {{
    const des = typeof item.getState_Designator === 'function'
      ? String(item.getState_Designator() || '').toUpperCase().trim()
      : String(item.designator || '').toUpperCase().trim();
    if (des === want) {{
      return typeof item.getState_PrimitiveId === 'function'
        ? item.getState_PrimitiveId()
        : (item.primitiveId || item.id);
    }}
  }}
  return null;
}}

function extractLinePoints(line) {{
  const pts = [];
  if (!Array.isArray(line)) return pts;
  if (line.length > 0 && Array.isArray(line[0])) {{
    for (const seg of line) {{
      if (Array.isArray(seg) && seg.length >= 2 && typeof seg[0] === 'number') {{
        pts.push([seg[0], seg[1]]);
      }}
    }}
  }} else {{
    for (let i = 0; i + 1 < line.length; i += 2) {{
      pts.push([Number(line[i]), Number(line[i + 1])]);
    }}
  }}
  return pts;
}}

async function removeWiresAndLabelsOnPin(mcuId, oldPin, targetNet) {{
  const removedEndpoints = [[oldPin.x, oldPin.y]];

  // 1. Remove every wire touching (oldPin.x, oldPin.y) via SCH_SourcePrimitiveWire.remove
  const wires = await eda.sch_PrimitiveWire.getAll();
  for (const w of wires || []) {{
    const wId = typeof w.getState_PrimitiveId === 'function' ? w.getState_PrimitiveId() : null;
    const line = typeof w.getState_Line === 'function' ? w.getState_Line() : [];
    const pts = extractLinePoints(line);
    const touchesOldPin = pts.some(([px, py]) => Math.hypot(px - oldPin.x, py - oldPin.y) <= 2);
    if (wId && touchesOldPin) {{
      const rmW = await eda.sch_SourcePrimitiveWire.remove({{ ...identity, primitiveId: wId }});
      if (rmW && rmW.ok) {{
        report.removedWires.push({{ net: targetNet, primitiveId: wId, pts }});
        for (const pt of pts) removedEndpoints.push(pt);
      }}
    }}
  }}

  // Also invoke removePinWires as backup
  await eda.sch_SourcePrimitiveWire.removePinWires({{
    ...identity,
    primitiveId: mcuId,
    pinId: oldPin.pinId,
  }});

  // 2. Remove NetLabel(s) matching targetNet at any endpoint of the removed wire(s)
  // Note: In JLCEDA Pro v4.1.148, NetLabel attributes expose key === 'Name' and value === netName.
  const attrs = await eda.sch_PrimitiveAttribute.getAll();
  for (const a of attrs || []) {{
    const key = typeof a.getState_Key === 'function' ? String(a.getState_Key() || '') : '';
    const val = typeof a.getState_Value === 'function' ? String(a.getState_Value() || '') : '';
    if (val !== targetNet) continue;
    if (key && !['name', 'net', 'netlabel'].includes(key.toLowerCase())) continue;
    const ax = typeof a.getState_X === 'function' ? Number(a.getState_X()) : NaN;
    const ay = typeof a.getState_Y === 'function' ? Number(a.getState_Y()) : NaN;
    const pid = typeof a.getState_PrimitiveId === 'function' ? a.getState_PrimitiveId() : null;
    if (!pid || !Number.isFinite(ax) || !Number.isFinite(ay)) continue;
    const nearRemoved = removedEndpoints.some(([ex, ey]) => Math.hypot(ax - ex, ay - ey) <= 15);
    if (nearRemoved) {{
      const rm = await eda.sch_SourcePrimitiveAttribute.removeNetLabel({{ ...identity, primitiveId: pid }});
      if (rm && rm.ok) {{
        report.removedLabels.push({{ net: targetNet, primitiveId: pid, x: ax, y: ay }});
      }}
    }}
  }}
}}

function snap10(v) {{
  return Math.round(Number(v) / DRAFTING.gridStep) * DRAFTING.gridStep;
}}

// Anti-overlap drafting rule (dynamically injected from rules/drafting_standards.yaml):
// Left-side NetLabels grow rightward; dynamically size stub so label never touches pin/body.
function estimateLabelWidth(net) {{
  const len = String(net || '').length;
  return Math.max(
    DRAFTING.minLeftStubLength,
    Math.ceil((len * DRAFTING.charWidthUnits + DRAFTING.paddingUnits) / DRAFTING.gridStep) * DRAFTING.gridStep
  );
}}

let pullupOffsetX = 0;
const desiredNetLabelAligns = [];

for (const act of ECO_ACTIONS) {{
  if (act.action_type === 'REMAP_GPIO') {{
    const mcuId = await findComponentId(act.component_designator);
    if (!mcuId) {{
      report.skipped.push({{ action: act, reason: 'MCU component not found on active sheet' }});
      continue;
    }}
    const geomRes = await eda.sch_SourcePin.getGeometry({{ ...identity, primitiveId: mcuId }});
    if (!geomRes.ok) throw new Error('getGeometry failed: ' + geomRes.error.message);

    const oldPin = findPinByGpio(geomRes.value, act.old_gpio);
    const newPin = findPinByGpio(geomRes.value, act.new_gpio);
    if (!newPin) {{
      report.skipped.push({{ action: act, reason: `Target pin ${{act.new_gpio}} not found on ${{act.component_designator}}` }});
      continue;
    }}
    if (oldPin) {{
      await removeWiresAndLabelsOnPin(mcuId, oldPin, act.target_net);
      await eda.sch_SourcePin.setNoConnect({{
        ...identity,
        primitiveId: mcuId,
        pinId: oldPin.pinId,
        noConnect: true,
      }});
    }}

    // Clear No-Connect on replacement pin, then draw anti-overlap 10-grid stub + NetLabel
    await eda.sch_SourcePin.setNoConnect({{
      ...identity,
      primitiveId: mcuId,
      pinId: newPin.pinId,
      noConnect: false,
    }});

    const sx = snap10(newPin.x);
    const sy = snap10(newPin.y);
    let linePts = [];
    let lx = sx, ly = sy;
    let alignMode = DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.rightNetLabelAlignMode || 2) : null;
    if (newPin.side === 'left') {{
      const len = DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.leftStubLength || 30) : estimateLabelWidth(act.target_net);
      lx = sx - len;
      ly = sy;
      linePts = [[sx, sy], [lx, ly]];
      alignMode = DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.leftNetLabelAlignMode || 8) : null;
    }} else if (newPin.side === 'right') {{
      lx = sx + DRAFTING.rightStubLength;
      ly = sy;
      linePts = [[sx, sy], [lx, ly]];
    }} else if (newPin.side === 'top') {{
      lx = sx + 30;
      ly = sy + 30;
      linePts = [[sx, sy], [sx, sy + 30], [lx, ly]];
    }} else {{
      lx = sx + 20;
      ly = sy - 20;
      linePts = [[sx, sy], [sx, sy - 20], [lx, ly]];
    }}

    // Single-source naming: omit `net` on Wire.add because explicit NetLabel names it
    const wRes = await eda.sch_SourcePrimitiveWire.add({{ ...identity, line: linePts }});
    if (!wRes.ok) throw new Error('Wire add failed: ' + wRes.error.message);
    const lRes = await eda.sch_SourcePrimitiveAttribute.addNetLabel({{ ...identity, net: act.target_net, x: lx, y: ly, rotation: 0, mirror: false }});
    if (!lRes.ok) throw new Error('NetLabel add failed: ' + lRes.error.message);
    if (alignMode !== null) {{
      desiredNetLabelAligns.push({{ x: lx, y: ly, net: act.target_net, alignMode }});
    }}
    report.applied.push(act);
  }} else if (act.action_type === 'ADD_I2C_PULLUP') {{
    const byId = await eda.lib_Device.getByLcscIds(act.part_lcsc || 'C17673');
    const dev = Array.isArray(byId) ? byId[0] : byId;
    if (!dev || !dev.libraryUuid || !dev.name) {{
      report.skipped.push({{ action: act, reason: 'Pull-up device lookup failed for ' + act.part_lcsc }});
      continue;
    }}
    const rx = 800 + pullupOffsetX;
    const ry = 640;
    pullupOffsetX += 150;
    const addRes = await eda.sch_SourcePrimitiveComponent.add({{
      ...identity,
      libraryUuid: dev.libraryUuid,
      name: dev.name,
      x: rx,
      y: ry,
      designator: act.component_designator,
      rotation: 90,
      mirror: false,
    }});
    if (!addRes.ok) throw new Error('Pull-up add failed: ' + addRes.error.message);
    const gRes = await eda.sch_SourcePin.getGeometry({{ ...identity, primitiveId: addRes.value.primitiveId }});
    if (!gRes.ok || gRes.value.length < 2) throw new Error('Pull-up pin geometry unavailable');

    const topPin = gRes.value.reduce((a, b) => (a.y >= b.y ? a : b));
    const botPin = gRes.value.reduce((a, b) => (a.y < b.y ? a : b));
    const tx = snap10(topPin.x), ty = snap10(topPin.y);
    const bx = snap10(botPin.x), by = snap10(botPin.y);
    await eda.sch_SourcePrimitiveWire.add({{ ...identity, line: [[tx, ty], [tx, ty + 30]] }});
    const pfRes = await eda.sch_SourcePrimitiveComponent.addNetFlag({{ ...identity, type: 'Power', net: '3V3', x: tx, y: ty + 30, rotation: 0, mirror: false }});
    if (pfRes && pfRes.ok && pfRes.value && pfRes.value.primitiveId) {{
      await eda.sch_SourcePrimitiveComponent.updateAttribute({{
        ...identity,
        primitiveId: pfRes.value.primitiveId,
        key: 'Name',
        x: tx,
        y: ty + 30 + (DRAFTING.powerFlagLabelOffset || 15),
        rotation: 0,
      }});
    }}
    await eda.sch_SourcePrimitiveWire.add({{ ...identity, line: [[bx, by], [bx, by - 20], [bx + 20, by - 20]] }});
    await eda.sch_SourcePrimitiveAttribute.addNetLabel({{ ...identity, net: act.target_net, x: bx + 20, y: by - 20, rotation: 0, mirror: false }});
    report.applied.push(act);
  }}
}}

if (desiredNetLabelAligns.length > 0) {{
  await eda.sch_Document.waitForAllDocsConsistent({{ timeoutMs: 60000 }});
  const gap = DRAFTING.outwardNetLabelAlignment ? Number(DRAFTING.netLabelAnchorGap ?? 4) : 0;
  const allNl = (await eda.sch_PrimitiveAttribute.getAll()) || [];
  const usedIds = new Set();
  for (const target of desiredNetLabelAligns) {{
    const m = allNl.find(a =>
      !usedIds.has(a.getState_PrimitiveId()) &&
      String(a.getState_Key() || '').toLowerCase() === 'name' &&
      String(a.getState_Value() || '') === target.net &&
      Math.hypot(Number(a.getState_X()) - target.x, Number(a.getState_Y()) - target.y) <= 4
    );
    if (m) {{
      usedIds.add(m.getState_PrimitiveId());
      const dx = (target.alignMode === 7 || target.alignMode === 8 || target.alignMode === 9) ? -gap : gap;
      await eda.sch_PrimitiveAttribute.modify(m.getState_PrimitiveId(), {{
        x: target.x + dx,
        y: target.y,
        alignMode: target.alignMode,
      }});
    }}
  }}
}}

await eda.sch_Document.save();
const consistent = await eda.sch_Document.waitForAllDocsConsistent({{ timeoutMs: 60000 }});
const drcViolations = await eda.sch_Drc.check(true, false, true);

return {{
  ok: true,
  appliedCount: report.applied.length,
  skippedCount: report.skipped.length,
  consistent,
  drcCount: Array.isArray(drcViolations) ? drcViolations.length : -1,
  drcViolations,
  report,
}};
"""


def execute_lceda_eco_script(
    script_text: str,
    *,
    session_id: str | None = None,
    project_hint: str | None = None,
    timeout_s: int = 120,
) -> dict[str, Any]:
    """Execute a generated ECO script on a live JLCEDA Pro session and return DRC verification."""
    binary = detect_eda_binary()
    if not binary:
        raise RuntimeError("lceda-pro / easyeda-pro not found on PATH.")

    target_session = resolve_live_session(
        binary,
        session_id=session_id,
        project_hint=project_hint,
        probe=True,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        code_file = Path(tmpdir) / "pinsync_eco.js"
        code_file.write_text(script_text, encoding="utf-8")
        return _run_cli(
            binary,
            [
                "invoke",
                "--session",
                target_session,
                "--code-file",
                str(code_file).replace("\\", "/"),
                "--timeout",
                str(timeout_s * 1000),
            ],
            timeout=timeout_s + 15,
        )


def verify_eco_closed_loop(
    ir: HardwareIR,
    plan: EcoPlan,
    *,
    wifi_enabled: bool = False,
) -> tuple[HardwareIR, LintResult]:
    """Apply ECO plan to IR and re-run deterministic linter to prove violation convergence."""
    patched_ir = apply_eco_plan_to_ir(ir, plan)
    after_lint = lint_hardware_ir(patched_ir, mcu=plan.mcu, wifi_enabled=wifi_enabled)
    return patched_ir, after_lint
