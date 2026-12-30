"""Unit tests for production hardening: smart session selection, dynamic YAML drafting injection, and CLI flags."""

from __future__ import annotations

import json
import unittest
from unittest import mock

from pinsync_eda.cli import build_parser
from pinsync_eda.eco_planner import EcoAction, EcoPlan, generate_lceda_eco_script
from pinsync_eda.extractors import lceda_cli
from pinsync_eda.rules_loader import get_drafting_params
from pinsync_eda.synth_sch import SynthBlock, generate_synth_lceda_script
from pinsync_eda.tidy_sch import generate_tidy_lceda_script


class TestSmartSessionResolution(unittest.TestCase):
    def setUp(self) -> None:
        self.sample_sessions = [
            {
                "sessionId": "sess-old-hung",
                "renderId": 2,
                "status": "alive",
                "origin": "user",
                "path": None,
                "title": "555锂电呼吸灯板_569892 | 嘉立创EDA(专业版) - V4.1.148",
            },
            {
                "sessionId": "sess-closed",
                "renderId": 3,
                "status": "closed",
                "origin": "user",
                "path": None,
                "title": None,
            },
            {
                "sessionId": "sess-blank-home",
                "renderId": 6,
                "status": "alive",
                "origin": "user",
                "path": None,
                "title": "嘉立创EDA(专业版) - V4.1.148",
            },
            {
                "sessionId": "sess-new-responsive",
                "renderId": 5,
                "status": "alive",
                "origin": "user",
                "path": None,
                "title": "555锂电呼吸灯板_569892 | 嘉立创EDA(专业版) - V4.1.148",
            },
            {
                "sessionId": "sess-esp32",
                "renderId": 4,
                "status": "alive",
                "origin": "user",
                "path": None,
                "title": "PinSync_ESP32_TrapDemo_511762 | 嘉立创EDA(专业版) - V4.1.148",
            },
        ]

    def test_prefers_open_project_and_newest_render_id(self) -> None:
        alive = [s for s in self.sample_sessions if s["status"] == "alive"]
        ranked = lceda_cli._rank_sessions(alive)
        # Blank home window (renderId=6) must rank BELOW open-project windows;
        # among open-project windows, newest renderId=5 must come before renderId=4 and renderId=2.
        self.assertEqual(
            [s["sessionId"] for s in ranked],
            ["sess-new-responsive", "sess-esp32", "sess-old-hung", "sess-blank-home"],
        )

    def test_project_hint_selects_matching_window_strictly(self) -> None:
        with (
            mock.patch.object(lceda_cli, "list_live_sessions", return_value=[s for s in self.sample_sessions if s["status"] == "alive"]),
            mock.patch.object(lceda_cli, "_probe_session", return_value={"ok": True, "projectName": "PinSync_ESP32_TrapDemo_511762"}),
        ):
            chosen = lceda_cli.resolve_live_session("lceda-pro", project_hint="ESP32_TrapDemo", probe=True)
            self.assertEqual(chosen, "sess-esp32")

    def test_project_hint_raises_when_no_window_matches(self) -> None:
        with mock.patch.object(
            lceda_cli,
            "list_live_sessions",
            return_value=[s for s in self.sample_sessions if s["status"] == "alive"],
        ):
            with self.assertRaises(RuntimeError) as ctx:
                lceda_cli.resolve_live_session("lceda-pro", project_hint="NonExistentBoard", probe=True)
            self.assertIn("NonExistentBoard", str(ctx.exception))
            self.assertIn("sess-esp32", str(ctx.exception))

    def test_probe_skips_unresponsive_session_and_falls_back(self) -> None:
        alive = [s for s in self.sample_sessions if s["status"] == "alive"]

        def fake_probe(_binary: str, sid: str, timeout_s: int = 8) -> dict[str, object] | None:
            if sid == "sess-new-responsive":
                return None  # simulate transient hang on newest session
            return {"ok": True, "projectName": "555锂电呼吸灯板_569892"}

        with (
            mock.patch.object(lceda_cli, "list_live_sessions", return_value=alive),
            mock.patch.object(lceda_cli, "_probe_session", side_effect=fake_probe),
        ):
            chosen = lceda_cli.resolve_live_session("lceda-pro", project_hint="555", probe=True)
            self.assertEqual(chosen, "sess-old-hung")

    def test_explicit_session_id_bypasses_discovery(self) -> None:
        with mock.patch.object(lceda_cli, "list_live_sessions") as mocked_list:
            chosen = lceda_cli.resolve_live_session("lceda-pro", session_id="manual-sid")
            self.assertEqual(chosen, "manual-sid")
            mocked_list.assert_not_called()


class TestDynamicDraftingInjection(unittest.TestCase):
    def test_default_drafting_params_loaded_from_yaml(self) -> None:
        params = get_drafting_params()
        self.assertEqual(params["gridStep"], 10)
        self.assertEqual(params["fineGridStep"], 5)
        self.assertAlmostEqual(params["charWidthUnits"], 8.2, places=2)
        self.assertEqual(params["minLeftStubLength"], 50)
        self.assertEqual(params["rightStubLength"], 30)
        self.assertTrue(params["singleSourceNaming"])
        self.assertTrue(params["outwardNetLabelAlignment"])
        self.assertEqual(params["leftNetLabelAlignMode"], 8)
        self.assertEqual(params["rightNetLabelAlignMode"], 2)
        self.assertEqual(params["netLabelAnchorGap"], 4)
        self.assertEqual(params["leftStubLength"], 30)
        self.assertTrue(params["forbidTextWireOverlap"])
        self.assertTrue(params["avoidWireCrossings"])
        self.assertTrue(params["repositionCollidingComponentAttributes"])
        self.assertEqual(params["wireClearanceMargin"], 3)
        self.assertEqual(params["powerFlagLabelOffset"], 15)
        self.assertTrue(params["enableModuleFrames"])
        self.assertEqual(params["frameLineType"], 1)
        self.assertEqual(params["frameColor"], "#4A6B8A")
        self.assertEqual(params["frameFillColor"], "none")
        self.assertEqual(params["titleColor"], "#1F4E79")
        self.assertEqual(params["titleFontSize"], 14)
        self.assertTrue(params["titleBold"])
        self.assertTrue(params["alignRowHeights"])
        self.assertEqual(params["targetFrameGutter"], 20)
        self.assertTrue(params["equalizeRowGutters"])
        self.assertEqual(params["titleBlockClearanceY"], 205)

    def test_all_three_js_generators_reflect_yaml_overrides(self) -> None:
        custom = {"charWidthUnits": 9.5, "minLeftStubLength": 70, "rightStubLength": 40}

        tidy_js = generate_tidy_lceda_script(drafting_params=custom)
        synth_js = generate_synth_lceda_script(
            project_name="TestBoard",
            mcu="esp32-wroom-32",
            signals=[("LED_CTRL", "led", "GPIO14")],
            blocks=[SynthBlock(kind="led", label="Status LED", signals={"CTRL": "LED_CTRL"}, designators=["R2", "LED1"])],
            drafting_params=custom,
        )
        eco_plan = EcoPlan(
            project_name="TestBoard",
            mcu="esp32-wroom-32",
            actions=[
                EcoAction(
                    action_type="REMAP_GPIO",
                    target_net="LED_CTRL",
                    old_gpio="GPIO34",
                    new_gpio="GPIO14",
                    component_designator="U1",
                    reason="test",
                )
            ],
        )
        eco_js = generate_lceda_eco_script(eco_plan, drafting_params=custom)

        for label, js in (("tidy", tidy_js), ("synth", synth_js), ("eco", eco_js)):
            with self.subTest(generator=label):
                self.assertIn("const DRAFTING =", js)
                self.assertIn('"charWidthUnits": 9.5', js)
                self.assertIn('"minLeftStubLength": 70', js)
                self.assertIn('"rightStubLength": 40', js)
                self.assertIn("DRAFTING.charWidthUnits", js)
                self.assertIn("DRAFTING.minLeftStubLength", js)

        for label, js in (("tidy", tidy_js), ("synth", synth_js)):
            with self.subTest(attr_clearance=label):
                self.assertIn("repositionCollidingComponentAttributes", js)
                self.assertIn("sch_SourcePrimitiveComponent.updateAttribute", js)
                self.assertIn("drawModularCircuitFrames", js)
                self.assertIn("sch_PrimitiveRectangle.create", js)
                self.assertIn("sch_PrimitiveText.create", js)


class TestCliProjectFlag(unittest.TestCase):
    def test_project_flag_accepted_across_live_subcommands(self) -> None:
        parser = build_parser()
        for argv in (
            ["extract", "--live", "--project", "555"],
            ["lint", "--live", "--project", "555"],
            ["diff", "--live", "--project", "ESP32", "-f", "fw.h"],
            ["gen-bsp", "--live", "--project", "ESP32", "-o", "out"],
            ["agent-fix", "--live", "--project", "ESP32", "-o", "out"],
            ["synth-sch", "-f", "fw.h", "-o", "out", "--apply-live", "--project", "Synth"],
            ["tidy", "--project", "555", "-o", "out"],
        ):
            args = parser.parse_args(argv)
            self.assertTrue(args.project)


if __name__ == "__main__":
    unittest.main()
