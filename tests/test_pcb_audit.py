"""Unit tests for Module 4: PCB-Side Closed Loop (`pinsync pcb-audit` & `pinsync_pcb_audit`)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from pinsync_eda.cli import build_parser
from pinsync_eda.ir import ComponentIR, HardwareIR, NetIR, PinRef
from pinsync_eda.mcp_server import handle_jsonrpc_message
from pinsync_eda.pcb_audit import (
    LAYER_BOARD_OUTLINE,
    LAYER_MULTI,
    LAYER_TOP,
    LAYER_TOP_SILK,
    PcbBoardOutline,
    PcbComponent,
    PcbPad,
    PcbSilkText,
    PcbSnapshot,
    PcbTrack,
    PcbVia,
    audit_pcb_snapshot,
    generate_live_pcb_audit_js,
    load_pcb_snapshot,
    parse_epcb2_text,
    snapshot_from_live_payload,
)
from pinsync_eda.rules_loader import get_pcb_dfm_params


def _clean_snapshot() -> PcbSnapshot:
    return PcbSnapshot(
        project_name="CleanBoard",
        pcb_name="PCB1",
        board_outline=PcbBoardOutline(0.0, 0.0, 50.0, 40.0),
        components=[
            PcbComponent(designator="U1", name="ESP32-S3", layer=LAYER_TOP, x_mm=25.0, y_mm=20.0, width_mm=10.0, height_mm=10.0),
            PcbComponent(designator="C1", name="100nF", layer=LAYER_TOP, x_mm=18.5, y_mm=20.0, width_mm=2.0, height_mm=1.2),
            PcbComponent(designator="Y1", name="8MHz", layer=LAYER_TOP, x_mm=33.0, y_mm=20.0, width_mm=3.2, height_mm=2.5),
            PcbComponent(designator="J1", name="USB-C", layer=LAYER_TOP, x_mm=2.0, y_mm=20.0, width_mm=6.0, height_mm=9.0),
        ],
        pads=[
            PcbPad(component="U1", number="2", net="3V3", layer=LAYER_TOP, x_mm=20.5, y_mm=20.0, width_mm=0.8, height_mm=0.8),
            PcbPad(component="U1", number="1", net="GND", layer=LAYER_TOP, x_mm=20.5, y_mm=22.0, width_mm=0.8, height_mm=0.8),
            PcbPad(component="C1", number="1", net="3V3", layer=LAYER_TOP, x_mm=18.5, y_mm=19.5, width_mm=0.8, height_mm=0.8),
            PcbPad(component="C1", number="2", net="GND", layer=LAYER_TOP, x_mm=18.5, y_mm=20.5, width_mm=0.8, height_mm=0.8),
            # USB edge connector pad sits 0.1mm from left board edge — allowed for edge connectors
            PcbPad(component="J1", number="A4", net="VBUS_5V", layer=LAYER_TOP, x_mm=0.5, y_mm=20.0, width_mm=0.8, height_mm=0.8),
        ],
        vias=[
            PcbVia(net="GND", x_mm=17.0, y_mm=20.5, hole_mm=0.30, diameter_mm=0.60),
        ],
        tracks=[
            PcbTrack(net="3V3", layer=LAYER_TOP, start_x_mm=18.5, start_y_mm=19.5, end_x_mm=20.5, end_y_mm=20.0, width_mm=0.40),
            PcbTrack(net="I2C_SDA", layer=LAYER_TOP, start_x_mm=25.0, start_y_mm=15.0, end_x_mm=30.0, end_y_mm=15.0, width_mm=0.20),
        ],
        silk_texts=[
            PcbSilkText(layer=LAYER_TOP_SILK, text="U1", x_mm=25.0, y_mm=28.0, height_mm=1.0, stroke_mm=0.18),
            PcbSilkText(layer=LAYER_TOP_SILK, text="C1", x_mm=15.0, y_mm=24.0, height_mm=1.0, stroke_mm=0.18),
        ],
        ratline_count=0,
        drc_passed=True,
        drc_raw=[],
    )


class TestModule4PcbAudit(unittest.TestCase):
    def test_dfm_standards_yaml_and_clean_board_passes_all_ten_rules(self) -> None:
        cfg = get_pcb_dfm_params()
        self.assertEqual(cfg["fabProfile"], "JLCPCB_STANDARD")
        self.assertAlmostEqual(cfg["minTraceWidthMm"], 0.127, places=3)
        self.assertAlmostEqual(cfg["silkscreenToPadMinMm"], 0.15, places=2)

        rep = audit_pcb_snapshot(_clean_snapshot())
        self.assertTrue(rep.passed, msg=rep.to_markdown())
        self.assertEqual(rep.error_count, 0)
        self.assertEqual(rep.warning_count, 0)
        self.assertEqual(rep.board_size_mm, (50.0, 40.0))

    def test_all_ten_pcb_dfm_and_placement_violations_detected(self) -> None:
        snap = PcbSnapshot(
            project_name="FaultyBoard",
            pcb_name="PCB_Bad",
            board_outline=PcbBoardOutline(0.0, 0.0, 40.0, 40.0),
            components=[
                PcbComponent(designator="U1", name="STM32F103C8T6", layer=LAYER_TOP, x_mm=10.0, y_mm=10.0, width_mm=7.0, height_mm=7.0),
                # Decoupling cap C1 placed 25mm away from U1 VDD (>12mm -> ERROR)
                PcbComponent(designator="C1", name="100nF", layer=LAYER_TOP, x_mm=35.0, y_mm=10.0, width_mm=2.0, height_mm=1.2),
                # Crystal Y1 placed 22mm away from U1 (>12mm -> WARNING)
                PcbComponent(designator="Y1", name="8MHz", layer=LAYER_TOP, x_mm=32.0, y_mm=25.0, width_mm=3.2, height_mm=2.5),
                # R1 overlaps R2 courtyard on same top layer -> ERROR
                PcbComponent(designator="R1", name="10k", layer=LAYER_TOP, x_mm=20.0, y_mm=20.0, width_mm=2.4, height_mm=1.4),
                PcbComponent(designator="R2", name="10k", layer=LAYER_TOP, x_mm=20.8, y_mm=20.2, width_mm=2.4, height_mm=1.4),
            ],
            pads=[
                PcbPad(component="U1", number="24", net="3V3", layer=LAYER_TOP, x_mm=10.0, y_mm=10.0, width_mm=0.8, height_mm=0.8),
                PcbPad(component="C1", number="1", net="3V3", layer=LAYER_TOP, x_mm=35.0, y_mm=9.5, width_mm=0.8, height_mm=0.8),
                PcbPad(component="C1", number="2", net="GND", layer=LAYER_TOP, x_mm=35.0, y_mm=10.5, width_mm=0.8, height_mm=0.8),
                # Pad sitting only 0.10mm from right edge (x=39.5, width=0.8 -> right edge 39.9 -> 0.10mm < 0.30mm)
                PcbPad(component="R1", number="1", net="SIG", layer=LAYER_TOP, x_mm=39.5, y_mm=30.0, width_mm=0.8, height_mm=0.8),
                # PTH pad colliding with silkscreen
                PcbPad(component="R2", number="1", net="SIG", layer=LAYER_MULTI, x_mm=20.0, y_mm=30.0, width_mm=1.4, height_mm=1.4),
            ],
            vias=[
                # Tiny non-JLCPCB via (drill 0.15mm, dia 0.25mm -> ring 0.05mm -> ERROR)
                PcbVia(net="3V3", x_mm=15.0, y_mm=15.0, hole_mm=0.15, diameter_mm=0.25),
            ],
            tracks=[
                # Too narrow signal trace (0.08mm < 0.127mm -> ERROR)
                PcbTrack(net="SPI_CLK", layer=LAYER_TOP, start_x_mm=10, start_y_mm=10, end_x_mm=20, end_y_mm=10, width_mm=0.08),
                # Narrow power rail trace (0.15mm < 0.30mm -> WARNING)
                PcbTrack(net="VBUS_5V", layer=LAYER_TOP, start_x_mm=10, start_y_mm=12, end_x_mm=20, end_y_mm=12, width_mm=0.15),
            ],
            silk_texts=[
                # Direct overlap on R2.1 pad + tiny height 0.5mm (<0.80mm)
                PcbSilkText(layer=LAYER_TOP_SILK, text="R2", x_mm=20.0, y_mm=30.0, height_mm=0.50, stroke_mm=0.10),
            ],
            ratline_count=3,
            ratline_nets=["GND", "3V3"],
            drc_passed=False,
            drc_raw=[
                {
                    "name": "Connection Error",
                    "list": [
                        {
                            "name": "3V3",
                            "list": [
                                {
                                    "errorType": "Connection Error",
                                    "obj1": {"typeName": "SMD Pad", "suffix": "(3V3): U1_24"},
                                    "net": "3V3",
                                    "explanation": {"str": "{obj1} is disconnected from other objects"},
                                },
                                {
                                    "errorType": "Connection Error",
                                    "obj1": {"typeName": "SMD Pad", "suffix": "(3V3): C1_1"},
                                    "net": "3V3",
                                    "explanation": {"str": "{obj1} is disconnected from other objects"},
                                },
                            ],
                        }
                    ],
                }
            ],
        )

        rep = audit_pcb_snapshot(snap)
        self.assertFalse(rep.passed)
        self.assertEqual(rep.drc_count, 2)  # Live JLCEDA 3-level DRC tree properly flattened!
        self.assertTrue(any("SMD Pad (3V3): U1_24" in f.message for f in rep.findings))
        codes = {f.code for f in rep.findings}
        expected_codes = {
            "PCB_DRC_VIOLATION",
            "PCB_UNROUTED_RATLINE",
            "PCB_DECOUPLING_CAP_TOO_FAR",
            "PCB_CRYSTAL_TOO_FAR",
            "PCB_SILKSCREEN_ON_PAD",
            "PCB_SILKSCREEN_UNREADABLE",
            "PCB_TRACE_TOO_NARROW",
            "PCB_POWER_TRACE_TOO_NARROW",
            "PCB_VIA_DFM_VIOLATION",
            "PCB_BOARD_EDGE_CLEARANCE",
            "PCB_COMPONENT_COURTYARD_OVERLAP",
        }
        self.assertTrue(expected_codes.issubset(codes), msg=f"Missing: {expected_codes - codes}")

    def test_epcb2_offline_parser_and_live_mil_payload_conversion(self) -> None:
        # 1000 mil = 25.4 mm
        epcb2_lines = [
            json.dumps(["POLY", "p1", "", 0, LAYER_BOARD_OUTLINE, 0, "", 10, ["L", 0, 0, 1000, 0, 1000, 1000, 0, 1000, 0, 0]]),
            json.dumps(["COMPONENT", "c_u1", "", LAYER_TOP, 0, 500, 500, 0, {"DeviceName": "ESP32-S3"}]),
            json.dumps(["ATTR", "a1", "c_u1", 0, "Designator", "U1"]),
            json.dumps(["PAD", "pad1", "c_u1", 0, LAYER_TOP, 0, "3V3", "2", 500, 500, ["RECT", 30, 30]]),
            json.dumps(["VIA", "v1", "", 0, "GND", "default", 400, 400, 12, 24]),
            json.dumps(["LINE", "l1", "", 0, LAYER_TOP, 0, "3V3", 500, 500, 400, 500, 15]),
            json.dumps(["STRING", "s1", "", 0, LAYER_TOP_SILK, 0, 200, 200, "U1", "default", 40, 6, 0, 0, 0, 0]),
        ]
        snap = parse_epcb2_text("\n".join(epcb2_lines), project_name="OfflineTest", pcb_name="PCB1")
        self.assertIsNotNone(snap.board_outline)
        assert snap.board_outline is not None
        self.assertAlmostEqual(snap.board_outline.width_mm, 25.4, places=2)
        self.assertEqual(snap.components[0].designator, "U1")
        self.assertEqual(snap.pads[0].component, "U1")
        self.assertAlmostEqual(snap.vias[0].hole_mm, 12 * 0.0254, places=3)
        self.assertAlmostEqual(snap.tracks[0].width_mm, 15 * 0.0254, places=3)

        # Live mil payload roundtrip
        live_snap = snapshot_from_live_payload(
            {
                "projectName": "LiveProj",
                "pcbName": "PCB1",
                "units": "mil",
                "components": [{"designator": "U1", "name": "RP2040", "layer": 1, "xMil": 500, "yMil": 500}],
                "pads": [{"component": "U1", "number": "1", "net": "3V3", "layer": 1, "xMil": 500, "yMil": 500, "widthMil": 24, "heightMil": 24}],
                "outlinePointsMil": [[0, 0], [1000, 1000]],
                "ratlineCount": 0,
                "drcPassed": True,
                "drcRaw": [],
            }
        )
        self.assertAlmostEqual(live_snap.components[0].x_mm, 12.7, places=2)
        self.assertEqual(live_snap.board_outline.width_mm if live_snap.board_outline else 0, 25.4)

    def test_schematic_bom_parity_rooms_cli_and_mcp_tool(self) -> None:
        sch_ir = HardwareIR(
            project_name="ParityBoard",
            source_kind="unit-test",
            source_path="test://sch",
            components=[
                ComponentIR(designator="U1", name="ESP32-S3", device="ESP32-S3", role="mcu"),
                ComponentIR(designator="C1", name="100nF", device="CAP", role="passive"),
                ComponentIR(designator="U2", name="AMS1117-3.3", device="AMS1117-3.3", role="ic"),
            ],
            nets=[NetIR(name="3V3", is_power=True, endpoints=[PinRef("U1", "2", "3V3"), PinRef("C1", "1", "1")])],
        )
        rep = audit_pcb_snapshot(_clean_snapshot(), schematic_ir=sch_ir)
        codes = {f.code for f in rep.findings}
        self.assertIn("PCB_MISSING_SCHEMATIC_PART", codes)  # U2 missing from PCB
        self.assertIn("PCB_EXTRA_UNSCHEMATIC_PART", codes)  # Y1, J1 extra on PCB
        self.assertGreaterEqual(len(rep.room_groups), 2)

        # CLI parser accepts pcb-audit
        parser = build_parser()
        ns = parser.parse_args(["pcb-audit", "--live", "--project", "MyBoard", "--pcb", "PCB1", "--format", "json"])
        self.assertEqual(ns.command, "pcb-audit")
        self.assertTrue(ns.live)
        self.assertEqual(ns.pcb, "PCB1")

        # Live JS probe generator renders cleanly
        js = generate_live_pcb_audit_js(pcb_name="PCB1")
        self.assertIn("eda.pcb_Drc.check(true, false, true)", js)
        self.assertIn("eda.pcb_Document.getRatlines", js)

        # 12th MCP tool `pinsync_pcb_audit` via JSON-RPC over offline JSON snapshot
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_file = Path(tmpdir) / "board.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "projectName": "McpBoard",
                        "pcbName": "PCB1",
                        "units": "mm",
                        "board_outline": {"min_x_mm": 0, "min_y_mm": 0, "max_x_mm": 40, "max_y_mm": 30},
                        "components": [
                            {"designator": "U1", "name": "ESP32", "layer": 1, "x_mm": 20, "y_mm": 15, "width_mm": 8, "height_mm": 8},
                            {"designator": "C1", "name": "100nF", "layer": 1, "x_mm": 14, "y_mm": 15, "width_mm": 2, "height_mm": 1.2},
                        ],
                        "pads": [
                            {"component": "U1", "number": "2", "net": "3V3", "layer": 1, "x_mm": 16, "y_mm": 15, "width_mm": 0.8, "height_mm": 0.8},
                            {"component": "C1", "number": "1", "net": "3V3", "layer": 1, "x_mm": 14, "y_mm": 14.5, "width_mm": 0.8, "height_mm": 0.8},
                            {"component": "C1", "number": "2", "net": "GND", "layer": 1, "x_mm": 14, "y_mm": 15.5, "width_mm": 0.8, "height_mm": 0.8},
                        ],
                        "vias": [{"net": "GND", "x_mm": 12, "y_mm": 15.5, "hole_mm": 0.30, "diameter_mm": 0.60}],
                        "tracks": [{"net": "3V3", "layer": 1, "start_x_mm": 14, "start_y_mm": 14.5, "end_x_mm": 16, "end_y_mm": 15, "width_mm": 0.40}],
                        "silk_texts": [{"layer": 3, "text": "U1", "x_mm": 20, "y_mm": 22, "height_mm": 1.0, "stroke_mm": 0.18}],
                        "ratline_count": 0,
                        "drc_passed": True,
                        "drc_raw": [],
                    }
                ),
                encoding="utf-8",
            )
            # Also verify loader from file works directly
            loaded = load_pcb_snapshot(snap_file)
            self.assertEqual(loaded.project_name, "McpBoard")

            mcp_res = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": "pinsync_pcb_audit", "arguments": {"source": str(snap_file)}},
                }
            )
            assert mcp_res is not None
            self.assertFalse(mcp_res["result"]["isError"])
            self.assertTrue(mcp_res["result"]["structuredContent"]["passed"])

    def test_rule15_trace_bend_angles_accepts_135_and_pad_fanout_flags_acute_and_90(self) -> None:
        # 1. Clean 135-deg trapezoid miter (vertical -> 45-deg -> horizontal), normal 90-deg T-junction,
        #    and pad/via-centered 45/90 fanouts must ALL pass with 0 findings.
        snap_ok = _clean_snapshot()
        snap_ok.tracks.extend(
            [
                # Standard 135-deg trapezoid transition on 3V3 (two 135-deg obtuse bends)
                PcbTrack(net="3V3", layer=LAYER_TOP, start_x_mm=10.0, start_y_mm=10.0, end_x_mm=10.0, end_y_mm=14.0, width_mm=0.40),
                PcbTrack(net="3V3", layer=LAYER_TOP, start_x_mm=10.0, start_y_mm=14.0, end_x_mm=12.0, end_y_mm=16.0, width_mm=0.40),
                PcbTrack(net="3V3", layer=LAYER_TOP, start_x_mm=12.0, start_y_mm=16.0, end_x_mm=16.0, end_y_mm=16.0, width_mm=0.40),
                # Normal 90-deg T-junction on SPI_SCK (should NOT warn)
                PcbTrack(net="SPI_SCK", layer=LAYER_TOP, start_x_mm=30.0, start_y_mm=10.0, end_x_mm=34.0, end_y_mm=10.0, width_mm=0.20),
                PcbTrack(net="SPI_SCK", layer=LAYER_TOP, start_x_mm=34.0, start_y_mm=10.0, end_x_mm=38.0, end_y_mm=10.0, width_mm=0.20),
                PcbTrack(net="SPI_SCK", layer=LAYER_TOP, start_x_mm=34.0, start_y_mm=10.0, end_x_mm=34.0, end_y_mm=14.0, width_mm=0.20),
                # 45-deg acute fanout anchored right on GND via (17.0, 20.5) -> covered by via copper, 0 false positives
                PcbTrack(net="GND", layer=LAYER_TOP, start_x_mm=17.0, start_y_mm=20.5, end_x_mm=17.0, end_y_mm=24.0, width_mm=0.30),
                PcbTrack(net="GND", layer=LAYER_TOP, start_x_mm=17.0, start_y_mm=20.5, end_x_mm=19.0, end_y_mm=22.5, width_mm=0.30),
            ]
        )
        rep_ok = audit_pcb_snapshot(snap_ok)
        angle_codes_ok = {
            f.code for f in rep_ok.findings if f.code in ("PCB_ACUTE_TRACE_BEND", "PCB_RIGHT_ANGLE_TRACE_BEND")
        }
        self.assertEqual(angle_codes_ok, set(), msg=rep_ok.to_markdown())
        self.assertTrue(rep_ok.passed, msg=rep_ok.to_markdown())

        # 2. Free-standing acute 45-deg bend (ERROR), acute Y-junction (ERROR), and 90-deg corner (WARNING)
        snap_bad = _clean_snapshot()
        snap_bad.tracks.extend(
            [
                # Free-standing 45-deg acute acid-trap bend at (28.0, 28.0)
                PcbTrack(net="UART_TX", layer=LAYER_TOP, start_x_mm=28.0, start_y_mm=24.0, end_x_mm=28.0, end_y_mm=28.0, width_mm=0.20),
                PcbTrack(net="UART_TX", layer=LAYER_TOP, start_x_mm=28.0, start_y_mm=28.0, end_x_mm=30.0, end_y_mm=26.0, width_mm=0.20),
                # Free-standing 90-deg right-angle bend at (35.0, 28.0)
                PcbTrack(net="UART_RX", layer=LAYER_TOP, start_x_mm=35.0, start_y_mm=24.0, end_x_mm=35.0, end_y_mm=28.0, width_mm=0.20),
                PcbTrack(net="UART_RX", layer=LAYER_TOP, start_x_mm=35.0, start_y_mm=28.0, end_x_mm=39.0, end_y_mm=28.0, width_mm=0.20),
                # Free-standing acute 45-deg Y-junction at (32.0, 12.0)
                PcbTrack(net="I2C_SCL", layer=LAYER_TOP, start_x_mm=28.0, start_y_mm=12.0, end_x_mm=32.0, end_y_mm=12.0, width_mm=0.20),
                PcbTrack(net="I2C_SCL", layer=LAYER_TOP, start_x_mm=32.0, start_y_mm=12.0, end_x_mm=36.0, end_y_mm=12.0, width_mm=0.20),
                PcbTrack(net="I2C_SCL", layer=LAYER_TOP, start_x_mm=32.0, start_y_mm=12.0, end_x_mm=34.0, end_y_mm=14.0, width_mm=0.20),
            ]
        )
        rep_bad = audit_pcb_snapshot(snap_bad)
        self.assertFalse(rep_bad.passed)
        acute_findings = [f for f in rep_bad.findings if f.code == "PCB_ACUTE_TRACE_BEND"]
        right_findings = [f for f in rep_bad.findings if f.code == "PCB_RIGHT_ANGLE_TRACE_BEND"]
        self.assertEqual(len(acute_findings), 2, msg=rep_bad.to_markdown())  # 45-deg bend + acute Y-junction
        self.assertTrue(all(f.severity == "ERROR" for f in acute_findings))
        self.assertEqual(len(right_findings), 1, msg=rep_bad.to_markdown())  # 90-deg corner
        self.assertEqual(right_findings[0].severity, "WARNING")


if __name__ == "__main__":
    unittest.main()
