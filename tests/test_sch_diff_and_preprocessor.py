"""Unit tests for Module 1: Preprocessor-aware firmware parser & Semantic Schematic Diff (`pinsync sch-diff`)."""

from __future__ import annotations

import copy
from pathlib import Path
import tempfile
import unittest

from pinsync_eda.cli import build_parser
from pinsync_eda.eco_planner import apply_eco_plan_to_ir, build_eco_plan
from pinsync_eda.extractors import extract_eprj3
from pinsync_eda.firmware_parser import load_platformio_defines, parse_firmware_file, parse_firmware_path
from pinsync_eda.ir import ComponentIR, HardwareIR, NetIR, PinRef
from pinsync_eda.linter import lint_hardware_ir
from pinsync_eda.mcp_server import handle_jsonrpc_message
from pinsync_eda.sch_diff import diff_schematics

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestPreprocessorFirmwareParser(unittest.TestCase):
    def test_ifdef_elif_else_block_comments_and_line_preservation(self) -> None:
        header = """/* Multi-line header comment
 * line 2
 * line 3
 */
#ifdef BOARD_V2
#define OLED_SDA 18
#elif BOARD_REV == 3
#define OLED_SDA 17
#else
#define OLED_SDA 21
#endif
#define OLED_SCL (22)
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "board_pins.h"
            p.write_text(header, encoding="utf-8")

            # Default branch (no defines): OLED_SDA=21 at line 10, OLED_SCL=22 at line 12
            b_def = {b.symbol: (b.gpio, b.line) for b in parse_firmware_file(p)}
            self.assertEqual(b_def["OLED_SDA"], ("GPIO21", 10))
            self.assertEqual(b_def["OLED_SCL"], ("GPIO22", 12))

            # BOARD_V2 branch: OLED_SDA=18 at line 6
            b_v2 = {b.symbol: (b.gpio, b.line) for b in parse_firmware_file(p, defines=["BOARD_V2"])}
            self.assertEqual(b_v2["OLED_SDA"], ("GPIO18", 6))

            # BOARD_REV=3 branch: OLED_SDA=17 at line 8
            b_r3 = {b.symbol: (b.gpio, b.line) for b in parse_firmware_file(p, defines={"BOARD_REV": "3"})}
            self.assertEqual(b_r3["OLED_SDA"], ("GPIO17", 8))

    def test_chained_macro_aliases_enum_and_espidf(self) -> None:
        src = """
#define BASE_SDA (21)
#define OLED_SDA BASE_SDA
constexpr uint8_t ALT_SDA = OLED_SDA;

enum class BoardPins : int {
    PIN_LED = GPIO_NUM_14,
    PIN_BTN = 13,
};

i2c_config_t cfg = {
    .sda_io_num = OLED_SDA,
};
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "pins.hpp"
            p.write_text(src, encoding="utf-8")
            by_sym = {b.symbol: (b.gpio, b.style) for b in parse_firmware_file(p)}
            self.assertEqual(by_sym["OLED_SDA"], ("GPIO21", "define"))
            self.assertEqual(by_sym["ALT_SDA"], ("GPIO21", "constexpr"))
            self.assertEqual(by_sym["PIN_LED"], ("GPIO14", "enum"))
            self.assertEqual(by_sym["PIN_BTN"], ("GPIO13", "enum"))
            self.assertEqual(by_sym["SDA"], ("GPIO21", "esp_idf"))

    def test_platformio_ini_build_flags_autoload(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "platformio.ini").write_text(
                "[platformio]\ndefault_envs = esp32_v2\n\n"
                "[env:esp32_v2]\nboard = esp32dev\nbuild_flags =\n    -DBOARD_V2\n    -DLED_REV=2\n",
                encoding="utf-8",
            )
            src_dir = root / "src"
            src_dir.mkdir()
            (src_dir / "pins.h").write_text(
                "#if defined(BOARD_V2) && LED_REV == 2\n#define STATUS_LED 14\n#else\n#define STATUS_LED 34\n#endif\n",
                encoding="utf-8",
            )
            defs = load_platformio_defines(src_dir)
            self.assertEqual(defs.get("BOARD_V2"), "1")
            self.assertEqual(defs.get("LED_REV"), "2")

            bindings = parse_firmware_path(src_dir)
            self.assertEqual([(b.symbol, b.gpio) for b in bindings], [("STATUS_LED", "GPIO14")])


class TestSemanticSchematicDiff(unittest.TestCase):
    def test_bom_rewire_erc_regression_and_firmware_blast_radius(self) -> None:
        before_ir = HardwareIR(
            project_name="SensorBoard_v1",
            source_kind="test",
            source_path="rev1.eprj3",
            components=[
                ComponentIR(designator="U1", name="ESP32-WROOM-32", device="ESP32-WROOM-32", role="mcu"),
                ComponentIR(designator="R1", name="10k", device="RES", value="10k", footprint="R0805", role="passive", properties={"Supplier Part": "C17414"}),
                ComponentIR(designator="R9", name="0R", device="RES", value="0R", footprint="R0805", role="passive"),
                ComponentIR(designator="LED1", name="LED", device="LED", role="led"),
            ],
            nets=[
                NetIR(name="3V3", is_power=True, endpoints=[PinRef("U1", "2", "3V3"), PinRef("R1", "1", "1")]),
                NetIR(name="GND", is_ground=True, endpoints=[PinRef("U1", "1", "GND"), PinRef("LED1", "K", "K")]),
                NetIR(name="I2C_SDA", endpoints=[PinRef("U1", "33", "GPIO21", "GPIO21"), PinRef("R1", "2", "2")]),
                NetIR(name="STATUS_LED", endpoints=[PinRef("U1", "13", "GPIO14", "GPIO14"), PinRef("LED1", "A", "A")]),
            ],
        )

        # Rev 1.1: R1 value/LCSC updated to 4.7k/C17673, C1 added, R9 removed, I2C_SDA moved GPIO21->GPIO18,
        # and STATUS_LED accidentally moved to input-only GPIO34 (ERC regression + breaks firmware!)
        after_ir = copy.deepcopy(before_ir)
        after_ir.project_name = "SensorBoard_v1_1"
        after_ir.source_path = "rev1_1.eprj3"
        after_ir.components = [
            ComponentIR(designator="U1", name="ESP32-WROOM-32", device="ESP32-WROOM-32", role="mcu"),
            ComponentIR(designator="R1", name="4.7k", device="RES", value="4.7k", footprint="R0805", role="passive", properties={"Supplier Part": "C17673"}),
            ComponentIR(designator="C1", name="100nF", device="CAP", value="100nF", footprint="C0805", role="passive", properties={"Supplier Part": "C49678"}),
            ComponentIR(designator="LED1", name="LED", device="LED", role="led"),
        ]
        after_ir.nets = [
            NetIR(name="3V3", is_power=True, endpoints=[PinRef("U1", "2", "3V3"), PinRef("R1", "1", "1"), PinRef("C1", "1", "1")]),
            NetIR(name="GND", is_ground=True, endpoints=[PinRef("U1", "1", "GND"), PinRef("LED1", "K", "K"), PinRef("C1", "2", "2")]),
            NetIR(name="I2C_SDA", endpoints=[PinRef("U1", "30", "GPIO18", "GPIO18"), PinRef("R1", "2", "2")]),
            NetIR(name="STATUS_LED", endpoints=[PinRef("U1", "6", "GPIO34", "GPIO34"), PinRef("LED1", "A", "A")]),
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            fw_path = Path(tmpdir) / "pins.h"
            fw_path.write_text("#define I2C_SDA 21\n#define STATUS_LED 14\n", encoding="utf-8")

            report = diff_schematics(before_ir, after_ir, firmware_path=fw_path)
            self.assertTrue(report.has_changes)
            self.assertTrue(report.has_regressions)
            self.assertEqual([c["designator"] for c in report.added_components], ["C1"])
            self.assertEqual([c["designator"] for c in report.removed_components], ["R9"])
            self.assertEqual([c.designator for c in report.modified_components], ["R1"])
            self.assertEqual(report.modified_components[0].changes["value"], {"before": "10k", "after": "4.7k"})
            self.assertEqual(report.modified_components[0].changes["lcsc"], {"before": "C17414", "after": "C17673"})
            self.assertTrue(any(f["code"] == "MCU_INPUT_ONLY_OUTPUT_MISUSE" for f in report.new_lint_findings))
            self.assertEqual(len(report.newly_broken_firmware_pins), 2)

            md = report.to_markdown()
            self.assertIn("REGRESSION DETECTED", md)
            self.assertIn("Component & BOM Changes", md)
            self.assertIn("Firmware Blast-Radius Impact", md)

    def test_case3_eco_revision_shows_resolved_findings_and_mcp_tool(self) -> None:
        before_ir = extract_eprj3(REPO_ROOT / "examples" / "case3_esp32_traps" / "project.eprj3")
        lint_before = lint_hardware_ir(before_ir, wifi_enabled=True)
        plan = build_eco_plan(before_ir, lint_before, wifi_enabled=True)
        after_ir = apply_eco_plan_to_ir(before_ir, plan)

        rep = diff_schematics(before_ir, after_ir, wifi_enabled=True)
        self.assertTrue(rep.has_changes)
        self.assertFalse(rep.has_regressions)
        self.assertEqual(len(rep.new_lint_findings), 0)
        self.assertEqual(len(rep.resolved_lint_findings), 5)

        # Verify CLI parser and 10th MCP tool `pinsync_sch_diff`
        parser = build_parser()
        ns = parser.parse_args(["sch-diff", "--before", "a.json", "--after-live", "-D", "BOARD_V2", "--fail-on-regression"])
        self.assertEqual(ns.command, "sch-diff")
        self.assertEqual(ns.define, ["BOARD_V2"])
        self.assertTrue(ns.after_live)
        self.assertTrue(ns.fail_on_regression)

        with tempfile.TemporaryDirectory() as tmpdir:
            b_path = before_ir.save(Path(tmpdir) / "before.json")
            a_path = after_ir.save(Path(tmpdir) / "after.json")
            mcp_resp = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 77,
                    "method": "tools/call",
                    "params": {
                        "name": "pinsync_sch_diff",
                        "arguments": {"before": str(b_path), "after": str(a_path), "wifi": True},
                    },
                }
            )
            assert mcp_resp is not None
            self.assertFalse(mcp_resp["result"]["isError"])
            sc = mcp_resp["result"]["structuredContent"]
            self.assertFalse(sc["has_regressions"])
            self.assertEqual(sc["summary"]["resolved_lint_findings"], 5)


if __name__ == "__main__":
    unittest.main()
