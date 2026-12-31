"""Unit tests for firmware pin parser and bidirectional diff engine (G3)."""

from __future__ import annotations

from pathlib import Path
import shutil
import tempfile
import unittest

from pinsync_eda.diff_engine import apply_firmware_pin_fixes, canonical_gpio_name, diff_schematic_and_firmware
from pinsync_eda.extractors import extract_eprj3
from pinsync_eda.firmware_parser import parse_firmware_file
from pinsync_eda.ir import ComponentIR, HardwareIR, NetIR, PinRef

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestFirmwareDiff(unittest.TestCase):
    def test_case1_matching_firmware_has_zero_errors(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case1_lx_player_esp32" / "project.eprj3")
        res = diff_schematic_and_firmware(ir, REPO_ROOT / "examples" / "case1_lx_player_esp32" / "firmware")
        self.assertTrue(res.passed, msg=res.to_markdown())
        self.assertEqual(res.error_count, 0)
        self.assertEqual(res.matched_count, 12)

    def test_case2_swapped_pins_detected_and_auto_healed(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case1_lx_player_esp32" / "project.eprj3")
        src_fw = REPO_ROOT / "examples" / "case2_pin_mismatch" / "firmware" / "lx_player_bt_pins.h"
        res = diff_schematic_and_firmware(ir, src_fw)

        self.assertFalse(res.passed)
        self.assertEqual(res.error_count, 4)
        swapped_syms = {it.firmware_symbol for it in res.items if it.code == "PIN_SWAP"}
        self.assertEqual(swapped_syms, {"OLED_SDA", "OLED_SCL", "SD_MOSI", "SD_MISO"})

        # Closed-loop auto-patch on a temporary copy must converge to 0 errors
        with tempfile.TemporaryDirectory() as tmpdir:
            copy_fw = Path(tmpdir) / "lx_player_bt_pins.h"
            shutil.copyfile(src_fw, copy_fw)
            before = diff_schematic_and_firmware(ir, copy_fw)
            applied = apply_firmware_pin_fixes(before, copy_fw)
            self.assertEqual(len(applied), 4)
            after = diff_schematic_and_firmware(ir, copy_fw)
            self.assertTrue(after.passed, msg=after.to_markdown())
            self.assertEqual(after.error_count, 0)
            self.assertEqual(after.matched_count, 9)

    def test_stm32_hal_and_espidf_parsing(self) -> None:
        sample = """
#define I2C1_SCL_Pin GPIO_PIN_6
#define I2C1_SCL_GPIO_Port GPIOB
#define I2C1_SDA_Pin GPIO_PIN_7
#define I2C1_SDA_GPIO_Port GPIOB
#define STATUS_LED_PIN GPIO_NUM_13
static const int MAX_TRACKS = 400;
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            hdr = Path(tmpdir) / "pins.h"
            hdr.write_text(sample, encoding="utf-8")
            bindings = parse_firmware_file(hdr)
            by_sym = {b.symbol: b.gpio for b in bindings}
            self.assertEqual(by_sym["I2C1_SCL"], "PB6")
            self.assertEqual(by_sym["I2C1_SDA"], "PB7")
            self.assertEqual(by_sym["STATUS_LED_PIN"], "GPIO13")
            self.assertNotIn("MAX_TRACKS", by_sym)

    def test_rp2040_gp_and_gpio_alias_match_without_false_mismatch(self) -> None:
        self.assertEqual(canonical_gpio_name("GP4"), "GPIO4")
        self.assertEqual(canonical_gpio_name("GPIO25"), "GPIO25")
        self.assertEqual(canonical_gpio_name("PA13"), "PA13")
        ir = HardwareIR(
            project_name="RP2040_Test",
            source_kind="lceda-cli",
            source_path="live",
            components=[
                ComponentIR(
                    designator="U1",
                    name="RP2040",
                    role="mcu",
                    pins=[
                        PinRef("U1", "6", "GPIO4", "GPIO4"),
                        PinRef("U1", "7", "GPIO5", "GPIO5"),
                        PinRef("U1", "37", "GPIO25", "GPIO25"),
                    ],
                )
            ],
            nets=[
                NetIR(name="I2C_SDA", endpoints=[PinRef("U1", "6", "GPIO4", "GPIO4")]),
                NetIR(name="I2C_SCL", endpoints=[PinRef("U1", "7", "GPIO5", "GPIO5")]),
                NetIR(name="STATUS_LED", endpoints=[PinRef("U1", "37", "GPIO25", "GPIO25")]),
            ],
        )
        sample = """
#define I2C_SDA_PIN GP4
#define I2C_SCL_PIN GP5
#define STATUS_LED_PIN GP25
"""
        with tempfile.TemporaryDirectory() as tmpdir:
            hdr = Path(tmpdir) / "rp2040_pins.h"
            hdr.write_text(sample, encoding="utf-8")
            res = diff_schematic_and_firmware(ir, hdr)
            self.assertTrue(res.passed, msg=res.to_markdown())
            self.assertEqual(res.error_count, 0)
            self.assertEqual(res.matched_count, 3)


if __name__ == "__main__":
    unittest.main()
