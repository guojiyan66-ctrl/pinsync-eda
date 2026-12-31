"""Unit tests for the net-aware PCB modular room pre-placement engine (`pinsync pcb-place`)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
