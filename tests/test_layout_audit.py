"""Unit tests for the Schematic Geometry & Visual Quality Gate (`pinsync audit-layout`)."""

from __future__ import annotations

import unittest

from pinsync_eda.cli import build_parser
from pinsync_eda.layout_audit import audit_schematic_geometry, generate_live_layout_audit_js


class TestLayoutAuditGate(unittest.TestCase):
    def test_clean_two_row_a4_layout_passes_gate(self) -> None:
        # Exact coordinates verified live on PinSync_Relayout_Demo_099218
        frames = [
            {"title": "1. 电源去耦与复位电路", "topLeftX": 45, "topLeftY": 790, "width": 525, "height": 320},
            {"title": "2. ESP32 主控核心", "topLeftX": 590, "topLeftY": 790, "width": 545, "height": 320},
            {"title": "3. I2C 传感与显示电路", "topLeftX": 40, "topLeftY": 425, "width": 530, "height": 220},
            {"title": "4. 状态指示灯电路", "topLeftX": 590, "topLeftY": 425, "width": 545, "height": 220},
        ]
        rep = audit_schematic_geometry(
            frames=frames,
            labels_desired=20,
            labels_aligned=20,
            drc_count=0,
            text_collisions=[],
            project_name="PinSync_Relayout_Demo_099218",
            page_name="P1",
        )
        self.assertTrue(rep.passed, msg=rep.to_markdown())
        self.assertEqual(rep.error_count, 0)
        self.assertEqual(rep.frame_count, 4)

    def test_catches_real_overlapping_frames_and_a4_right_border_breach(self) -> None:
        # Exact coordinates from the historical defect screenshots caught by user inspection:
        # Frame 1 maxX=825 overlapped Frame 2 minX=815 (-10u gap), Frame 4 maxX=1160 breached A4 red border (X=1150)!
        bad_frames = [
            {"title": "1. 电源去耦与复位电路", "topLeftX": 45, "topLeftY": 790, "width": 780, "height": 320},
            {"title": "2. ESP32 主控核心", "topLeftX": 815, "topLeftY": 790, "width": 325, "height": 320},
            {"title": "3. I2C 传感与显示电路", "topLeftX": 45, "topLeftY": 425, "width": 780, "height": 220},
            {"title": "4. 状态指示灯电路", "topLeftX": 845, "topLeftY": 425, "width": 315, "height": 220},
        ]
        rep = audit_schematic_geometry(
            frames=bad_frames,
            labels_desired=20,
            labels_aligned=20,
            drc_count=0,
        )
        self.assertFalse(rep.passed)
        codes = {v.code for v in rep.violations}
        self.assertIn("FRAME_OVERLAP_OR_TIGHT_GUTTER", codes)
        self.assertIn("FRAME_A4_BORDER_VIOLATION", codes)

    def test_catches_incomplete_label_alignment_and_title_block_encroachment(self) -> None:
        frames = [
            {"title": "1. MCU Core", "minX": 500, "minY": 185, "maxX": 900, "maxY": 420},
        ]
        rep = audit_schematic_geometry(
            frames=frames,
            labels_desired=20,
            labels_aligned=0,
            drc_count=2,
            text_collisions=[
                {"kind": "netlabel_on_body", "text": "BUZZER_CTRL", "designator": "U1", "message": "NetLabel 'BUZZER_CTRL' overlaps U1"}
            ],
        )
        self.assertFalse(rep.passed)
        codes = {v.code for v in rep.violations}
        self.assertIn("FRAME_TITLE_BLOCK_VIOLATION", codes)
        self.assertIn("NETLABEL_ALIGNMENT_INCOMPLETE", codes)
        self.assertIn("TEXT_COLLISION_DETECTED", codes)
        self.assertIn("DRC_NON_ZERO", codes)

    def test_catches_vertical_frame_crowding_and_cli_parses_audit_layout(self) -> None:
        frames = [
            {"title": "1. Top", "minX": 45, "minY": 430, "maxX": 400, "maxY": 790},
            {"title": "2. Bottom", "minX": 45, "minY": 205, "maxX": 400, "maxY": 425},
        ]
        rep = audit_schematic_geometry(frames=frames, drc_count=0)
        self.assertFalse(rep.passed)
        self.assertEqual({v.code for v in rep.violations}, {"FRAME_VERTICAL_OVERLAP"})

        js = generate_live_layout_audit_js(page_name="P1")
        self.assertIn("sch_PrimitiveRectangle.getAll", js)
        self.assertIn("netlabel_on_body", js)
        self.assertIn("wirePinOverlaps", js)
        self.assertIn("collinear_wire_on_pin", js)
        self.assertIn("sch_Drc.check(true, false, true)", js)

        parser = build_parser()
        ns = parser.parse_args(["audit-layout", "--project", "555", "--page", "P1", "--format", "json"])
        self.assertEqual(ns.command, "audit-layout")
        self.assertEqual(ns.project, "555")
        self.assertEqual(ns.format, "json")

    def test_catches_wire_pin_overlap_netflag_and_attr_frame_escape(self) -> None:
        rep = audit_schematic_geometry(
            frames=[{"title": "1. Relay Driver", "minX": 45, "minY": 205, "maxX": 300, "maxY": 425}],
            drc_count=0,
            netflag_collisions=[
                {"flagNet": "3V3", "designator": "R5", "message": "Power symbol '3V3' collides with R5 body."}
            ],
            attr_frame_escapes=[
                {"designator": "J2", "key": "name", "text": "HDR-M_2.54_1x4P", "message": "J2.name extends outside frame."}
            ],
            wire_pin_overlaps=[
                {
                    "kind": "collinear_wire_on_pin",
                    "designator": "D1",
                    "pinNumber": "2",
                    "pinName": "A",
                    "overlapUnits": 10.0,
                    "message": "Wire overlaps 'D1' pin 2 (A) shaft by 10.0u instead of terminating cleanly at endpoint.",
                }
            ],
        )
        self.assertFalse(rep.passed)
        self.assertEqual(rep.netflag_collision_count, 1)
        self.assertEqual(rep.attr_frame_escape_count, 1)
        self.assertEqual(rep.wire_pin_overlap_count, 1)
        codes = {v.code for v in rep.violations}
        self.assertIn("NETFLAG_BODY_COLLISION", codes)
        self.assertIn("ATTR_OUTSIDE_FRAME", codes)
        self.assertIn("WIRE_PIN_OVERLAP", codes)
        self.assertIn("Wire/Pin Overlaps**: 1", rep.to_markdown())

    def test_drc_warnings_do_not_fail_gate_while_electrical_errors_do(self) -> None:
        rep_warn = audit_schematic_geometry(
            frames=[{"title": "1. Baseboard", "minX": 45, "minY": 215, "maxX": 450, "maxY": 790}],
            drc_count=0,
            drc_warning_count=1,
            drc_warnings=[{"type": "warn", "rule": "ATTRMATCHCODE", "primitives": [{"name": "J2($1I163)"}]}],
        )
        self.assertTrue(rep_warn.passed, msg=rep_warn.to_markdown())
        self.assertEqual(rep_warn.error_count, 0)
        self.assertEqual(rep_warn.warning_count, 1)
        self.assertEqual(rep_warn.drc_warning_count, 1)
        self.assertEqual(rep_warn.violations[0].code, "DRC_WARNING")
        self.assertEqual(rep_warn.violations[0].severity, "WARNING")
        self.assertIn("ATTRMATCHCODE", rep_warn.violations[0].message)

        rep_err = audit_schematic_geometry(
            frames=[{"title": "1. Baseboard", "minX": 45, "minY": 215, "maxX": 450, "maxY": 790}],
            drc_count=1,
            drc_warning_count=1,
        )
        self.assertFalse(rep_err.passed)
        self.assertEqual(rep_err.error_count, 1)
        self.assertEqual(rep_err.warning_count, 1)


if __name__ == "__main__":
    unittest.main()
