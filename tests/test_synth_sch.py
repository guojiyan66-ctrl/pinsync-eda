"""Unit tests for Code-to-Schematic synthesis (`pinsync synth-sch`)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pinsync_eda.diff_engine import diff_schematic_and_firmware
from pinsync_eda.ir import HardwareIR
from pinsync_eda.rules_loader import load_drafting_standards
from pinsync_eda.synth_sch import synthesize_schematic_from_firmware
from pinsync_eda.tidy_sch import _compare_electrical_connectivity, generate_tidy_lceda_script

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestSynthSchematic(unittest.TestCase):
    def test_synth_from_case1_music_player_firmware(self) -> None:
        fw_dir = REPO_ROOT / "examples" / "case1_lx_player_esp32" / "firmware"
        with tempfile.TemporaryDirectory() as tmpdir:
            rep = synthesize_schematic_from_firmware(
                fw_dir,
                out_dir=tmpdir,
                project_name="MusicPlayer",
            )
            self.assertTrue(rep.converged)
            self.assertEqual(rep.mcu, "esp32-wroom-32")
            self.assertEqual(rep.signal_count, 12)
            self.assertEqual(rep.ir_lint_errors, 0)
            self.assertEqual(rep.ir_lint_warnings, 0)
            self.assertEqual(len(rep.auto_remaps), 0)

            kinds = {b.kind for b in rep.blocks}
            self.assertIn("mcu_min_sys", kinds)
            self.assertIn("i2c_pullups", kinds)
            self.assertIn("i2c_oled_hdr", kinds)
            self.assertIn("spi_hdr", kinds)
            self.assertIn("i2s_hdr", kinds)
            self.assertIn("encoder_hdr", kinds)

            # Synthesized IR must match source firmware with 0 diff errors
            ir = HardwareIR.load(rep.ir_path)
            diff = diff_schematic_and_firmware(ir, fw_dir)
            self.assertTrue(diff.passed, msg=diff.to_markdown())
            self.assertEqual(diff.matched_count, 12)

            script = Path(rep.script_path).read_text(encoding="utf-8")
            self.assertIn("sch_SourcePrimitiveComponent.add", script)
            self.assertIn("sch_SourcePin.setNoConnect", script)
            self.assertIn("estimateLabelWidth", script)
            self.assertNotIn("line, net", script)
            self.assertIn("waitForAllDocsConsistent", script)
            self.assertIn("sch_Drc.check(true, false, true)", script)

    def test_synth_auto_fixes_unsafe_firmware_pins(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_fw = Path(tmpdir) / "bad_pins.h"
            bad_fw.write_text(
                "#define STATUS_LED_PIN 34\n"
                "#define RELAY_PIN 12\n"
                "#define VBAT_ADC_PIN 4\n"
                "#define I2C_SDA 21\n"
                "#define I2C_SCL 22\n",
                encoding="utf-8",
            )
            out_dir = Path(tmpdir) / "out"
            rep = synthesize_schematic_from_firmware(
                bad_fw,
                out_dir=out_dir,
                project_name="SafeNode",
                wifi_enabled=True,
                auto_fix_pins=True,
            )
            self.assertTrue(rep.converged)
            self.assertEqual(rep.ir_lint_errors, 0)
            self.assertEqual(rep.ir_lint_warnings, 0)
            self.assertEqual(len(rep.auto_remaps), 3)
            remapped = {r.signal: r.new_gpio for r in rep.auto_remaps}
            self.assertNotEqual(remapped["STATUS_LED"], "GPIO34")
            self.assertNotEqual(remapped["RELAY"], "GPIO12")
            self.assertIn(remapped["VBAT_ADC"], {"GPIO32", "GPIO33", "GPIO34", "GPIO35", "GPIO36", "GPIO39"})

    def test_drafting_standards_ruleset_loads(self) -> None:
        std = load_drafting_standards()
        self.assertTrue(std["grid"]["enforce_10_grid"])
        self.assertTrue(std["net_naming"]["single_source_naming"])
        self.assertGreater(std["label_clearance"]["char_width_units"], 0)

    def test_tidy_script_and_connectivity_equivalence(self) -> None:
        from pinsync_eda.extractors import parse_protel2_netlist

        script = generate_tidy_lceda_script()
        self.assertIn("estimateLabelWidth", script)
        self.assertIn("updateNetLabel", script)
        self.assertIn("sch_Drc.check(true, false, true)", script)
        ir555 = parse_protel2_netlist(REPO_ROOT / "examples" / "case0_555_breathing_led" / "LiIon_555_BreathingLED.net")
        self.assertEqual(_compare_electrical_connectivity(ir555, ir555), [])


if __name__ == "__main__":
    unittest.main()
