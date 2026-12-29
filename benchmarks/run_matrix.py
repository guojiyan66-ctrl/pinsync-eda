"""Unified multi-vendor benchmark runner for PinSync-EDA (G6).

Evaluates the exact same 5 test cases (Case 1 - Case 5) across:
- Deterministic baseline (`--deterministic`, works offline with zero API keys), AND/OR
- Every configured LLM vendor whose API key environment variable is present.

Outputs:
- Per-vendor machine-readable logs under `benchmarks/runs/<timestamp>/`
- Contest-ready Markdown summary table (`benchmarks/RESULTS.md`) citing exact
  model names, versions, run commands, pass rates, latency, and convergence.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from pinsync_eda.agent_loop import run_agent_fix
from pinsync_eda.bsp_gen import generate_bsp
from pinsync_eda.diff_engine import diff_schematic_and_firmware
from pinsync_eda.extractors import extract_eprj3
from pinsync_eda.linter import lint_hardware_ir
from pinsync_eda.llm_client import ProviderConfig


def run_five_cases(provider: ProviderConfig | None, *, verify_compile: bool = False) -> dict[str, Any]:
    """Execute the canonical 5-case evaluation suite under a single provider (or deterministic)."""
    label = f"{provider.vendor} ({provider.model})" if provider else "Deterministic Engine Baseline"
    results: dict[str, Any] = {
        "vendor": provider.vendor if provider else "Deterministic",
        "model": provider.model if provider else "pinsync-core-0.1.0",
        "protocol": provider.protocol if provider else "deterministic",
        "cases": {},
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)

        # Case 1: Normal ESP32 multi-bus board (extract + lint 0 err + diff 0 err + BSP gen)
        ir1 = extract_eprj3(REPO_ROOT / "examples" / "case1_lx_player_esp32" / "project.eprj3")
        l1 = lint_hardware_ir(ir1)
        d1 = diff_schematic_and_firmware(ir1, REPO_ROOT / "examples" / "case1_lx_player_esp32" / "firmware")
        b1 = generate_bsp(ir1, tmp / "case1_bsp", verify=verify_compile)
        c1_ok = (
            len(ir1.components) == 5
            and l1.passed
            and l1.warning_count == 0
            and d1.passed
            and d1.matched_count == 12
            and (b1.compile_passed is not False)
        )
        results["cases"]["case1_esp32_normal"] = {
            "passed": c1_ok,
            "components": len(ir1.components),
            "lint_errors": l1.error_count,
            "diff_errors": d1.error_count,
            "bsp_compiled": b1.compile_passed,
        }

        # Case 2: Abnormal pin drift (4 PIN_SWAP detected + closed-loop firmware fix -> 0 errors)
        r2 = run_agent_fix(
            ir1,
            out_dir=tmp / "case2_fix",
            firmware_path=REPO_ROOT / "examples" / "case2_pin_mismatch" / "firmware",
            provider=provider,
        )
        c2_ok = r2.before_diff_errors == 4 and r2.after_diff_errors == 0 and r2.converged
        results["cases"]["case2_pin_mismatch_heal"] = {
            "passed": c2_ok,
            "before_diff_errors": r2.before_diff_errors,
            "after_diff_errors": r2.after_diff_errors,
            "fixes_applied": len(r2.firmware_fixes_applied),
        }

        # Case 3: Abnormal ESP32 traps (4 hazards detected + ECO plan/script -> re-lint 0 err & 0 warn)
        ir3 = extract_eprj3(REPO_ROOT / "examples" / "case3_esp32_traps" / "project.eprj3")
        r3 = run_agent_fix(
            ir3,
            out_dir=tmp / "case3_fix",
            wifi_enabled=True,
            provider=provider,
            verify_bsp=verify_compile,
        )
        c3_ok = (
            r3.before_lint_errors == 3
            and r3.before_lint_warnings == 2
            and r3.after_lint_errors == 0
            and r3.after_lint_warnings == 0
            and bool(r3.eco_script_path)
            and r3.converged
            and not r3.llm_error
        )
        results["cases"]["case3_esp32_traps_eco"] = {
            "passed": c3_ok,
            "before_errors": r3.before_lint_errors,
            "before_warnings": r3.before_lint_warnings,
            "after_errors": r3.after_lint_errors,
            "after_warnings": r3.after_lint_warnings,
            "llm_rounds": r3.llm_rounds,
            "llm_latency_s": r3.llm_latency_s,
            "llm_rejected": len(r3.llm_rejected_proposals),
            "llm_error": r3.llm_error,
            "eco_actions": len(r3.eco_plan.get("actions", [])),
        }

        # Case 4: Cross-MCU STM32F103C8T6 normal board
        ir4 = extract_eprj3(REPO_ROOT / "examples" / "case4_stm32_sensor" / "project.eprj3")
        l4 = lint_hardware_ir(ir4)
        b4 = generate_bsp(ir4, tmp / "case4_bsp", verify=False)
        c4_ok = l4.mcu == "stm32f103c8t6" and l4.passed and l4.warning_count == 0 and b4.signal_count == 2
        results["cases"]["case4_stm32_cross_mcu"] = {
            "passed": c4_ok,
            "mcu": l4.mcu,
            "lint_errors": l4.error_count,
            "signal_count": b4.signal_count,
        }

        # Case 5: Corrupted/incomplete .eprj3 robustness (no crash, structured diagnostics)
        ir5 = extract_eprj3(REPO_ROOT / "examples" / "case5_corrupted_eprj3" / "project.eprj3")
        diag_codes = {d.code for d in ir5.diagnostics}
        c5_ok = {"EPRJ3_MISSING_MANIFEST", "EPRJ3_MALFORMED_RECORD", "EPRJ3_MISSING_DESIGNATOR"}.issubset(diag_codes)
        results["cases"]["case5_corrupted_robustness"] = {
            "passed": c5_ok,
            "diagnostic_codes": sorted(diag_codes),
        }

    passed_count = sum(1 for c in results["cases"].values() if c["passed"])
    results["passed_cases"] = passed_count
    results["total_cases"] = len(results["cases"])
    results["all_passed"] = passed_count == len(results["cases"])
    results["label"] = label
    return results


def render_markdown_report(runs: list[dict[str, Any]], timestamp: str, command_used: str) -> str:
    lines = [
        "# PinSync-EDA 多厂商模型统一评测报告（G6）",
        "",
        f"> 生成时间（UTC）：`{timestamp}`  ",
        f"> 复现命令：`{command_used}`  ",
        "> 评测标准：使用**同一代码版本**与**同一组 5 个标准测试案例（Case 1–Case 5）**，按厂商逐一实测。",
        "",
        "| 厂商 | 模型名称 / 版本 | Case 1 (正常ESP32) | Case 2 (错配自愈) | Case 3 (陷阱ECO) | Case 4 (STM32) | Case 5 (残缺鲁棒) | 总通过 | Case 3 耗时 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in runs:
        cs = r["cases"]
        icon = lambda k: "✅" if cs[k]["passed"] else "❌"
        lat = f"{cs['case3_esp32_traps_eco']['llm_latency_s']}s" if r["protocol"] != "deterministic" else "—"
        lines.append(
            f"| **{r['vendor']}** | `{r['model']}` | {icon('case1_esp32_normal')} | "
            f"{icon('case2_pin_mismatch_heal')} | {icon('case3_esp32_traps_eco')} | "
            f"{icon('case4_stm32_cross_mcu')} | {icon('case5_corrupted_robustness')} | "
            f"**{r['passed_cases']}/{r['total_cases']}** | {lat} |"
        )
    lines.extend(
        [
            "",
            "## 如何新增并验证更多厂商模型",
            "",
            "1. 复制 `benchmarks/providers.example.json` 并按需补充模型名称；",
            "2. 在环境变量中设置对应厂商 API Key（如 `GEMINI_API_KEY`、`DEEPSEEK_API_KEY`、`DASHSCOPE_API_KEY` 等）；",
            "3. 运行 `python benchmarks/run_matrix.py --config benchmarks/providers.example.json --verify-compile`，脚本将自动跳过未设密钥的厂商，并对全部已配置厂商输出完整实测日志与本报告。",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run PinSync-EDA 5-case benchmark across LLM vendors")
    parser.add_argument("--config", default=str(REPO_ROOT / "benchmarks" / "providers.example.json"))
    parser.add_argument("--deterministic", action="store_true", help="Include offline deterministic baseline run")
    parser.add_argument("--verify-compile", action="store_true", help="Also run real arduino-cli compile check")
    parser.add_argument("--out-md", default=str(REPO_ROOT / "benchmarks" / "RESULTS.md"))
    args = parser.parse_args()

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = REPO_ROOT / "benchmarks" / "runs" / ts
    run_dir.mkdir(parents=True, exist_ok=True)

    runs: list[dict[str, Any]] = []
    if args.deterministic:
        res = run_five_cases(None, verify_compile=args.verify_compile)
        runs.append(res)
        (run_dir / "deterministic.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")

    cfg_path = Path(args.config)
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        for item in cfg.get("providers", []):
            prov = ProviderConfig(
                vendor=item["vendor"],
                protocol=item["protocol"],
                model=item["model"],
                base_url=item["base_url"],
                api_key_env=item["api_key_env"],
            )
            if not prov.resolve_api_key():
                continue
            res = run_five_cases(prov, verify_compile=args.verify_compile)
            runs.append(res)
            safe_name = prov.vendor.lower().replace(" ", "_")
            (run_dir / f"{safe_name}.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")

    if not runs:
        print("No API keys configured; running deterministic baseline automatically.")
        res = run_five_cases(None, verify_compile=args.verify_compile)
        runs.append(res)
        (run_dir / "deterministic.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")

    cmd_str = "python benchmarks/run_matrix.py --deterministic" + (" --verify-compile" if args.verify_compile else "")
    md = render_markdown_report(runs, ts, cmd_str)
    Path(args.out_md).write_text(md, encoding="utf-8")
    print(md)
    return 0 if all(r["all_passed"] for r in runs) else 1


if __name__ == "__main__":
    raise SystemExit(main())
