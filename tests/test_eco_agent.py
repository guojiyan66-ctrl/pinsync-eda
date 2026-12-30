"""Unit tests for ECO planner, safety guardrails, LLM JSON extraction, and closed-loop agent (G5 & G6)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pinsync_eda.agent_loop import run_agent_fix
from pinsync_eda.eco_planner import build_eco_plan, generate_lceda_eco_script, verify_eco_closed_loop
from pinsync_eda.extractors import extract_eprj3
from pinsync_eda.linter import lint_hardware_ir
from pinsync_eda.llm_client import extract_json_object

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestEcoAndAgent(unittest.TestCase):
    def test_llm_guardrail_rejects_unsafe_hallucinated_pins(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case3_esp32_traps" / "project.eprj3")
        before = lint_hardware_ir(ir, wifi_enabled=True)
        self.assertEqual(before.error_count, 3)
        self.assertEqual(before.warning_count, 2)

        # Simulate a hallucinating LLM proposing Flash pin GPIO6, input-only GPIO35, and ADC2 GPIO2
        bad_llm = {
            "pin_remaps": [
                {"target_net": "STATUS_LED_CTRL", "new_gpio": "GPIO35", "reason": "bad input-only"},
                {"target_net": "RELAY_DRIVE", "new_gpio": "GPIO6", "reason": "bad flash pin"},
                {"target_net": "VBAT_ADC", "new_gpio": "GPIO2", "reason": "bad adc2+strapping"},
            ],
            "add_pullups": [{"target_net": "I2C_SDA"}, {"target_net": "I2C_SCL"}],
        }
        plan = build_eco_plan(ir, before, llm_proposals=bad_llm, wifi_enabled=True)
        self.assertEqual(len(plan.rejected_proposals), 3)
        self.assertEqual(len(plan.actions), 5)  # 3 safe remaps + 2 I2C pull-ups

        _patched_ir, after = verify_eco_closed_loop(ir, plan, wifi_enabled=True)
        self.assertTrue(after.passed, msg=after.to_markdown())
        self.assertEqual(after.error_count, 0)
        self.assertEqual(after.warning_count, 0)

        script = generate_lceda_eco_script(plan)
        self.assertIn("sch_PrimitiveComponent.getAll('part')", script)
        self.assertIn("normalizePinGpio", script)
        self.assertIn("removeWiresAndLabelsOnPin", script)
        self.assertIn("sch_SourcePrimitiveWire.remove", script)
        self.assertIn("sch_SourcePin.setNoConnect", script)
        self.assertIn("estimateLabelWidth", script)
        self.assertNotIn("net: '3V3' }", script)
        self.assertIn("sch_SourcePin.getGeometry", script)
        self.assertIn("waitForAllDocsConsistent", script)
        self.assertIn("sch_Drc.check(true, false, true)", script)

    def test_closed_loop_agent_fix_converges_case3(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case3_esp32_traps" / "project.eprj3")
        with tempfile.TemporaryDirectory() as tmpdir:
            rep = run_agent_fix(ir, out_dir=tmpdir, wifi_enabled=True)
            self.assertTrue(rep.converged)
            self.assertEqual(rep.before_lint_errors, 3)
            self.assertEqual(rep.before_lint_warnings, 2)
            self.assertEqual(rep.after_lint_errors, 0)
            self.assertEqual(rep.after_lint_warnings, 0)
            self.assertTrue(Path(rep.eco_script_path).is_file())
            self.assertTrue((Path(tmpdir) / "patched_ir.json").is_file())
            self.assertTrue((Path(tmpdir) / "agent_fix_report.json").is_file())

    def test_extract_json_object_handles_fenced_and_mixed_output(self) -> None:
        raw = 'Here is the plan:\n```json\n{"root_cause": "pin swap", "pin_remaps": []}\n```\nDone.'
        parsed = extract_json_object(raw)
        self.assertEqual(parsed, {"root_cause": "pin swap", "pin_remaps": []})


if __name__ == "__main__":
    unittest.main()
