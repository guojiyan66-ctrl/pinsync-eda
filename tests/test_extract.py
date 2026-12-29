"""Unit tests for Protel2 netlist and offline .eprj3 extractors (G1)."""

from __future__ import annotations

from pathlib import Path
import unittest

from pinsync_eda.extractors import extract_eprj3, parse_protel2_netlist

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestExtractors(unittest.TestCase):
    def test_real_jlceda_555_netlist(self) -> None:
        net_path = REPO_ROOT / "examples" / "case0_555_breathing_led" / "LiIon_555_BreathingLED.net"
        ir = parse_protel2_netlist(net_path)
        self.assertEqual(len(ir.components), 21)
        self.assertEqual(len(ir.nets), 17)

        # Verify tricky pin names ('-', '+', 'CHRG#') and spaces in device names are preserved verbatim
        by_des = {c.designator: c for c in ir.components}
        self.assertIn("U2", by_des)
        self.assertEqual(by_des["U2"].device, "TLC555IDR")
        self.assertEqual(by_des["J1"].properties.get("Supplier Part"), "C2765186")

        led1_pins = {p.pin_number: p.pin_name for p in by_des["LED1"].pins}
        self.assertEqual(led1_pins["1"], "-")
        self.assertEqual(led1_pins["2"], "+")

        net_names = {n.name for n in ir.nets}
        self.assertTrue({"GND", "VBUS_5V", "VBAT", "VCC_LED", "N555_RAMP"}.issubset(net_names))

    def test_case1_lx_player_eprj3_extract(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case1_lx_player_esp32" / "project.eprj3")
        self.assertEqual(ir.project_name, "LXPlayer_ESP32_Wired")
        self.assertEqual(ir.eda_version, "4.1.148")
        self.assertEqual(len(ir.components), 5)
        self.assertEqual(len(ir.nets), 15)

        u1 = next(c for c in ir.components if c.designator == "U1")
        self.assertEqual(u1.role, "mcu")
        gpios = {p.gpio for p in u1.pins if p.gpio}
        self.assertTrue({"GPIO21", "GPIO22", "GPIO5", "GPIO18", "GPIO19", "GPIO23", "GPIO26", "GPIO27", "GPIO14"}.issubset(gpios))

    def test_case5_corrupted_eprj3_graceful_degradation(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "case5_corrupted_eprj3" / "project.eprj3")
        codes = {d.code for d in ir.diagnostics}
        self.assertIn("EPRJ3_MISSING_MANIFEST", codes)
        self.assertIn("EPRJ3_MALFORMED_RECORD", codes)
        self.assertIn("EPRJ3_MISSING_DESIGNATOR", codes)
        self.assertGreaterEqual(len(ir.components), 1)

    def test_nonexistent_path_returns_error_diagnostic(self) -> None:
        ir = extract_eprj3(REPO_ROOT / "examples" / "does_not_exist.eprj3")
        self.assertTrue(any(d.code == "EPRJ3_PATH_NOT_FOUND" and d.severity == "ERROR" for d in ir.diagnostics))


if __name__ == "__main__":
    unittest.main()
