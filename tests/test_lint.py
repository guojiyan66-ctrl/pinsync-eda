"""Unit tests for deterministic MCU hardware constraint linter (G2)."""

from __future__ import annotations

from pathlib import Path
import unittest

from pinsync_eda.extractors import extract_eprj3
from pinsync_eda.linter import lint_hardware_ir

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestMcuLinter(unittest.TestCase):
    def test_case1_clean_esp32_passes_with_zero_false_positives(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case1_lx_player_esp32" / "project.eprj3")
        res = lint_hardware_ir(ir)
        self.assertEqual(res.mcu, "esp32-wroom-32")
        self.assertTrue(res.passed, msg=res.to_markdown())
        self.assertEqual(res.error_count, 0)
        self.assertEqual(res.warning_count, 0)

    def test_case3_esp32_traps_all_four_hazards_detected(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case3_esp32_traps" / "project.eprj3")
        res = lint_hardware_ir(ir, wifi_enabled=True)
        self.assertFalse(res.passed)
        codes = {f.code for f in res.findings}
        self.assertIn("MCU_INPUT_ONLY_OUTPUT_MISUSE", codes)
        self.assertIn("MCU_STRAPPING_PIN_CONFLICT", codes)
        self.assertIn("MCU_ADC2_WIFI_CONFLICT", codes)
        self.assertIn("I2C_MISSING_PULLUP", codes)
        # Ensure dynamic safe replacement GPIOs do not collide with already-used pins
        self.assertTrue(res.available_safe_gpios)
        self.assertTrue(set(res.available_safe_gpios).isdisjoint(set(res.used_gpios)))

    def test_case4_stm32_with_pullups_passes_cleanly(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case4_stm32_sensor" / "project.eprj3")
        res = lint_hardware_ir(ir)
        self.assertEqual(res.mcu, "stm32f103c8t6")
        self.assertTrue(res.passed, msg=res.to_markdown())
        self.assertEqual(res.error_count, 0)
        self.assertEqual(res.warning_count, 0)


if __name__ == "__main__":
    unittest.main()
