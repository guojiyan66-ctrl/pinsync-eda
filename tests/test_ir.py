"""Unit tests for canonical Hardware IR serialization."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pinsync_eda.ir import ComponentIR, DiagnosticIR, HardwareIR, NetIR, PinRef


class TestHardwareIR(unittest.TestCase):
    def test_hardware_ir_roundtrip(self) -> None:
        ir = HardwareIR(
            project_name="LXPlayer_Baseboard",
            source_kind="eprj3",
            source_path="examples/case1_lx_player_esp32/project.eprj3",
            eda_version="4.1.148",
            components=[
                ComponentIR(
                    designator="U1",
                    name="ESP32-WROOM-32",
                    role="mcu",
                    pins=[PinRef(designator="U1", pin_number="33", pin_name="IO21", gpio="GPIO21")],
                )
            ],
            nets=[
                NetIR(
                    name="I2C_SDA",
                    endpoints=[
                        PinRef(designator="U1", pin_number="33", pin_name="IO21", gpio="GPIO21"),
                        PinRef(designator="J2", pin_number="4", pin_name="SDA"),
                    ],
                )
            ],
            diagnostics=[
                DiagnosticIR(
                    code="I2C_NO_PULLUP",
                    severity="WARNING",
                    message="I2C_SDA has no external pull-up resistor detected",
                    location="NET:I2C_SDA",
                )
            ],
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out_file = ir.save(Path(tmpdir) / "ir.json")
            loaded = HardwareIR.load(out_file)
            self.assertEqual(loaded.to_dict(), ir.to_dict())


if __name__ == "__main__":
    unittest.main()
