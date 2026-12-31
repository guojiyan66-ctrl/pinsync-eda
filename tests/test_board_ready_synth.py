"""Unit tests for Module 2: Declarative LCSC Parts Catalog & Board-Ready Synthesis
(USB-C 5V->3.3V power tree, STM32 8MHz crystal, RP2040 12MHz crystal + W25Q128 QSPI Flash)."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from pinsync_eda.cli import build_parser
from pinsync_eda.ir import HardwareIR
from pinsync_eda.layout_audit import audit_schematic_geometry
from pinsync_eda.linter import lint_hardware_ir
from pinsync_eda.mcp_server import handle_jsonrpc_message
from pinsync_eda.rules_loader import get_lcsc_part_map, search_lcsc_catalog
from pinsync_eda.synth_sch import plan_layout_slots, synthesize_schematic_from_firmware

REPO_ROOT = Path(__file__).resolve().parents[1]


def _check_js_syntax(js_text: str) -> None:
    if not shutil.which("node"):
        return
    wrapped = "async function _pinsync_check() {\n" + js_text + "\n}\n"
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as tf:
        tf.write(wrapped)
        tmp = Path(tf.name)
    try:
        res = subprocess.run(["node", "--check", str(tmp)], capture_output=True, text=True)
        if res.returncode != 0:
            raise AssertionError(f"Generated JS has syntax error:\n{res.stderr}")
    finally:
        tmp.unlink(missing_ok=True)


class TestModule2BoardReadySynthAndCatalog(unittest.TestCase):
    def test_declarative_lcsc_catalog_and_mcp_search_part(self) -> None:
        pmap = get_lcsc_part_map()
        self.assertEqual(pmap["USB_C_16P"], "C2765186")
        self.assertEqual(pmap["LDO_AMS1117_3V3"], "C6186")
        self.assertEqual(pmap["CAP_22UF_0805"], "C59461")
        self.assertEqual(pmap["XTAL_8MHZ_3225"], "C115962")
        self.assertEqual(pmap["XTAL_12MHZ_3225"], "C9002")
        self.assertEqual(pmap["FLASH_W25Q128"], "C97521")

        basics = search_lcsc_catalog("AMS1117", basic_only=True)
        self.assertEqual(len(basics), 1)
        self.assertEqual(basics[0]["lcsc"], "C6186")

        crystals = search_lcsc_catalog("", category="crystal")
        self.assertGreaterEqual(len(crystals), 2)

        mcp_res = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 55,
                "method": "tools/call",
                "params": {"name": "pinsync_search_part", "arguments": {"query": "W25Q128"}},
            }
        )
        assert mcp_res is not None
        self.assertFalse(mcp_res["result"]["isError"])
        self.assertEqual(mcp_res["result"]["structuredContent"]["parts"][0]["lcsc"], "C97521")

    def test_stm32_board_ready_includes_power_tree_8mhz_crystal_and_passes_gates(self) -> None:
        fw = REPO_ROOT / "examples" / "case7_stm32_smart_controller" / "stm32_controller.h"
        with tempfile.TemporaryDirectory() as tmpdir:
            rep = synthesize_schematic_from_firmware(
                fw,
                out_dir=tmpdir,
                project_name="STM32_BoardReady",
                board_ready=True,
            )
            self.assertTrue(rep.converged)
            kinds = [b.kind for b in rep.blocks]
            self.assertIn("power_tree", kinds)
            self.assertIn("crystal_osc", kinds)
            self.assertIn("swd_hdr", kinds)

            ir = HardwareIR.load(rep.ir_path)
            lint = lint_hardware_ir(ir, mcu="stm32f103c8t6", strict_power=True)
            self.assertTrue(lint.passed, msg=lint.to_markdown())
            self.assertEqual(lint.warning_count, 0, msg=lint.to_markdown())

            lcsc_ids = {c.properties.get("Supplier Part") for c in ir.components}
            self.assertTrue({"C2765186", "C27834", "C6186", "C115962", "C1804"}.issubset(lcsc_ids))

            slots = plan_layout_slots(rep.blocks, mcu="stm32f103c8t6")
            audit = audit_schematic_geometry(
                frames=[
                    {"title": s.title, "minX": s.min_x, "minY": s.min_y, "maxX": s.max_x, "maxY": s.max_y}
                    for s in slots
                ],
                drc_count=0,
            )
            self.assertTrue(audit.passed, msg=audit.to_markdown())

            js_text = Path(rep.script_path).read_text(encoding="utf-8")
            self.assertIn("C2765186", js_text)
            self.assertIn("C6186", js_text)
            self.assertIn("C115962", js_text)
            _check_js_syntax(js_text)

    def test_rp2040_board_ready_includes_12mhz_crystal_qspi_flash_and_power_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            fw = Path(tmpdir) / "rp2040_board.h"
            fw.write_text(
                "#define I2C_SDA GP4\n#define I2C_SCL GP5\n#define STATUS_LED GP25\n#define BUZZER_CTRL GP15\n",
                encoding="utf-8",
            )
            rep = synthesize_schematic_from_firmware(
                fw,
                out_dir=Path(tmpdir) / "out",
                project_name="RP2040_BoardReady",
                board_ready=True,
            )
            self.assertEqual(rep.mcu, "rp2040")
            self.assertTrue(rep.converged)
            kinds = [b.kind for b in rep.blocks]
            self.assertIn("power_tree", kinds)
            self.assertIn("crystal_osc", kinds)
            self.assertIn("qspi_flash", kinds)

            ir = HardwareIR.load(rep.ir_path)
            net_names = {n.name for n in ir.nets}
            self.assertTrue({"VBUS_5V", "3V3", "CC1", "CC2", "XIN", "XOUT", "QSPI_SS", "QSPI_SCLK", "QSPI_SD0", "QSPI_SD3"}.issubset(net_names))
            lcsc_ids = {c.properties.get("Supplier Part") for c in ir.components}
            self.assertTrue({"C2765186", "C6186", "C9002", "C97521", "C1804"}.issubset(lcsc_ids))

            slots = plan_layout_slots(rep.blocks, mcu="rp2040")
            audit = audit_schematic_geometry(
                frames=[
                    {"title": s.title, "minX": s.min_x, "minY": s.min_y, "maxX": s.max_x, "maxY": s.max_y}
                    for s in slots
                ],
                drc_count=0,
            )
            self.assertTrue(audit.passed, msg=audit.to_markdown())
            _check_js_syntax(Path(rep.script_path).read_text(encoding="utf-8"))

    def test_esp32_s3_with_power_and_cli_flags(self) -> None:
        parser = build_parser()
        ns1 = parser.parse_args(["synth-sch", "-f", "pins.h", "-o", "out", "--board-ready", "-D", "BOARD_V2"])
        self.assertTrue(ns1.board_ready)
        self.assertEqual(ns1.define, ["BOARD_V2"])
        ns2 = parser.parse_args(["search-part", "AMS1117", "--basic-only"])
        self.assertEqual(ns2.command, "search-part")
        self.assertTrue(ns2.basic_only)

        with tempfile.TemporaryDirectory() as tmpdir:
            fw = Path(tmpdir) / "s3_board.h"
            fw.write_text("#define I2C_SDA 8\n#define I2C_SCL 9\n#define STATUS_LED 4\n", encoding="utf-8")
            rep = synthesize_schematic_from_firmware(
                fw,
                out_dir=Path(tmpdir) / "out",
                project_name="ESP32S3_Power",
                mcu="esp32-s3",
                with_power=True,
            )
            self.assertEqual(rep.mcu, "esp32-s3")
            self.assertTrue(rep.converged)
            js_text = Path(rep.script_path).read_text(encoding="utf-8")
            self.assertIn("C2913202", js_text)
            _check_js_syntax(js_text)

    def test_devkit_baseboard_route_a_mode_generates_valid_js_and_38p_pinmap(self) -> None:
        parser = build_parser()
        ns = parser.parse_args(["synth-sch", "-f", "pins.h", "-o", "out", "--devkit-baseboard", "--with-power"])
        self.assertTrue(ns.devkit_baseboard)
        self.assertTrue(ns.with_power)

        with tempfile.TemporaryDirectory() as tmpdir:
            fw = Path(tmpdir) / "music_box.ino"
            fw.write_text(
                "constexpr uint8_t SD_CS = 5;\n"
                "constexpr uint8_t SD_SCK = 18;\n"
                "constexpr uint8_t SD_MOSI = 19;\n"
                "constexpr uint8_t SD_MISO = 23;\n"
                "#define ENC_A 32\n"
                "#define ENC_B 33\n"
                "#define ENC_SW 25\n"
                "constexpr uint8_t OLED_SDA = 22;\n"
                "constexpr uint8_t OLED_SCL = 21;\n",
                encoding="utf-8",
            )
            rep = synthesize_schematic_from_firmware(
                fw,
                out_dir=Path(tmpdir) / "out",
                project_name="LXPlayer_Baseboard",
                auto_fix_pins=False,
                with_power=True,
                devkit_baseboard=True,
            )
            js_text = Path(rep.script_path).read_text(encoding="utf-8")
            self.assertIn("HDR_1X19", js_text)
            self.assertIn("VBAT_ADC", js_text)
            self.assertIn("OLED_SDA", js_text)
            self.assertIn("OLED_SCL", js_text)
            self.assertIn("SD_MOSI", js_text)
            self.assertIn("SD_MISO", js_text)
            self.assertIn("ENC_SW", js_text)
            self.assertIn("C431540", js_text)  # MSK12C02
            _check_js_syntax(js_text)


if __name__ == "__main__":
    unittest.main()
