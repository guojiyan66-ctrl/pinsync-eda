"""Module 3 Architecture & JS Template Verification Suite.

Ensures:
1. Every bundled JLCEDA Pro JS template under `pinsync_eda/js_templates/`
   loads via `importlib.resources`, resolves `@include` directives cleanly,
   and passes `node --check` both raw and rendered.
2. Every Python JS generator (`generate_lceda_eco_script`,
   `generate_live_layout_audit_js`, `generate_synth_lceda_script` across all
   5 MCUs, `generate_tidy_lceda_script`, `generate_relayout_lceda_script`,
   `live_extract.js`, `live_probe.js`) renders with 0 unresolved `__TOKEN__`
   markers and passes `node --check`.
3. `render_js_template` strictly rejects missing placeholders, unknown keys,
   and invalid traversal paths.
4. Regression guard: core Python modules stay free of giant (>60-line) inline
   JLCEDA JavaScript string literals, and `pyproject.toml` declares all
   template subpackages and `*.js` package data.
"""

from __future__ import annotations

import ast
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from pinsync_eda.eco_planner import EcoAction, EcoPlan, generate_lceda_eco_script
from pinsync_eda.ir import ComponentIR, HardwareIR, NetIR, PinRef
from pinsync_eda.js_loader import (
    list_js_templates,
    load_js_template,
    load_raw_js_template,
    render_js_template,
)
from pinsync_eda.layout_audit import generate_live_layout_audit_js
from pinsync_eda.pcb_audit import generate_live_pcb_audit_js
from pinsync_eda.synth_sch import synthesize_schematic_from_firmware
from pinsync_eda.tidy_sch import (
    build_attribute_clearance_js_snippet,
    build_module_framing_js_snippet,
    generate_relayout_lceda_script,
    generate_tidy_lceda_script,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_UNRESOLVED_RE = re.compile(r"__[A-Z][A-Z0-9_]{2,}__")


def _assert_node_syntax_ok(js_text: str, *, label: str) -> None:
    if not shutil.which("node"):
        return
    wrapped = "async function _pinsync_template_check() {\n" + js_text + "\n}\n"
    with tempfile.NamedTemporaryFile("w", suffix=".mjs", delete=False, encoding="utf-8") as tf:
        tf.write(wrapped)
        tmp = Path(tf.name)
    try:
        res = subprocess.run(["node", "--check", str(tmp)], capture_output=True, text=True)
        if res.returncode != 0:
            raise AssertionError(f"node --check failed for {label}:\n{res.stderr}")
    finally:
        tmp.unlink(missing_ok=True)


class TestJsTemplateArchitecture(unittest.TestCase):
    def test_all_bundled_js_templates_discovered_and_pass_raw_node_check(self) -> None:
        templates = list_js_templates()
        expected = {
            "apply_eco.js",
            "audit_layout.js",
            "live_extract.js",
            "live_probe.js",
            "pcb_audit.js",
            "relayout_schematic.js",
            "snippets/attribute_clearance.js",
            "snippets/module_framing.js",
            "synth_schematic.js",
            "tidy_schematic.js",
        }
        self.assertTrue(expected.issubset(set(templates)), msg=f"Found: {templates}")

        for rel in templates:
            raw = load_raw_js_template(rel)
            self.assertGreater(len(raw.strip()), 20, msg=f"Empty template: {rel}")
            self.assertNotRegex(
                raw,
                r"await\s+new\s+Promise\([^)]*setTimeout",
                msg=f"Blocking setTimeout sleep hangs JLCEDA Pro invoke sandbox in {rel}",
            )
            _assert_node_syntax_ok(raw, label=f"raw:{rel}")
            expanded = load_js_template(rel)
            _assert_node_syntax_ok(expanded, label=f"expanded:{rel}")

    def test_include_directive_composes_single_source_snippets(self) -> None:
        for rel in ("synth_schematic.js", "synth_baseboard.js", "tidy_schematic.js", "relayout_schematic.js"):
            raw = load_raw_js_template(rel)
            self.assertIn('// @include "snippets/attribute_clearance.js"', raw)
            self.assertIn('// @include "snippets/module_framing.js"', raw)
            expanded = load_js_template(rel)
            self.assertIn("async function repositionCollidingComponentAttributes(", expanded)
            self.assertIn("async function drawModularCircuitFrames(", expanded)

        self.assertIn("repositionCollidingComponentAttributes", build_attribute_clearance_js_snippet())
        self.assertIn("drawModularCircuitFrames", build_module_framing_js_snippet())
        synth_raw = load_raw_js_template("synth_schematic.js")
        self.assertIn("dmt_Board.getAllBoardsInfo", synth_raw)
        self.assertIn("(!boards || boards.length === 0)", synth_raw)

        # Stage-1-Source -> Stage-2-Canvas law across all 4 schematic writers:
        # Source-API repositionCollidingComponentAttributes() MUST execute strictly BEFORE Canvas-API sch_PrimitiveAttribute.modify()
        for rel in ("synth_schematic.js", "synth_baseboard.js", "tidy_schematic.js", "relayout_schematic.js"):
            raw = load_raw_js_template(rel)
            idx_attr = raw.find("repositionCollidingComponentAttributes(")
            idx_mod = raw.find("sch_PrimitiveAttribute.modify(")
            self.assertGreater(idx_attr, 0, msg=f"Missing repositionCollidingComponentAttributes call in {rel}")
            self.assertGreater(idx_mod, idx_attr, msg=f"Stage-1->Stage-2 violation in {rel}: alignMode modify before Source attr clearance")

    def test_all_rendered_generators_have_zero_unresolved_tokens_and_valid_js(self) -> None:
        # 1. live_probe.js & live_extract.js
        probe_js = render_js_template("live_probe.js")
        extract_js = render_js_template("live_extract.js", json_vars={"TARGET_PAGE_JSON": "P1"}, indent=None)

        # 2. apply_eco.js
        eco_plan = EcoPlan(
            project_name="UnitTestBoard",
            mcu="esp32-wroom-32",
            source="deterministic",
            actions=[
                EcoAction(
                    action_type="REMAP_GPIO",
                    component_designator="U1",
                    old_gpio="GPIO12",
                    new_gpio="GPIO25",
                    target_net="LED_CTRL",
                    reason="strapping",
                ),
                EcoAction(
                    action_type="ADD_I2C_PULLUP",
                    component_designator="R_PU1",
                    target_net="I2C_SDA",
                    part_lcsc="C17673",
                    part_value="4.7k",
                    reason="missing pull-up",
                ),
            ],
        )
        eco_js = generate_lceda_eco_script(eco_plan)

        # 3. audit_layout.js
        audit_js = generate_live_layout_audit_js(page_name="Page1")

        # 4. tidy_schematic.js & relayout_schematic.js
        tidy_js = generate_tidy_lceda_script(page_name="Page1")
        sample_ir = HardwareIR(
            project_name="RelayoutCheck",
            source_kind="unit-test",
            source_path="test://relayout",
            components=[
                ComponentIR(
                    designator="U1",
                    name="ESP32-WROOM-32E",
                    device="ESP32-WROOM-32E",
                    role="mcu",
                    properties={"Supplier Part": "C701341"},
                ),
                ComponentIR(
                    designator="R1",
                    name="10k",
                    device="RES",
                    role="passive",
                    properties={"Supplier Part": "C17414"},
                ),
            ],
            nets=[
                NetIR(name="3V3", is_power=True, endpoints=[PinRef("U1", "2", "3V3"), PinRef("R1", "1", "1")]),
                NetIR(name="ESP_EN", endpoints=[PinRef("U1", "3", "EN"), PinRef("R1", "2", "2")]),
            ],
        )
        relayout_js = generate_relayout_lceda_script(sample_ir, page_name="Page1")

        rendered_scripts: dict[str, str] = {
            "live_probe.js": probe_js,
            "live_extract.js": extract_js,
            "apply_eco.js": eco_js,
            "audit_layout.js": audit_js,
            "pcb_audit.js": generate_live_pcb_audit_js(pcb_name="PCB1"),
            "tidy_schematic.js": tidy_js,
            "relayout_schematic.js": relayout_js,
        }

        # 5. synth_schematic.js across all 5 supported MCUs
        mcu_cases = [
            ("esp32-wroom-32", "#define I2C_SDA 21\n#define I2C_SCL 22\n#define STATUS_LED 25\n", True),
            ("esp32-s3", "#define I2C_SDA 8\n#define I2C_SCL 9\n#define STATUS_LED 4\n", True),
            ("esp32-c3", "#define I2C_SDA 4\n#define I2C_SCL 5\n#define STATUS_LED 6\n", True),
            ("stm32f103c8t6", "#define I2C_SCL PB6\n#define I2C_SDA PB7\n#define STATUS_LED PC13\n", True),
            ("rp2040", "#define I2C_SDA GP4\n#define I2C_SCL GP5\n#define STATUS_LED GP25\n", True),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            for mcu_name, fw_src, board_ready in mcu_cases:
                fw_file = Path(tmpdir) / f"{mcu_name}.h"
                fw_file.write_text(fw_src, encoding="utf-8")
                rep = synthesize_schematic_from_firmware(
                    fw_file,
                    out_dir=Path(tmpdir) / f"out_{mcu_name}",
                    project_name=f"Check_{mcu_name}",
                    mcu=mcu_name,
                    board_ready=board_ready,
                )
                rendered_scripts[f"synth_schematic.js[{mcu_name}]"] = Path(rep.script_path).read_text(
                    encoding="utf-8"
                )

        for label, js_text in rendered_scripts.items():
            leftover = _UNRESOLVED_RE.findall(js_text)
            self.assertEqual(leftover, [], msg=f"Unresolved placeholder in {label}: {leftover}")
            _assert_node_syntax_ok(js_text, label=label)

    def test_template_loader_strict_guards(self) -> None:
        # Missing required placeholder raises ValueError
        with self.assertRaises(ValueError):
            render_js_template("audit_layout.js", json_vars={"DRAFTING_JSON": {}})

        # Unknown / typo placeholder raises ValueError
        with self.assertRaises(ValueError):
            render_js_template("live_probe.js", json_vars={"NO_SUCH_TOKEN": 1})

        # Path traversal rejected
        with self.assertRaises(ValueError):
            load_raw_js_template("../cli.py")

        # Missing template raises FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            load_raw_js_template("does_not_exist.js")

    def test_no_giant_inline_js_strings_remain_in_python_modules_and_packaging_configured(self) -> None:
        checked_modules = [
            REPO_ROOT / "src" / "pinsync_eda" / "eco_planner.py",
            REPO_ROOT / "src" / "pinsync_eda" / "layout_audit.py",
            REPO_ROOT / "src" / "pinsync_eda" / "synth_sch.py",
            REPO_ROOT / "src" / "pinsync_eda" / "tidy_sch.py",
            REPO_ROOT / "src" / "pinsync_eda" / "extractors" / "lceda_cli.py",
        ]
        for mod_path in checked_modules:
            tree = ast.parse(mod_path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if "eda.sch_" in node.value and node.value.count("\n") > 30:
                        self.fail(
                            f"Giant inline JLCEDA JS literal ({node.value.count(chr(10))} lines) "
                            f"found in {mod_path.name}; move it into src/pinsync_eda/js_templates/."
                        )

        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn("pinsync_eda.js_templates", pyproject)
        self.assertIn("pinsync_eda.js_templates.snippets", pyproject)
        self.assertIn('"*.js"', pyproject)


if __name__ == "__main__":
    unittest.main()
