"""Unit tests for Code-to-Schematic synthesis (`pinsync synth-sch`)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pinsync_eda.diff_engine import diff_schematic_and_firmware
from pinsync_eda.ir import HardwareIR
from pinsync_eda.rules_loader import load_drafting_standards
from pinsync_eda.synth_sch import plan_layout_slots, synthesize_schematic_from_firmware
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

    def test_dynamic_row_grid_layout_weather_station_and_music_player(self) -> None:
        # 1. Weather Station: 3 top modules + 4 bottom modules (center MCU column splits into 2 halves with 20u gutter)
        ws_fw = REPO_ROOT / "examples" / "case6_esp32_weather_station" / "weather_station.h"
        with tempfile.TemporaryDirectory() as tmpdir:
            rep = synthesize_schematic_from_firmware(ws_fw, out_dir=tmpdir, project_name="WeatherStation")
            self.assertTrue(rep.converged)
            slots = plan_layout_slots(rep.blocks, mcu=rep.mcu)
            top = [s for s in slots if s.row == 0]
            bot = [s for s in slots if s.row == 1]
            self.assertEqual(len(top), 3)
            self.assertEqual(len(bot), 4)
            # Outer margins flush across both rows
            self.assertEqual(top[0].min_x, 45)
            self.assertEqual(top[-1].max_x, 1135)
            self.assertEqual(bot[0].min_x, 45)
            self.assertEqual(bot[-1].max_x, 1135)
            # Exact 20u horizontal gutters in both rows
            for row in (top, bot):
                for a, b in zip(row, row[1:]):
                    self.assertEqual(b.min_x - a.max_x, 20)
            # Strict A4 title-block clearance (Y >= 205 above Y=190 title block)
            for s in slots:
                if s.max_x >= 460:
                    self.assertGreaterEqual(s.min_y, 205)
            # Cross-row column snapping: Col 0 and Col 2 flush; Col 1 split into bot[1] & bot[2]
            self.assertEqual((bot[0].min_x, bot[0].max_x), (top[0].min_x, top[0].max_x))
            self.assertEqual(bot[1].min_x, top[1].min_x)
            self.assertEqual(bot[2].max_x, top[1].max_x)
            self.assertEqual((bot[3].min_x, bot[3].max_x), (top[2].min_x, top[2].max_x))

        # 2. Music Player (Case 1): 3 top + 3 bottom flush 1-to-1 columns
        mp_fw = REPO_ROOT / "examples" / "case1_lx_player_esp32" / "firmware"
        with tempfile.TemporaryDirectory() as tmpdir:
            rep = synthesize_schematic_from_firmware(mp_fw, out_dir=tmpdir, project_name="MusicPlayer")
            slots = plan_layout_slots(rep.blocks, mcu=rep.mcu)
            top = [s for s in slots if s.row == 0]
            bot = [s for s in slots if s.row == 1]
            self.assertEqual(len(top), 3)
            self.assertEqual(len(bot), 3)
            for t, b in zip(top, bot):
                self.assertEqual((b.min_x, b.max_x), (t.min_x, t.max_x))

    def test_dual_i2c_oled_and_bme280_coexist(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fw = Path(tmpdir) / "dual_i2c.h"
            fw.write_text(
                "// ESP32 + SSD1306 OLED + BME280 sensor\n"
                "#define I2C_SDA_PIN 21\n"
                "#define I2C_SCL_PIN 22\n"
                "#define STATUS_LED_PIN 25\n",
                encoding="utf-8",
            )
            rep = synthesize_schematic_from_firmware(fw, out_dir=Path(tmpdir) / "out", project_name="DualI2C")
            self.assertTrue(rep.converged)
            kinds = [b.kind for b in rep.blocks]
            self.assertIn("i2c_bme280", kinds)
            self.assertIn("i2c_oled_hdr", kinds)


if __name__ == "__main__":
    unittest.main()
