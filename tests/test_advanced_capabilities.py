"""Unit tests for PinSync-EDA advanced upgrades:
1. STM32F103C8T6 & RP2040 multi-MCU + SWD + NPN S8050 actuator driver synthesis.
2. Native offline `.esch2` 2D geometric Union-Find connectivity extraction (T-junctions + NetFlags).
3. Universal `pinsync tidy --relayout` modular two-row A4 grid planner & script generator.
4. CLI `--page`, `--relayout`, and `mcp` subcommands.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from pinsync_eda.cli import build_parser
from pinsync_eda.diff_engine import diff_schematic_and_firmware
from pinsync_eda.extractors import extract_eprj3, parse_protel2_netlist
from pinsync_eda.ir import HardwareIR
from pinsync_eda.synth_sch import plan_layout_slots, synthesize_schematic_from_firmware
from pinsync_eda.tidy_sch import generate_relayout_lceda_script, plan_relayout_from_ir

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestAdvancedCapabilities(unittest.TestCase):
    def test_stm32f103_synthesis_with_swd_and_npn_relay_driver(self) -> None:
        fw = REPO_ROOT / "examples" / "case7_stm32_smart_controller" / "stm32_controller.h"
        with tempfile.TemporaryDirectory() as tmpdir:
            rep = synthesize_schematic_from_firmware(fw, out_dir=Path(tmpdir) / "out", project_name="Stm32Node")
            self.assertTrue(rep.converged)
            self.assertEqual(rep.mcu, "stm32f103c8t6")
            self.assertEqual(rep.ir_lint_errors, 0)
            self.assertEqual(rep.ir_lint_warnings, 0)
            kinds = [b.kind for b in rep.blocks]
            self.assertIn("swd_hdr", kinds)
            self.assertIn("actuator_driver", kinds)
            self.assertIn("i2c_bme280", kinds)
            self.assertIn("i2c_oled_hdr", kinds)
            self.assertIn("led", kinds)

            ir = HardwareIR.load(rep.ir_path)
            diff = diff_schematic_and_firmware(ir, fw)
            self.assertTrue(diff.passed, msg=diff.to_markdown())
            self.assertEqual(diff.matched_count, 4)

            script = Path(rep.script_path).read_text(encoding="utf-8")
            self.assertIn("STM32F103C8T6", script)
            self.assertIn("C8734", script)
            self.assertIn("NPN_S8050", script)
            self.assertIn("DIODE_SS14", script)
            self.assertIn("C2480", script)
            self.assertIn("BOOT0", script)
            self.assertIn("parentId", script)
            self.assertIn("swd_hdr", script)
            # Verify IR contains both SS14 flyback diode and STM32 BOOT0 10k pull-down
            comp_des = {c.designator: c for c in ir.components}
            self.assertIn("D1", comp_des)
            self.assertEqual(comp_des["D1"].device, "SS14")
            self.assertIn("R2", comp_des)
            boot0_nets = [n for n in ir.nets if n.name == "BOOT0"]
            self.assertEqual(len(boot0_nets), 1)
            self.assertEqual({e.designator for e in boot0_nets[0].endpoints}, {"U1", "R2"})

    def test_rp2040_synthesis_with_swd_and_buzzer_driver(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fw = Path(tmpdir) / "pico_node.h"
            fw.write_text(
                "// RP2040 + OLED + Buzzer\n"
                "#define OLED_SDA_PIN GP4\n"
                "#define OLED_SCL_PIN GP5\n"
                "#define BUZZER_PIN GP15\n",
                encoding="utf-8",
            )
            rep = synthesize_schematic_from_firmware(fw, out_dir=Path(tmpdir) / "out", project_name="PicoNode")
            self.assertTrue(rep.converged)
            self.assertEqual(rep.mcu, "rp2040")
            kinds = [b.kind for b in rep.blocks]
            self.assertIn("swd_hdr", kinds)
            self.assertIn("actuator_driver", kinds)
            self.assertIn("i2c_oled_hdr", kinds)

            ir = HardwareIR.load(rep.ir_path)
            diff = diff_schematic_and_firmware(ir, fw)
            self.assertTrue(diff.passed, msg=diff.to_markdown())
            self.assertEqual(diff.matched_count, 3)

    def test_weather_station_upgrades_buzzer_to_npn_driver_preserving_grid(self) -> None:
        ws_fw = REPO_ROOT / "examples" / "case6_esp32_weather_station" / "weather_station.h"
        with tempfile.TemporaryDirectory() as tmpdir:
            rep = synthesize_schematic_from_firmware(ws_fw, out_dir=tmpdir, project_name="WeatherStation")
            self.assertTrue(rep.converged)
            kinds = [b.kind for b in rep.blocks]
            self.assertIn("actuator_driver", kinds)
            slots = plan_layout_slots(rep.blocks, mcu=rep.mcu)
            top = [s for s in slots if s.row == 0]
            bot = [s for s in slots if s.row == 1]
            self.assertEqual(len(top), 3)
            self.assertEqual(len(bot), 4)
            # Still maintains exact 20u gutters & flush cross-row column snapping
            self.assertEqual((bot[0].min_x, bot[0].max_x), (top[0].min_x, top[0].max_x))
            self.assertEqual(bot[1].min_x, top[1].min_x)
            self.assertEqual(bot[2].max_x, top[1].max_x)
            self.assertEqual((bot[3].min_x, bot[3].max_x), (top[2].min_x, top[2].max_x))

    def test_esch2_geometric_union_find_connectivity(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            proj = Path(tmpdir) / "geo_board.eprj3"
            proj.mkdir()
            (proj / "project.json").write_text(
                json.dumps({"friendlyName": "GeoBoard", "editorVersion": "4.1.148"}),
                encoding="utf-8",
            )
            # Pure geometric .esch2 (NO .net file, NO NET_LINK!):
            # U1.1 (100,100) --wire--> (150,100) --T-junction--> R1.1 (150,130) + NetLabel I2C_SDA at (180,100)
            # U1.2 (100,80)  --wire--> (100,50) + NETFLAG GND at (100,50)
            # R1.2 (150,170) --wire--> (150,200) + NETFLAG 3V3 at (150,200)
            # Unnamed point-to-point net between R2.1 (300,100) and LED1.2 (350,100)
            records = [
                ["COMPONENT", "c1", "ESP32-WROOM-32E"],
                ["ATTR", "a1", "c1", "Designator", "U1"],
                ["COMPONENT", "c2", "R0805"],
                ["ATTR", "a2", "c2", "Designator", "R1"],
                ["ATTR", "a3", "c2", "Value", "4.7kOhm"],
                ["COMPONENT", "c3", "R0805"],
                ["ATTR", "a4", "c3", "Designator", "R2"],
                ["COMPONENT", "c4", "LED0805"],
                ["ATTR", "a5", "c4", "Designator", "LED1"],
                ["PIN", "c1", "33", "IO21", 100, 100],
                ["PIN", "c1", "1", "GND", 100, 80],
                ["PIN", "c2", "1", "1", 150, 130],
                ["PIN", "c2", "2", "2", 150, 170],
                ["PIN", "c3", "1", "1", 300, 100],
                ["PIN", "c4", "2", "+", 350, 100],
                # Main horizontal wire with T-junction at midpoint (150,100)
                ["WIRE", "w1", [100, 100, 180, 100]],
                ["WIRE", "w2", [150, 100, 150, 130]],
                ["NETLABEL", "I2C_SDA", 180, 100],
                ["WIRE", "w3", [100, 80, 100, 50]],
                ["NETFLAG", "GND", 100, 50],
                ["WIRE", "w4", [150, 170, 150, 200]],
                ["NETFLAG", "3V3", 150, 200],
                ["WIRE", "w5", [300, 100, 350, 100]],
            ]
            (proj / "sheet1.esch2").write_text(
                "\n".join(json.dumps(r) for r in records) + "\n",
                encoding="utf-8",
            )
            ir = extract_eprj3(proj)
            self.assertTrue(ir.metadata.get("geometryConnectivitySolved"))
            nets_by_name = {n.name: {(e.designator, e.pin_number) for e in n.endpoints} for n in ir.nets}
            self.assertIn("I2C_SDA", nets_by_name)
            self.assertEqual(nets_by_name["I2C_SDA"], {("U1", "33"), ("R1", "1")})
            self.assertEqual(nets_by_name["GND"], {("U1", "1")})
            self.assertEqual(nets_by_name["3V3"], {("R1", "2")})
            # Unnamed point-to-point net between R2.1 and LED1.2 resolved to auto $1N*
            unnamed = [eps for name, eps in nets_by_name.items() if name.startswith("$1N")]
            self.assertEqual(unnamed, [{("R2", "1"), ("LED1", "2")}])

    def test_relayout_planner_and_script_on_real_555_netlist(self) -> None:
        ir555 = parse_protel2_netlist(
            REPO_ROOT / "examples" / "case0_555_breathing_led" / "LiIon_555_BreathingLED.net"
        )
        plan = plan_relayout_from_ir(ir555)
        modules = plan["modules"]
        self.assertGreaterEqual(len(modules), 3)
        # Every component from the 555 board must appear in exactly one module
        planned_des = [d for m in modules for d in m["designators"]]
        self.assertEqual(sorted(planned_des), sorted(c.designator for c in ir555.components))
        # Every module respects A4 title-block clearance (Y >= 205) and non-overlapping 20u gutters
        for m in modules:
            tb = m["targetBox"]
            self.assertGreaterEqual(tb["minY"], 205)
            self.assertGreaterEqual(tb["minX"], 45)
            self.assertLessEqual(tb["maxX"], 1135)
        # Script embeds RELAYOUT_PLAN and calls both attribute clearance and modular framing + A4 boundary guard
        js = generate_relayout_lceda_script(ir555, page_name="Page1")
        self.assertIn("RELAYOUT_PLAN", js)
        self.assertIn("repositionCollidingComponentAttributes", js)
        self.assertIn("drawModularCircuitFrames", js)
        self.assertIn("a4SafeMaxX", js)
        self.assertIn("sch_PrimitiveComponent.modify", js)

    def test_cli_accepts_mcp_page_and_relayout_flags(self) -> None:
        parser = build_parser()
        ns_mcp = parser.parse_args(["mcp"])
        self.assertEqual(ns_mcp.command, "mcp")
        ns_tidy = parser.parse_args(["tidy", "--project", "555", "--page", "P1", "--relayout", "--out", "tmp/t"])
        self.assertTrue(ns_tidy.relayout)
        self.assertEqual(ns_tidy.page, "P1")
        ns_ext = parser.parse_args(["extract", "--live", "--page", "Sheet2"])
        self.assertEqual(ns_ext.page, "Sheet2")


if __name__ == "__main__":
    unittest.main()
