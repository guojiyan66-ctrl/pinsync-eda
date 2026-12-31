"""Tests for Plan A (5-MCU rulesets, STM32 AF pinmux, Semantic Voltage-Domain ERC)
and Plan B (10-Rule Geometry Audit Gate + PMARS Closed-Loop Refine Planner)."""

from __future__ import annotations

import unittest

from pinsync_eda.ir import ComponentIR, HardwareIR, NetIR, PinRef
from pinsync_eda.layout_audit import (
    audit_schematic_geometry,
    generate_live_layout_audit_js,
    plan_geometry_refinement,
)
from pinsync_eda.linter import infer_mcu_name, infer_rail_voltage, lint_hardware_ir


def _mk_ir(name: str, components: list[ComponentIR], nets: list[NetIR]) -> HardwareIR:
    return HardwareIR(
        project_name=name,
        source_kind="unit-test",
        source_path=f"test://{name}",
        components=components,
        nets=nets,
    )


class TestPlanASemanticErcAndPinmux(unittest.TestCase):
    def test_esp32_s3_strapping_usb_jtag_psram_and_adc1_suggestions(self) -> None:
        ir = _mk_ir(
            "s3_demo",
            components=[
                ComponentIR(designator="U1", name="ESP32-S3-WROOM-1", device="ESP32-S3-WROOM-1-N16R8", role="mcu"),
                ComponentIR(designator="LED1", name="LED", device="LED", role="led"),
                ComponentIR(designator="J1", name="USB_C", device="USB_C", role="connector"),
            ],
            nets=[
                NetIR(name="3V3", is_power=True, endpoints=[PinRef("U1", "2", "3V3")]),
                NetIR(name="GND", is_ground=True, endpoints=[PinRef("U1", "1", "GND"), PinRef("LED1", "K", "K")]),
                NetIR(name="BOOT_LED", endpoints=[PinRef("U1", "26", "GPIO45", "GPIO45"), PinRef("LED1", "A", "A")]),
                NetIR(name="PSRAM_IO", endpoints=[PinRef("U1", "28", "GPIO35", "GPIO35")]),
                NetIR(name="BUZZ_CTRL", endpoints=[PinRef("U1", "13", "GPIO19", "GPIO19")]),
                NetIR(name="USB_DP", endpoints=[PinRef("U1", "14", "GPIO20", "GPIO20"), PinRef("J1", "DP", "DP")]),
                NetIR(name="VBAT_ADC", endpoints=[PinRef("U1", "19", "GPIO12", "GPIO12")]),
            ],
        )
        self.assertEqual(infer_mcu_name(ir), "esp32-s3")
        res = lint_hardware_ir(ir, wifi_enabled=True, octal_psram=True)
        self.assertEqual(res.mcu, "esp32-s3")
        codes = {f.code for f in res.findings}
        self.assertIn("MCU_STRAPPING_PIN_CONFLICT", codes)
        self.assertIn("MCU_PSRAM_PIN_CONFLICT", codes)
        self.assertIn("MCU_USB_JTAG_CONFLICT", codes)
        self.assertIn("MCU_ADC2_WIFI_CONFLICT", codes)

        # USB_DP on GPIO20 is legitimate USB usage and must NOT trigger MCU_USB_JTAG_CONFLICT
        usb_locs = [f.location for f in res.findings if f.code == "MCU_USB_JTAG_CONFLICT"]
        self.assertTrue(any("GPIO19" in loc for loc in usb_locs))
        self.assertFalse(any("GPIO20" in loc for loc in usb_locs))

        # ADC2 suggestion on ESP32-S3 must suggest ESP32-S3 ADC1 (GPIO1..10), not classic GPIO32..39
        adc_finding = next(f for f in res.findings if f.code == "MCU_ADC2_WIFI_CONFLICT")
        self.assertIn("GPIO1", adc_finding.suggestion)

    def test_esp32_c3_ruleset_and_flash_strapping_checks(self) -> None:
        ir = _mk_ir(
            "c3_demo",
            components=[
                ComponentIR(designator="U1", name="ESP32-C3", device="ESP32-C3-MINI-1", role="mcu"),
            ],
            nets=[
                NetIR(name="3V3", is_power=True, endpoints=[PinRef("U1", "1", "3V3")]),
                NetIR(name="GND", is_ground=True, endpoints=[PinRef("U1", "2", "GND")]),
                NetIR(name="BAD_FLASH", endpoints=[PinRef("U1", "14", "GPIO14", "GPIO14")]),
                NetIR(name="BAD_STRAP", endpoints=[PinRef("U1", "3", "GPIO2", "GPIO2")]),
                NetIR(name="NTC_ADC", endpoints=[PinRef("U1", "5", "GPIO5", "GPIO5")]),
            ],
        )
        self.assertEqual(infer_mcu_name(ir), "esp32-c3")
        res = lint_hardware_ir(ir, wifi_enabled=True)
        codes = {f.code for f in res.findings}
        self.assertIn("MCU_FLASH_PIN_CONFLICT", codes)
        self.assertIn("MCU_STRAPPING_PIN_CONFLICT", codes)
        self.assertIn("MCU_ADC2_WIFI_CONFLICT", codes)

    def test_stm32_af_illegal_pin_and_mixed_remap_detection(self) -> None:
        # 1) Legal full remap (I2C1 on PB8/PB9) passes with 0 errors
        ir_legal_remap = _mk_ir(
            "stm32_remap_ok",
            components=[
                ComponentIR(designator="U1", name="STM32F103C8T6", device="STM32F103C8T6", role="mcu"),
                ComponentIR(designator="R1", name="4.7k", device="RES", role="passive"),
                ComponentIR(designator="R2", name="4.7k", device="RES", role="passive"),
            ],
            nets=[
                NetIR(name="3V3", is_power=True, endpoints=[PinRef("U1", "24", "VDD"), PinRef("R1", "1", "1"), PinRef("R2", "1", "1")]),
                NetIR(name="GND", is_ground=True, endpoints=[PinRef("U1", "23", "VSS")]),
                NetIR(name="I2C1_SCL", endpoints=[PinRef("U1", "45", "PB8", "PB8"), PinRef("R1", "2", "2")]),
                NetIR(name="I2C1_SDA", endpoints=[PinRef("U1", "46", "PB9", "PB9"), PinRef("R2", "2", "2")]),
            ],
        )
        res_ok = lint_hardware_ir(ir_legal_remap)
        self.assertTrue(res_ok.passed, msg=res_ok.to_markdown())

        # 2) Illegal pin: I2C1_SCL placed on PA0 (not a valid STM32F103 I2C1 AF pin!)
        ir_illegal = _mk_ir(
            "stm32_af_bad",
            components=[ComponentIR(designator="U1", name="STM32F103C8T6", device="STM32F103C8T6", role="mcu")],
            nets=[
                NetIR(name="I2C1_SCL", endpoints=[PinRef("U1", "10", "PA0", "PA0")]),
                NetIR(name="I2C1_SDA", endpoints=[PinRef("U1", "43", "PB7", "PB7")]),
            ],
        )
        res_bad = lint_hardware_ir(ir_illegal)
        self.assertFalse(res_bad.passed)
        self.assertIn("STM32_AF_ILLEGAL_PIN", {f.code for f in res_bad.findings})

        # 3) Mixed default + remap group: I2C1_SCL=PB6 (default) + I2C1_SDA=PB9 (remap)
        ir_mixed = _mk_ir(
            "stm32_af_mixed",
            components=[ComponentIR(designator="U1", name="STM32F103C8T6", device="STM32F103C8T6", role="mcu")],
            nets=[
                NetIR(name="I2C1_SCL", endpoints=[PinRef("U1", "42", "PB6", "PB6")]),
                NetIR(name="I2C1_SDA", endpoints=[PinRef("U1", "46", "PB9", "PB9")]),
            ],
        )
        res_mixed = lint_hardware_ir(ir_mixed)
        self.assertFalse(res_mixed.passed)
        self.assertIn("STM32_AF_REMAP_MIXED", {f.code for f in res_mixed.findings})

    def test_semantic_voltage_domain_erc_pullup_overdrive_and_ft_pins(self) -> None:
        self.assertEqual(infer_rail_voltage("VBUS_5V"), 5.0)
        self.assertEqual(infer_rail_voltage("3V3"), 3.3)
        self.assertEqual(infer_rail_voltage("1V8"), 1.8)

        # 1) ESP32 I2C pulled up to 5V -> ERROR (I2C_PULLUP_VOLTAGE_MISMATCH)
        ir_5v_pullup = _mk_ir(
            "esp32_5v_i2c",
            components=[
                ComponentIR(designator="U1", name="ESP32-WROOM-32", device="ESP32-WROOM-32", role="mcu"),
                ComponentIR(designator="R1", name="4.7k", device="RES", role="passive"),
            ],
            nets=[
                NetIR(name="3V3", is_power=True, endpoints=[PinRef("U1", "2", "3V3")]),
                NetIR(name="5V", is_power=True, endpoints=[PinRef("R1", "1", "1")]),
                NetIR(name="GND", is_ground=True, endpoints=[PinRef("U1", "1", "GND")]),
                NetIR(name="I2C_SDA", endpoints=[PinRef("U1", "33", "GPIO21", "GPIO21"), PinRef("R1", "2", "2")]),
            ],
        )
        res_pu = lint_hardware_ir(ir_5v_pullup, strict_power=True)
        codes = {f.code for f in res_pu.findings}
        self.assertIn("I2C_PULLUP_VOLTAGE_MISMATCH", codes)
        self.assertIn("MCU_MISSING_DECOUPLING", codes)

        # 2) STM32 5V bare IC driving non-FT pin PA1 -> ERROR; driving FT pin PB8 -> 0 VOLTAGE_DOMAIN_OVERDRIVE
        ir_stm32_5v = _mk_ir(
            "stm32_5v_ic",
            components=[
                ComponentIR(designator="U1", name="STM32F103C8T6", device="STM32F103C8T6", role="mcu"),
                ComponentIR(designator="U2", name="MAX485", device="MAX485ESA", role="ic"),
                ComponentIR(designator="C1", name="100nF", device="CAP", role="passive"),
            ],
            nets=[
                NetIR(name="3V3", is_power=True, endpoints=[PinRef("U1", "24", "VDD"), PinRef("C1", "1", "1")]),
                NetIR(name="5V", is_power=True, endpoints=[PinRef("U2", "8", "VCC")]),
                NetIR(name="GND", is_ground=True, endpoints=[PinRef("U1", "23", "VSS"), PinRef("U2", "5", "GND"), PinRef("C1", "2", "2")]),
                NetIR(name="RS485_RO_BAD", endpoints=[PinRef("U1", "11", "PA1", "PA1"), PinRef("U2", "1", "RO")]),
                NetIR(name="RS485_DE_FT_OK", endpoints=[PinRef("U1", "45", "PB8", "PB8"), PinRef("U2", "3", "DE")]),
            ],
        )
        res_5v = lint_hardware_ir(ir_stm32_5v, strict_power=True)
        overdrive = [f for f in res_5v.findings if f.code == "VOLTAGE_DOMAIN_OVERDRIVE"]
        self.assertEqual(len(overdrive), 1)
        self.assertIn("PA1", overdrive[0].location)
        # C1 decoupling cap is present so MCU_MISSING_DECOUPLING must NOT fire
        self.assertNotIn("MCU_MISSING_DECOUPLING", {f.code for f in res_5v.findings})


class TestPlanBTenRuleAuditAndRefinePlanner(unittest.TestCase):
    def test_rules_8_9_10_detected_and_pmars_refine_plans_overrides(self) -> None:
        audit = audit_schematic_geometry(
            frames=[{"title": "1. Core", "minX": 40, "minY": 470, "maxX": 500, "maxY": 790}],
            drc_count=0,
            netlabel_overlaps=[{"a": "I2C_SDA", "b": "I2C_SCL"}],
            attr_collisions=[{"designator": "R1", "key": "designator", "target": "wire"}],
            netflag_collisions=[{"flagNet": "3V3", "designator": "R5"}],
            frame_escapes=[{"designator": "LED3"}],
            attr_frame_escapes=[{"designator": "J2", "key": "name", "text": "HDR-M_2.54_1x4P"}],
            project_name="Demo",
            page_name="P1",
        )
        self.assertFalse(audit.passed)
        self.assertEqual(audit.netlabel_overlap_count, 1)
        self.assertEqual(audit.attr_collision_count, 1)
        self.assertEqual(audit.netflag_collision_count, 1)
        self.assertEqual(audit.frame_escape_count, 1)
        self.assertEqual(audit.attr_frame_escape_count, 1)
        codes = {v.code for v in audit.violations}
        self.assertEqual(
            codes,
            {
                "NETLABEL_TEXT_OVERLAP",
                "COMPONENT_ATTR_COLLISION",
                "NETFLAG_BODY_COLLISION",
                "COMPONENT_OUTSIDE_FRAME",
                "ATTR_OUTSIDE_FRAME",
            },
        )

        refined = plan_geometry_refinement(audit)
        self.assertIsNotNone(refined)
        assert refined is not None
        self.assertGreater(refined["netLabelAnchorGap"], 4.0)
        self.assertGreater(refined["framePaddingX"], 12.0)
        self.assertTrue(refined["repositionCollidingComponentAttributes"])

    def test_pmars_refine_returns_none_on_pass_or_pure_drc(self) -> None:
        clean = audit_schematic_geometry(
            frames=[{"title": "1. Core", "minX": 40, "minY": 470, "maxX": 500, "maxY": 790}],
            drc_count=0,
        )
        self.assertTrue(clean.passed)
        self.assertIsNone(plan_geometry_refinement(clean))

        drc_only = audit_schematic_geometry(
            frames=[{"title": "1. Core", "minX": 40, "minY": 470, "maxX": 500, "maxY": 790}],
            drc_count=2,
        )
        self.assertFalse(drc_only.passed)
        self.assertIsNone(plan_geometry_refinement(drc_only))

    def test_live_audit_js_includes_all_ten_rule_scanners(self) -> None:
        js = generate_live_layout_audit_js()
        self.assertIn("netlabelOverlaps", js)
        self.assertIn("attrCollisions", js)
        self.assertIn("frameEscapes", js)
        self.assertIn("sch_PrimitiveWire.getAll", js)


if __name__ == "__main__":
    unittest.main()
