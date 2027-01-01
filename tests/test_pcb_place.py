"""Unit tests for the net-aware PCB modular room pre-placement engine (`pinsync pcb-place`)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import zipfile

from pinsync_eda.cli import build_parser
from pinsync_eda.ir import ComponentIR, HardwareIR, NetIR, PinRef
from pinsync_eda.mcp_server import handle_jsonrpc_message
from pinsync_eda.pcb_audit import (
    PcbBoardOutline,
    PcbComponent,
    PcbPad,
    PcbSnapshot,
    audit_pcb_snapshot,
)
from pinsync_eda.pcb_finish import (
    PcbFinishReport,
    audit_gerber_release_zip,
    build_gnd_pour_rect_mil,
    compute_pcb_power_budget,
    evaluate_fab_export_gate,
    generate_pcb_finish_script,
)
from pinsync_eda.pcb_place import (
    generate_pcb_place_script,
    place_pcb_components,
    plan_pcb_room_placement,
)


def _stacked_pcb_snapshot() -> PcbSnapshot:
    """Simulate a fresh post-importChanges PCB where all components are stacked on top of each other."""
    comps = [
        PcbComponent(id="u1", designator="U1", name="STM32F103C8T6", footprint="LQFP-48", x_mm=10.0, y_mm=10.0),
        PcbComponent(id="y1", designator="Y1", name="8MHz", footprint="SMD-3225", x_mm=45.0, y_mm=45.0),
        PcbComponent(id="c1", designator="C1", name="100nF", footprint="C0805", x_mm=48.0, y_mm=10.0),
        PcbComponent(id="c2", designator="C2", name="10uF", footprint="C0805", x_mm=48.0, y_mm=10.0),
        PcbComponent(id="u2", designator="U2", name="AMS1117-3.3", footprint="SOT-223", x_mm=10.0, y_mm=10.0),
        PcbComponent(id="j1", designator="J1", name="TYPE-C-16P", footprint="USB-C", x_mm=10.0, y_mm=10.0),
        PcbComponent(id="j2", designator="J2", name="SWD-4P", footprint="HDR-TH_4P", x_mm=10.0, y_mm=10.0),
        PcbComponent(id="r1", designator="R1", name="10k", footprint="R0805", x_mm=10.0, y_mm=10.0),
    ]
    pads = [
        PcbPad(component="U1", number="1", net="3V3", x_mm=6.0, y_mm=6.0, width_mm=0.8, height_mm=0.8),
        PcbPad(component="U1", number="24", net="GND", x_mm=14.0, y_mm=14.0, width_mm=0.8, height_mm=0.8),
        PcbPad(component="Y1", number="1", net="OSC_IN", x_mm=44.0, y_mm=44.0, width_mm=1.0, height_mm=1.0),
        PcbPad(component="Y1", number="2", net="OSC_OUT", x_mm=46.0, y_mm=46.0, width_mm=1.0, height_mm=1.0),
        PcbPad(component="C1", number="1", net="3V3", x_mm=47.0, y_mm=10.0, width_mm=1.0, height_mm=1.2),
        PcbPad(component="C1", number="2", net="GND", x_mm=49.0, y_mm=10.0, width_mm=1.0, height_mm=1.2),
        PcbPad(component="C2", number="1", net="3V3", x_mm=47.0, y_mm=10.0, width_mm=1.0, height_mm=1.2),
        PcbPad(component="C2", number="2", net="GND", x_mm=49.0, y_mm=10.0, width_mm=1.0, height_mm=1.2),
        PcbPad(component="U2", number="2", net="3V3", x_mm=8.0, y_mm=8.0, width_mm=1.5, height_mm=1.5),
        PcbPad(component="U2", number="3", net="VBUS_5V", x_mm=12.0, y_mm=12.0, width_mm=1.5, height_mm=1.5),
        PcbPad(component="J1", number="A4", net="VBUS_5V", x_mm=7.0, y_mm=7.0, width_mm=1.2, height_mm=1.2),
        PcbPad(component="J1", number="A1", net="GND", x_mm=13.0, y_mm=13.0, width_mm=1.2, height_mm=1.2),
        PcbPad(component="J2", number="1", net="3V3", x_mm=7.0, y_mm=10.0, width_mm=1.5, height_mm=1.5),
        PcbPad(component="J2", number="4", net="SWCLK", x_mm=14.6, y_mm=10.0, width_mm=1.5, height_mm=1.5),
        PcbPad(component="R1", number="1", net="3V3", x_mm=9.0, y_mm=10.0, width_mm=1.0, height_mm=1.2),
        PcbPad(component="R1", number="2", net="NRST", x_mm=11.0, y_mm=10.0, width_mm=1.0, height_mm=1.2),
    ]
    return PcbSnapshot(
        project_name="StackedTestBoard",
        pcb_name="PCB1",
        components=comps,
        pads=pads,
        board_outline=PcbBoardOutline(min_x_mm=0.0, min_y_mm=0.0, max_x_mm=70.0, max_y_mm=55.0),
    )


def _apply_plan_to_snapshot(snap: PcbSnapshot, placements: list) -> PcbSnapshot:
    pos_by_des = {p.designator: (p.x_mm, p.y_mm) for p in placements}
    delta_by_des: dict[str, tuple[float, float]] = {}
    new_comps = []
    for c in snap.components:
        nx, ny = pos_by_des[c.designator]
        delta_by_des[c.designator] = (nx - c.x_mm, ny - c.y_mm)
        new_comps.append(
            PcbComponent(
                id=c.id,
                designator=c.designator,
                name=c.name,
                footprint=c.footprint,
                layer=c.layer,
                x_mm=nx,
                y_mm=ny,
                rotation=c.rotation,
            )
        )
    new_pads = []
    for p in snap.pads:
        dx, dy = delta_by_des.get(p.component, (0.0, 0.0))
        new_pads.append(
            PcbPad(
                component=p.component,
                number=p.number,
                net=p.net,
                layer=p.layer,
                x_mm=p.x_mm + dx,
                y_mm=p.y_mm + dy,
                width_mm=p.width_mm,
                height_mm=p.height_mm,
            )
        )
    return PcbSnapshot(
        project_name=snap.project_name,
        pcb_name=snap.pcb_name,
        components=new_comps,
        pads=new_pads,
        board_outline=snap.board_outline,
    )


class TestPcbRoomPrePlacer(unittest.TestCase):
    def test_eliminates_courtyard_overlaps_and_snaps_crystal_and_decoupling_caps(self) -> None:
        snap = _stacked_pcb_snapshot()
        before = audit_pcb_snapshot(snap)
        before_codes = {f.code for f in before.findings}
        self.assertIn("PCB_COMPONENT_COURTYARD_OVERLAP", before_codes)
        self.assertIn("PCB_CRYSTAL_TOO_FAR", before_codes)
        self.assertIn("PCB_DECOUPLING_CAP_TOO_FAR", before_codes)

        plan = plan_pcb_room_placement(snap)
        self.assertEqual(plan.placed_count, len(snap.components))
        self.assertGreaterEqual(plan.room_count, 3)

        moved_snap = _apply_plan_to_snapshot(snap, plan.placements)
        after = audit_pcb_snapshot(moved_snap)
        after_codes = {f.code for f in after.findings}
        self.assertNotIn("PCB_COMPONENT_COURTYARD_OVERLAP", after_codes, msg=after.to_markdown())
        self.assertNotIn("PCB_CRYSTAL_TOO_FAR", after_codes, msg=after.to_markdown())
        self.assertNotIn("PCB_DECOUPLING_CAP_TOO_FAR", after_codes, msg=after.to_markdown())
        self.assertTrue(after.passed, msg=after.to_markdown())

        js = generate_pcb_place_script(plan, import_changes=True)
        self.assertIn("pcb_PrimitiveComponent.modify", js)
        self.assertIn("pcb_Document.importChanges", js)
        node = shutil.which("node")
        if node:
            res = subprocess.run(
                [node, "-e", "new Function('return async function(){' + process.argv[1] + '\\n}')", js],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_cli_and_mcp_pcb_place_dry_run(self) -> None:
        parser = build_parser()
        ns = parser.parse_args(
            ["pcb-place", "--live", "--apply-live", "--import-changes", "--board-width", "65", "--board-height", "50", "--format", "json"]
        )
        self.assertEqual(ns.command, "pcb-place")
        self.assertTrue(ns.apply_live)
        self.assertTrue(ns.import_changes)
        self.assertEqual(ns.board_width, 65.0)

        snap = _stacked_pcb_snapshot()
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_file = Path(tmpdir) / "stacked_pcb.json"
            snap_file.write_text(
                json.dumps(
                    {
                        "project_name": snap.project_name,
                        "pcb_name": snap.pcb_name,
                        "board_outline": {
                            "min_x_mm": 0.0,
                            "min_y_mm": 0.0,
                            "max_x_mm": 70.0,
                            "max_y_mm": 55.0,
                        },
                        "components": [
                            {
                                "id": c.id,
                                "designator": c.designator,
                                "name": c.name,
                                "footprint": c.footprint,
                                "x_mm": c.x_mm,
                                "y_mm": c.y_mm,
                            }
                            for c in snap.components
                        ],
                        "pads": [
                            {
                                "component": p.component,
                                "number": p.number,
                                "net": p.net,
                                "x_mm": p.x_mm,
                                "y_mm": p.y_mm,
                                "width_mm": p.width_mm,
                                "height_mm": p.height_mm,
                            }
                            for p in snap.pads
                        ],
                    }
                ),
                encoding="utf-8",
            )
            out_dir = Path(tmpdir) / "place_out"
            resp = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {
                        "name": "pinsync_pcb_place",
                        "arguments": {"source": str(snap_file), "out": str(out_dir)},
                    },
                }
            )
            assert resp is not None
            self.assertFalse(resp["result"]["isError"])
            sc = resp["result"]["structuredContent"]
            self.assertEqual(sc["placed_count"], 8)
            self.assertTrue((out_dir / "pcb_place.js").exists())
            self.assertTrue((out_dir / "pcb_place_report.json").exists())

    def test_hpwl_rotation_reduces_wirelength_and_reserves_m3_mounting_holes(self) -> None:
        # Place U1 on the left and a 2-pin resistor R1 on the right with its connected signal pad facing away (180 deg)
        comps = [
            PcbComponent(id="u1", designator="U1", name="STM32F103C8T6", footprint="LQFP-48", x_mm=10.0, y_mm=10.0),
            PcbComponent(id="r1", designator="R1", name="1k", footprint="R0805", x_mm=20.0, y_mm=10.0),
        ]
        pads = [
            PcbPad(component="U1", number="1", net="SIG_A", x_mm=14.0, y_mm=10.0, width_mm=0.8, height_mm=0.8),
            PcbPad(component="U1", number="2", net="SIG_B", x_mm=14.0, y_mm=12.0, width_mm=0.8, height_mm=0.8),
            PcbPad(component="U1", number="3", net="3V3", x_mm=6.0, y_mm=10.0, width_mm=0.8, height_mm=0.8),
            PcbPad(component="U1", number="4", net="GND", x_mm=6.0, y_mm=6.0, width_mm=0.8, height_mm=0.8),
            # Make pad 1 (SIG_A) sit far on the +X side of R1 so rotating 180 deg pulls SIG_A closer to U1
            PcbPad(component="R1", number="1", net="SIG_A", x_mm=22.0, y_mm=10.0, width_mm=1.0, height_mm=1.2),
            PcbPad(component="R1", number="2", net="GND", x_mm=18.0, y_mm=10.0, width_mm=1.0, height_mm=1.2),
        ]
        snap = PcbSnapshot(
            project_name="HpwlBoard",
            pcb_name="PCB1",
            components=comps,
            pads=pads,
            board_outline=PcbBoardOutline(min_x_mm=0.0, min_y_mm=0.0, max_x_mm=60.0, max_y_mm=50.0),
        )
        plan = plan_pcb_room_placement(
            snap,
            optimize_orientation=True,
            draw_board_outline=True,
            corner_radius_mm=2.5,
            mounting_holes=True,
            tidy_silkscreen=True,
        )
        self.assertLessEqual(plan.after_hpwl_mm, plan.before_hpwl_mm)
        self.assertGreaterEqual(plan.rotated_count, 1)
        self.assertEqual(len(plan.mounting_holes), 4)
        # Ensure zero placed components collide with any reserved M3 mounting hole
        for h in plan.mounting_holes:
            for p in plan.placements:
                dist = ((p.x_mm - h["xMm"]) ** 2 + (p.y_mm - h["yMm"]) ** 2) ** 0.5
                self.assertGreater(dist, 3.0, msg=f"{p.designator} overlaps mounting hole {h['name']}")

        js = generate_pcb_place_script(plan)
        self.assertIn("pcb_MathPolygon.createPolygon", js)
        self.assertIn("pcb_PrimitivePad.create", js)
        self.assertIn("pcb_PrimitiveAttribute.modify", js)
        self.assertIn('"tidySilkscreen": true', js)

    def test_pcb_finish_cli_pour_geometry_and_js_syntax(self) -> None:
        parser = build_parser()
        ns = parser.parse_args(
            [
                "pcb-finish",
                "--autoroute",
                "--autoroute-mode",
                "completion",
                "--pour-gnd",
                "--tidy-silkscreen",
                "--export-fab",
                "--out",
                "tmp/fab_test",
                "--format",
                "json",
            ]
        )
        self.assertEqual(ns.command, "pcb-finish")
        self.assertTrue(ns.autoroute)
        self.assertTrue(ns.pour_gnd)
        self.assertTrue(ns.tidy_silkscreen)
        self.assertTrue(ns.export_fab)

        pour_rect = build_gnd_pour_rect_mil(origin_mm=(0.0, 0.0), size_mm=(70.0, 55.0), edge_inset_mm=0.2)
        # Enforces JLCPCB safe >= 0.35mm inset even if caller requests 0.2mm
        self.assertGreaterEqual(pour_rect["edgeInsetMil"], 13.5)
        self.assertAlmostEqual(pour_rect["widthMil"], round((70.0 - 0.7) / 0.0254, 1), places=1)

        node = shutil.which("node")
        for action in ("autoroute_start", "autoroute_status", "pour_gnd", "export_fab"):
            js = generate_pcb_finish_script({"action": action, "pcbName": "PCB1", "pourNet": "GND", "layers": [1, 2]})
            self.assertIn("pcb_PrimitivePour.create", js)
            self.assertIn("pcb_Document.startAutoRouting", js)
            self.assertIn("pcb_ManufactureData.getGerberFile", js)
            if node:
                res = subprocess.run(
                    [node, "-e", "new Function('return async function(){' + process.argv[1] + '\\n}')", js],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)

        rep = PcbFinishReport(
            project_name="Demo",
            pcb_name="PCB1",
            autoroute_requested=True,
            autoroute_status="completed",
            pour_gnd_requested=True,
            pours_created=[{"layer": 1, "net": "GND"}, {"layer": 2, "net": "GND"}],
            copper_rebuilt=True,
            tidy_silkscreen_requested=True,
            silkscreen_moved_count=5,
            export_fab_requested=True,
            fab_files={"gerber": "tmp/fab/Demo_Gerber.zip"},
        )
        md = rep.to_markdown()
        self.assertIn("GND Copper Pour", md)
        self.assertIn("Demo_Gerber.zip", md)

    def test_usb_edge_flush_crystal_load_caps_and_new_audit_gates(self) -> None:
        # Build a realistic board with USB-C (signal pads on +Y -> opening on -Y -> must rotate 180 on TOP edge),
        # STM32 with OSC pins on bottom, crystal Y1, and crystal load caps C6/C7 initially stranded far away.
        comps = [
            PcbComponent(id="u1", designator="U1", name="STM32F103C8T6", footprint="LQFP-48", x_mm=30.0, y_mm=25.0),
            PcbComponent(id="j1", designator="J1", name="TYPE-C-16P", footprint="USB-C", x_mm=20.0, y_mm=20.0),
            PcbComponent(id="y1", designator="Y1", name="8MHz", footprint="SMD-3225", x_mm=10.0, y_mm=10.0),
            PcbComponent(id="c6", designator="C6", name="22pF", footprint="C0805", x_mm=55.0, y_mm=45.0),
            PcbComponent(id="c7", designator="C7", name="22pF", footprint="C0805", x_mm=58.0, y_mm=45.0),
        ]
        pads = [
            PcbPad(component="U1", number="5", net="OSC_IN", x_mm=29.0, y_mm=21.0, width_mm=0.6, height_mm=0.6),
            PcbPad(component="U1", number="6", net="OSC_OUT", x_mm=31.0, y_mm=21.0, width_mm=0.6, height_mm=0.6),
            PcbPad(component="U1", number="1", net="3V3", x_mm=26.0, y_mm=21.0, width_mm=0.6, height_mm=0.6),
            PcbPad(component="U1", number="8", net="GND", x_mm=34.0, y_mm=21.0, width_mm=0.6, height_mm=0.6),
            # USB-C signal pads at y=22.4 (above origin y=20.0), shield tabs at y=17.6..22.0
            PcbPad(component="J1", number="A4", net="VBUS_5V", layer=1, x_mm=18.0, y_mm=22.4, width_mm=0.6, height_mm=1.0),
            PcbPad(component="J1", number="A5", net="CC1", layer=1, x_mm=19.5, y_mm=22.4, width_mm=0.6, height_mm=1.0),
            PcbPad(component="J1", number="B5", net="CC2", layer=1, x_mm=20.5, y_mm=22.4, width_mm=0.6, height_mm=1.0),
            PcbPad(component="J1", number="B4", net="VBUS_5V", layer=1, x_mm=22.0, y_mm=22.4, width_mm=0.6, height_mm=1.0),
            PcbPad(component="J1", number="13", net="GND", layer=12, x_mm=15.7, y_mm=17.6, width_mm=1.4, height_mm=2.0),
            PcbPad(component="J1", number="14", net="GND", layer=12, x_mm=24.3, y_mm=17.6, width_mm=1.4, height_mm=2.0),
            PcbPad(component="Y1", number="1", net="OSC_IN", x_mm=8.5, y_mm=10.0, width_mm=1.0, height_mm=1.2),
            PcbPad(component="Y1", number="2", net="OSC_OUT", x_mm=11.5, y_mm=10.0, width_mm=1.0, height_mm=1.2),
            PcbPad(component="C6", number="1", net="OSC_IN", x_mm=54.0, y_mm=45.0, width_mm=1.0, height_mm=1.2),
            PcbPad(component="C6", number="2", net="GND", x_mm=56.0, y_mm=45.0, width_mm=1.0, height_mm=1.2),
            PcbPad(component="C7", number="1", net="OSC_OUT", x_mm=57.0, y_mm=45.0, width_mm=1.0, height_mm=1.2),
            PcbPad(component="C7", number="2", net="GND", x_mm=59.0, y_mm=45.0, width_mm=1.0, height_mm=1.2),
            # Duplicate colliding mounting holes MH3 + MH3_dup (Rule 11 test)
            PcbPad(component="", number="MH3", net="", layer=12, x_mm=4.5, y_mm=45.5, width_mm=5.8, height_mm=5.8),
            PcbPad(component="", number="MH3", net="", layer=12, x_mm=6.0, y_mm=45.5, width_mm=5.8, height_mm=5.8),
        ]
        bad_snap = PcbSnapshot(
            project_name="GateTest",
            pcb_name="PCB1",
            components=comps,
            pads=pads,
            ratline_count=12,
            board_outline=PcbBoardOutline(min_x_mm=0.0, min_y_mm=0.0, max_x_mm=65.0, max_y_mm=55.0),
        )
        bad_audit = audit_pcb_snapshot(bad_snap)
        bad_codes = {f.code for f in bad_audit.findings}
        self.assertIn("PCB_MOUNTING_HOLE_COLLISION", bad_codes)
        self.assertIn("PCB_CRYSTAL_LOAD_CAP_TOO_FAR", bad_codes)
        self.assertIn("PCB_EDGE_CONNECTOR_NOT_AT_EDGE", bad_codes)

        # Fab export safety gate MUST block when unrouted ratlines or hole collisions exist
        blocked = evaluate_fab_export_gate(bad_audit.to_dict())
        self.assertIn("unrouted ratline", blocked)
        self.assertIn("PCB_MOUNTING_HOLE_COLLISION", blocked)

        # Now plan placement and verify J1 rotates 180 deg flush at TOP edge and C6/C7 pair right next to Y1
        plan = plan_pcb_room_placement(
            bad_snap,
            draw_board_outline=True,
            mounting_holes=True,
            tidy_silkscreen=True,
        )
        by_des = {p.designator: p for p in plan.placements}
        self.assertEqual(by_des["J1"].rotation, 180.0)
        # J1 must sit flush near top edge (within 6 mm of board height)
        self.assertGreater(by_des["J1"].y_mm, plan.board_size_mm[1] - 6.0)
        # C6 and C7 must sit tightly beside Y1 (<= 7 mm)
        dist_c6_y1 = ((by_des["C6"].x_mm - by_des["Y1"].x_mm) ** 2 + (by_des["C6"].y_mm - by_des["Y1"].y_mm) ** 2) ** 0.5
        dist_c7_y1 = ((by_des["C7"].x_mm - by_des["Y1"].x_mm) ** 2 + (by_des["C7"].y_mm - by_des["Y1"].y_mm) ** 2) ** 0.5
        self.assertLessEqual(dist_c6_y1, 7.5)
        self.assertLessEqual(dist_c7_y1, 7.5)
        # JS must clean up old MH* holes, case-insensitive PINSYNC_ pours, and emit bodyEnvelopeMil
        js = generate_pcb_place_script(plan)
        self.assertIn("staleHoleIds", js)
        self.assertIn("toUpperCase().startsWith('PINSYNC_')", js)
        self.assertIn("bodyEnvelopeMil", js)

    def test_power_budget_gerber_release_audit_and_auto_fit_compact_outline(self) -> None:
        pb = compute_pcb_power_budget(rail_current_a=0.5, ldo_vin_v=5.0, ldo_vout_v=3.3, ldo_current_a=0.2)
        self.assertTrue(pb["thermal_pass"])
        self.assertGreater(pb["via_03mm_rating_a"], 0.5)
        self.assertLess(pb["trace_500ma_min_mm"], 0.25)

        with tempfile.TemporaryDirectory() as tmpdir:
            good_zip = Path(tmpdir) / "good_gerber.zip"
            with zipfile.ZipFile(good_zip, "w") as zf:
                for fn in (
                    "Gerber_TopLayer.GTL",
                    "Gerber_BottomLayer.GBL",
                    "Gerber_TopSolderMaskLayer.GTS",
                    "Gerber_BottomSolderMaskLayer.GBS",
                    "Gerber_TopSilkscreenLayer.GTO",
                    "Gerber_BoardOutlineLayer.GKO",
                    "Drill_PTH_Through.DRL",
                ):
                    zf.writestr(fn, "G04 test*\nM02*\n")
            ga = audit_gerber_release_zip(good_zip, expected_layers=2)
            self.assertTrue(ga["passed"], msg=ga)
            self.assertEqual(ga["missing_layers"], [])

            bad_zip = Path(tmpdir) / "missing_drill.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("Gerber_TopLayer.GTL", "G04*\n")
            ga_bad = audit_gerber_release_zip(bad_zip, expected_layers=2)
            self.assertFalse(ga_bad["passed"])
            self.assertIn("drill", ga_bad["missing_layers"])

        # Auto-fit outline shrinks oversized board tightly around placed parts with 0 hole collisions
        snap = _stacked_pcb_snapshot()
        plan = plan_pcb_room_placement(snap, draw_board_outline=True, mounting_holes=True, tidy_silkscreen=True)
        self.assertLessEqual(plan.board_size_mm[0], 60.0)
        self.assertEqual(len(plan.mounting_holes), 4)
        for h in plan.mounting_holes:
            for p in plan.placements:
                dist = ((p.x_mm - h["xMm"]) ** 2 + (p.y_mm - h["yMm"]) ** 2) ** 0.5
                self.assertGreater(dist, 3.5, msg=f"{p.designator} collides with auto-fit hole {h['name']}")

        # Verify objs[0] DRC slot auto-heal logic in pcb_finish.js
        fin_js = generate_pcb_finish_script({"action": "pour_gnd", "pcbName": "PCB1", "pourNet": "GND", "layers": [1, 2]})
        self.assertIn("node.objs[0]", fin_js)
        self.assertIn("zoomToBoardOutline", fin_js)

    def test_devkit_dual_header_mechanical_lock_and_bend_healer_js(self) -> None:
        # Simulate a 38P ESP32-DevKitC baseboard with dual 1x19P female headers J1A/J1B + tall peripherals J2/J3/SW1
        comps = [
            PcbComponent(id="j1a", designator="J1A", name="HDR-F_2.54_1x19P", footprint="HDR-1x19P", x_mm=0.0, y_mm=0.0),
            PcbComponent(id="j1b", designator="J1B", name="HDR-F_2.54_1x19P", footprint="HDR-1x19P", x_mm=0.0, y_mm=0.0),
            PcbComponent(id="j2", designator="J2", name="HDR-F_2.54_1x4P", footprint="HDR-1x4P", x_mm=0.0, y_mm=0.0),
            PcbComponent(id="sw1", designator="SW1", name="MSK12C02", footprint="SW_SLIDE", x_mm=0.0, y_mm=0.0),
        ]
        pads: list[PcbPad] = []
        for idx in range(1, 20):
            px = (idx - 10) * 2.54
            pads.append(PcbPad(component="J1A", number=str(idx), net="3V3" if idx == 1 else f"IO_A{idx}", layer=12, x_mm=px, y_mm=0.0, width_mm=1.6, height_mm=1.6))
            pads.append(PcbPad(component="J1B", number=str(idx), net="GND" if idx == 1 else f"IO_B{idx}", layer=12, x_mm=px, y_mm=0.0, width_mm=1.6, height_mm=1.6))
        for idx in range(1, 5):
            pads.append(PcbPad(component="J2", number=str(idx), net=f"IO_B{idx + 1}", layer=12, x_mm=(idx - 2.5) * 2.54, y_mm=0.0, width_mm=1.6, height_mm=1.6))
        pads.extend([
            PcbPad(component="SW1", number="1", net="VBAT", layer=1, x_mm=-2.0, y_mm=0.0, width_mm=1.0, height_mm=1.4),
            PcbPad(component="SW1", number="2", net="VBAT_OUT", layer=1, x_mm=0.0, y_mm=0.0, width_mm=1.0, height_mm=1.4),
            PcbPad(component="SW1", number="3", net="NC", layer=1, x_mm=2.0, y_mm=0.0, width_mm=1.0, height_mm=1.4),
        ])
        snap = PcbSnapshot(project_name="DevKitCarrier", pcb_name="PCB1", components=comps, pads=pads)
        plan = plan_pcb_room_placement(snap, draw_board_outline=True, mounting_holes=True, tidy_silkscreen=True)
        by_des = {p.designator: p for p in plan.placements}
        self.assertAlmostEqual(by_des["J1A"].x_mm, by_des["J1B"].x_mm, places=2)
        self.assertAlmostEqual(abs(by_des["J1B"].y_mm - by_des["J1A"].y_mm), 25.40, places=2)
        self.assertEqual(by_des["J1A"].rotation, 0.0)
        self.assertEqual(by_des["J1B"].rotation, 0.0)
        # SW1 sits flush on RIGHT board edge (inside board by >= 0.4mm for 0 DRC) and J2 stays outside DevKit zone
        self.assertGreater(by_des["SW1"].x_mm, plan.board_size_mm[0] - 8.0)
        y_lo = min(by_des["J1A"].y_mm, by_des["J1B"].y_mm)
        y_hi = max(by_des["J1A"].y_mm, by_des["J1B"].y_mm)
        x_lo = by_des["J1A"].x_mm - by_des["J1A"].width_mm / 2.0
        x_hi = by_des["J1A"].x_mm + by_des["J1A"].width_mm / 2.0
        for tall_d in ("J2", "SW1"):
            tp = by_des[tall_d]
            inside_devkit = (x_lo < tp.x_mm < x_hi) and (y_lo < tp.y_mm < y_hi)
            self.assertFalse(inside_devkit, msg=f"{tall_d} intruded into DevKit socket plug-in zone!")

        # Functional silkscreen labels generated and rendered into pcb_place.js
        lbl_texts = {fl["text"] for fl in plan.functional_labels}
        self.assertIn("ESP32-38P (USB->)", lbl_texts)
        self.assertIn("PWR SW", lbl_texts)
        place_js = generate_pcb_place_script(plan)
        self.assertIn("functionalLabels", place_js)
        self.assertIn("pcb_PrimitiveString.create", place_js)

        # Verify Rule 15 heal_trace_bends action renders cleanly
        heal_js = generate_pcb_finish_script({"action": "heal_trace_bends", "pcbName": "PCB1", "pourNet": "GND"})
        self.assertIn("heal_trace_bends", heal_js)
        self.assertIn("countClearanceDrc", heal_js)


if __name__ == "__main__":
    unittest.main()
