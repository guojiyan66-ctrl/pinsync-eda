"""Unit tests for BSP header & bring-up self-test firmware generation (G4)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pinsync_eda.bsp_gen import generate_bsp
from pinsync_eda.extractors import extract_eprj3

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestBspGenerator(unittest.TestCase):
    def test_case1_esp32_bsp_and_selftest_generation(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case1_lx_player_esp32" / "project.eprj3")
        with tempfile.TemporaryDirectory() as tmpdir:
            res = generate_bsp(ir, tmpdir, verify=False)
            self.assertEqual(res.mcu, "esp32-wroom-32")
            self.assertEqual(res.signal_count, 12)
            self.assertEqual(set(res.buses_detected), {"I2C", "SPI", "I2S"})

            sketch_dir = Path(res.output_dir)
            hdr = (sketch_dir / "board_pins.h").read_text(encoding="utf-8")
            ino = (sketch_dir / "bringup_selftest.ino").read_text(encoding="utf-8")
            self.assertIn("constexpr uint8_t PIN_I2C_SDA = 21;", hdr)
            self.assertIn("constexpr uint8_t PIN_SPI_MOSI = 23;", hdr)
            self.assertIn("Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL);", ino)
            self.assertIn("SPI.begin(PIN_SPI_SCK, PIN_SPI_MISO, PIN_SPI_MOSI, PIN_SPI_CS);", ino)

    def test_case4_stm32_hal_header_generation(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case4_stm32_sensor" / "project.eprj3")
        with tempfile.TemporaryDirectory() as tmpdir:
            res = generate_bsp(ir, tmpdir, verify=False)
            self.assertEqual(res.mcu, "stm32f103c8t6")
            self.assertIn("I2C", res.buses_detected)
            hdr = (Path(res.output_dir) / "board_pins.h").read_text(encoding="utf-8")
            self.assertIn("#define I2C1_SCL_GPIO_Port GPIOB", hdr)
            self.assertIn("#define I2C1_SCL_Pin GPIO_PIN_6", hdr)
            self.assertIn("#define I2C1_SDA_Pin GPIO_PIN_7", hdr)


if __name__ == "__main__":
    unittest.main()
