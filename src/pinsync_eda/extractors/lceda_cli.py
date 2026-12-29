"""Live JLCEDA / EasyEDA Pro CLI extractor.

Connects to a running JLCEDA Pro (`lceda-pro`) or EasyEDA Pro (`easyeda-pro`)
desktop client, awaits `SCH_Document.waitForAllDocsConsistent`, exports the
current schematic's Protel 2.0 netlist + strict DRC summary, and returns a
canonical `HardwareIR`.

Follows official `easyeda-cli-skill` guardrails:
- Never closes sessions with `origin: "user"`.
- Always closes CLI-opened sessions with `--destroy`.
- Uses `--code-file` (never long inline `--code`).
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

from pinsync_eda.extractors.netlist import parse_protel2_text
from pinsync_eda.ir import DiagnosticIR, HardwareIR

_LIVE_EXTRACT_JS = r"""
const envVersion = eda.sys_Environment.getEditorCurrentVersion();
const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
if (!projInfo) {
  throw new Error('No active project open in this JLCEDA Pro session.');
}

const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
if (!schs || schs.length === 0 || !schs[0].page || schs[0].page.length === 0) {
  throw new Error('Active project has no schematic pages.');
}

const page = schs[0].page[0];
const tabId = await eda.dmt_EditorControl.openDocument(page.uuid);
if (tabId) {
  await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
}
const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 60000 });

const nf = await eda.sch_ManufactureData.getNetlistFile('pinsync_live_export', 'Protel2');
const netlistText = nf && typeof nf.text === 'function' ? await nf.text() : String(nf || '');

let drcViolations = [];
try {
  const res = await eda.sch_Drc.check(true, false, true);
  if (Array.isArray(res)) drcViolations = res;
} catch (e) {
  drcViolations = [{ type: 'warn', rule: 'DRC_UNAVAILABLE', message: String(e) }];
}

return {
  edaVersion: envVersion,
  projectName: projInfo.friendlyName || projInfo.name || projInfo.uuid,
  projectUuid: projInfo.uuid,
  schematicName: schs[0].name,
  pageName: page.name,
  consistent,
  drcCount: drcViolations.length,
  drcViolations,
  netlistText,
};
"""


def detect_eda_binary() -> str | None:
    for candidate in ("lceda-pro", "easyeda-pro"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _parse_json_envelope(stdout: str) -> dict[str, Any]:
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            return json.loads(stripped)
    return {"ok": False, "error": {"code": "PARSE_ERROR", "message": stdout.strip()[:400]}}


def _run_cli(binary: str, args: list[str], timeout: int = 120) -> dict[str, Any]:
    proc = subprocess.run(
        [binary, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return _parse_json_envelope(proc.stdout)


def extract_live_session(
    *,
    session_id: str | None = None,
    project_path: str | None = None,
    timeout_s: int = 120,
) -> HardwareIR:
    """Extract canonical HardwareIR directly from a running JLCEDA Pro session."""
    binary = detect_eda_binary()
    if not binary:
        raise RuntimeError("Neither 'lceda-pro' nor 'easyeda-pro' was found on PATH.")

    owned_session: str | None = None
    target_session = session_id

    try:
        if not target_session and project_path:
            opened = _run_cli(binary, ["open", "--path", project_path.replace("\\", "/")], timeout=60)
            if not opened.get("ok"):
                raise RuntimeError(f"Failed to open project via CLI: {opened.get('error')}")
            owned_session = opened["value"]["sessionId"]
            target_session = owned_session

        if not target_session:
            listed = _run_cli(binary, ["session", "list"], timeout=20)
            if not listed.get("ok"):
                raise RuntimeError(f"Failed to query JLCEDA sessions: {listed.get('error')}")
            alive = [s for s in listed.get("value", []) if s.get("status") == "alive"]
            if not alive:
                raise RuntimeError("No alive JLCEDA Pro window found. Please open JLCEDA Pro first.")
            target_session = alive[0]["sessionId"]

        with tempfile.TemporaryDirectory() as tmpdir:
            code_file = Path(tmpdir) / "live_extract.js"
            code_file.write_text(_LIVE_EXTRACT_JS, encoding="utf-8")
            invoked = _run_cli(
                binary,
                [
                    "invoke",
                    "--session",
                    target_session,
                    "--code-file",
                    str(code_file).replace("\\", "/"),
                    "--timeout",
                    str(timeout_s * 1000),
                ],
                timeout=timeout_s + 15,
            )

        if not invoked.get("ok"):
            raise RuntimeError(f"JLCEDA CLI invoke failed: {invoked.get('error')}")

        val = invoked["value"]
        ir = parse_protel2_text(
            val["netlistText"],
            project_name=val["projectName"],
            source_path=project_path or f"session://{target_session}",
            source_kind="lceda-cli",
            eda_version=val.get("edaVersion", ""),
        )
        ir.metadata.update(
            {
                "projectUuid": val.get("projectUuid", ""),
                "schematicName": val.get("schematicName", ""),
                "pageName": val.get("pageName", ""),
                "drcCount": val.get("drcCount", 0),
                "consistentOk": bool((val.get("consistent") or {}).get("ok")),
            }
        )
        for v in val.get("drcViolations", []):
            rule = str(v.get("rule", "SCH_DRC"))
            sev = "ERROR" if str(v.get("type", "")).lower() == "error" else "WARNING"
            names = [p.get("name", "") for p in v.get("primitives", []) if isinstance(p, dict)]
            ir.diagnostics.append(
                DiagnosticIR(
                    code=f"EDA_DRC_{rule}",
                    severity=sev,
                    message=f"JLCEDA DRC ({rule}): {', '.join(names) or v.get('message', '')}",
                    location=f"SHEET:{val.get('pageName', '')}",
                )
            )
        return ir
    finally:
        if owned_session:
            _run_cli(binary, ["session", "close", "--session", owned_session, "--destroy"], timeout=20)
