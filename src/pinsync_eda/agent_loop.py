"""Closed-loop AI Agent orchestrator for hardware/firmware self-healing (G5).

Workflow:
  1. Run deterministic lint (G2) and optional firmware diff (G3).
  2. If a provider is configured, prompt the LLM with structured context and
     validate every proposed pin remap through deterministic safety guardrails,
     feeding rejection reasons back for up to `max_rounds` self-correction turns.
  3. Apply verified firmware patches (on a target copy or in-place) and/or build
     + verify the JLCEDA Source API ECO script.
  4. Re-run lint, diff, and optional BSP compile verification to prove 0 errors.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import shutil
from typing import Any

from pinsync_eda.bsp_gen import generate_bsp
from pinsync_eda.diff_engine import apply_firmware_pin_fixes, diff_schematic_and_firmware
from pinsync_eda.eco_planner import (
    EcoPlan,
    build_eco_plan,
    execute_lceda_eco_script,
    generate_lceda_eco_script,
    verify_eco_closed_loop,
)
from pinsync_eda.extractors.lceda_cli import extract_live_session
from pinsync_eda.ir import HardwareIR
from pinsync_eda.linter import LintResult, lint_hardware_ir
from pinsync_eda.llm_client import LlmResponse, ProviderConfig, call_llm

SYSTEM_PROMPT = """You are PinSync-EDA, an expert embedded hardware & JLCEDA Pro engineer.
You receive deterministic schematic lint findings and/or firmware pin diff discrepancies.
Return ONLY a single valid JSON object matching this exact schema:
{
  "root_cause": "concise summary of hardware/firmware defects",
  "pin_remaps": [
    {"target_net": "NET_NAME", "new_gpio": "GPIO13", "reason": "why this pin is safe"}
  ],
  "add_pullups": [
    {"target_net": "I2C_SDA", "value": "4.7kOhm", "reason": "I2C requires external pull-up"}
  ],
  "firmware_fix_strategy": "update_firmware_to_match_schematic | update_schematic | none"
}
Rules:
1. NEVER choose a GPIO listed in `used_gpios`.
2. For output/LED/relay/bus signals on ESP32, choose ONLY from `available_safe_gpios`.
3. For ADC signals when `wifi_enabled` is true on ESP32, choose ONLY an unused ADC1 pin (GPIO32, GPIO33, GPIO34, GPIO35, GPIO36, GPIO39).
4. Every missing I2C pull-up finding must appear in `add_pullups`.
"""


@dataclass
class AgentFixReport:
    project_name: str
    mcu: str
    mode: str  # deterministic | llm:<vendor>/<model>
    before_lint_errors: int = 0
    before_lint_warnings: int = 0
    after_lint_errors: int = 0
    after_lint_warnings: int = 0
    before_diff_errors: int = 0
    after_diff_errors: int = 0
    llm_rounds: int = 0
    llm_rejected_proposals: list[str] = field(default_factory=list)
    llm_latency_s: float = 0.0
    llm_error: str = ""
    eco_plan: dict[str, Any] = field(default_factory=dict)
    eco_script_path: str = ""
    live_eco_result: dict[str, Any] | None = None
    live_reverified: bool = False
    live_after_drc_count: int | None = None
    firmware_fixes_applied: list[dict[str, str]] = field(default_factory=list)
    bsp_verified: bool | None = None
    converged: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _build_user_prompt(
    ir: HardwareIR,
    lint_res: LintResult,
    diff_dict: dict[str, Any] | None,
    wifi_enabled: bool,
    feedback: list[str],
) -> str:
    context = {
        "project_name": ir.project_name,
        "mcu": lint_res.mcu,
        "wifi_enabled": wifi_enabled,
        "used_gpios": lint_res.used_gpios,
        "available_safe_gpios": lint_res.available_safe_gpios,
        "lint_findings": lint_res.to_dict()["findings"],
        "firmware_diff": diff_dict,
    }
    prompt = "Analyze the following deterministic PinSync-EDA inspection context and return the JSON fix plan:\n"
    prompt += json.dumps(context, ensure_ascii=False, indent=2)
    if feedback:
        prompt += "\n\nPrevious proposal had guardrail violations; fix ALL of them:\n- " + "\n- ".join(feedback)
    return prompt


def run_agent_fix(
    ir: HardwareIR,
    *,
    out_dir: str | Path,
    mcu: str | None = None,
    firmware_path: str | Path | None = None,
    wifi_enabled: bool = False,
    provider: ProviderConfig | None = None,
    max_rounds: int = 3,
    apply_live_eco: bool = False,
    live_session_id: str | None = None,
    project_hint: str | None = None,
    verify_bsp: bool = False,
) -> AgentFixReport:
    """Execute the full closed-loop self-healing pipeline and emit verifiable artifacts."""
    out_root = Path(out_dir)
    out_root.mkdir(parents=True, exist_ok=True)

    before_lint = lint_hardware_ir(ir, mcu=mcu, wifi_enabled=wifi_enabled)
    before_diff = diff_schematic_and_firmware(ir, firmware_path) if firmware_path else None

    mode_label = f"llm:{provider.vendor}/{provider.model}" if provider else "deterministic"
    report = AgentFixReport(
        project_name=ir.project_name,
        mcu=before_lint.mcu,
        mode=mode_label,
        before_lint_errors=before_lint.error_count,
        before_lint_warnings=before_lint.warning_count,
        before_diff_errors=before_diff.error_count if before_diff else 0,
    )

    # 1. Optional LLM reasoning loop with deterministic safety guardrails
    eco_plan: EcoPlan | None = None
    if before_lint.findings:
        feedback: list[str] = []
        if provider is not None:
            for round_idx in range(1, max_rounds + 1):
                report.llm_rounds = round_idx
                prompt = _build_user_prompt(
                    ir,
                    before_lint,
                    before_diff.to_dict() if before_diff else None,
                    wifi_enabled,
                    feedback,
                )
                llm_resp: LlmResponse = call_llm(provider, system_prompt=SYSTEM_PROMPT, user_prompt=prompt)
                report.llm_latency_s = round(report.llm_latency_s + llm_resp.latency_s, 2)
                if llm_resp.error:
                    report.llm_error = llm_resp.error
                    break
                if not llm_resp.parsed_json:
                    feedback = ["Response was not valid JSON; return ONLY a JSON object matching the schema."]
                    report.llm_rejected_proposals.append(f"Round {round_idx}: non-JSON response")
                    continue

                candidate_plan = build_eco_plan(
                    ir,
                    before_lint,
                    llm_proposals=llm_resp.parsed_json,
                    wifi_enabled=wifi_enabled,
                )
                if not candidate_plan.rejected_proposals:
                    eco_plan = candidate_plan
                    break
                feedback = list(candidate_plan.rejected_proposals)
                report.llm_rejected_proposals.extend(candidate_plan.rejected_proposals)
                eco_plan = candidate_plan  # keep safe fallback-adjusted plan

        if eco_plan is None:
            eco_plan = build_eco_plan(ir, before_lint, wifi_enabled=wifi_enabled)
    else:
        eco_plan = EcoPlan(project_name=ir.project_name, mcu=before_lint.mcu)

    report.eco_plan = eco_plan.to_dict()

    # 2. Apply ECO to IR copy, generate JLCEDA Source API script, and re-lint
    patched_ir, after_lint = verify_eco_closed_loop(ir, eco_plan, wifi_enabled=wifi_enabled)

    if eco_plan.actions:
        eco_script = generate_lceda_eco_script(eco_plan)
        script_file = out_root / "apply_eco.js"
        script_file.write_text(eco_script, encoding="utf-8")
        report.eco_script_path = str(script_file).replace("\\", "/")
        if apply_live_eco:
            live_res = execute_lceda_eco_script(
                eco_script,
                session_id=live_session_id,
                project_hint=project_hint,
            )
            report.live_eco_result = live_res
            if isinstance(live_res, dict) and live_res.get("ok"):
                val = live_res.get("value") or {}
                if isinstance(val, dict) and "drcCount" in val:
                    report.live_after_drc_count = int(val["drcCount"])
                # Re-extract the real modified schematic from JLCEDA Pro and re-lint it
                live_after_ir = extract_live_session(
                    session_id=live_session_id,
                    project_hint=project_hint,
                )
                live_after_ir.save(out_root / "live_after_ir.json")
                patched_ir = live_after_ir
                after_lint = lint_hardware_ir(live_after_ir, mcu=before_lint.mcu, wifi_enabled=wifi_enabled)
                report.live_reverified = True

    report.after_lint_errors = after_lint.error_count
    report.after_lint_warnings = after_lint.warning_count
    patched_ir.save(out_root / "patched_ir.json")

    # 3. Closed-loop firmware patch verification on a sandboxed copy inside out_dir
    if firmware_path and before_diff and not before_diff.passed:
        fw_src = Path(firmware_path)
        fw_work = out_root / "patched_firmware"
        if fw_work.exists():
            shutil.rmtree(fw_work)
        if fw_src.is_dir():
            shutil.copytree(fw_src, fw_work)
            patch_target = fw_work
        else:
            fw_work.mkdir(parents=True, exist_ok=True)
            patch_target = fw_work / fw_src.name
            shutil.copyfile(fw_src, patch_target)

        work_before = diff_schematic_and_firmware(patched_ir, patch_target)
        report.firmware_fixes_applied = apply_firmware_pin_fixes(work_before, patch_target)
        work_after = diff_schematic_and_firmware(patched_ir, patch_target)
        report.after_diff_errors = work_after.error_count
    elif before_diff:
        report.after_diff_errors = before_diff.error_count

    # 4. Optional BSP generation & real compiler verification on patched_ir
    if verify_bsp:
        bsp_res = generate_bsp(patched_ir, out_root / "bsp", mcu=before_lint.mcu, verify=True)
        report.bsp_verified = bool(bsp_res.compile_passed)

    report.converged = (
        report.after_lint_errors == 0
        and report.after_lint_warnings == 0
        and report.after_diff_errors == 0
        and (report.bsp_verified is not False)
    )
    (out_root / "agent_fix_report.json").write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report
