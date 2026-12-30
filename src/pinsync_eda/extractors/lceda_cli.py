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

_LIVE_EXTRACT_JS_TEMPLATE = r"""
const TARGET_PAGE = __TARGET_PAGE_JSON__;
const envVersion = eda.sys_Environment.getEditorCurrentVersion();
const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
if (!projInfo) {
  throw new Error('No active project open in this JLCEDA Pro session.');
}

const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
if (!schs || schs.length === 0 || !schs[0].page || schs[0].page.length === 0) {
  throw new Error('Active project has no schematic pages.');
}

const allPages = [];
for (const s of schs) {
  for (const p of (s.page || [])) {
    allPages.push({ schName: s.name, schUuid: s.uuid, name: p.name, uuid: p.uuid });
  }
}

let chosen = allPages[0];
if (TARGET_PAGE && String(TARGET_PAGE).toLowerCase() !== 'all') {
  const needle = String(TARGET_PAGE).trim().toLowerCase();
  const exact = allPages.find(p => String(p.name || '').trim().toLowerCase() === needle);
  const partial = allPages.find(p => String(p.name || '').trim().toLowerCase().includes(needle));
  chosen = exact || partial;
  if (!chosen) {
    throw new Error(`Schematic page '${TARGET_PAGE}' not found. Available pages: ${allPages.map(p => p.name).join(', ')}`);
  }
}

const tabId = await eda.dmt_EditorControl.openDocument(chosen.uuid);
if (tabId) {
  await eda.dmt_EditorControl.waitForDocumentReady(tabId, 60000);
}
const consistent = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 30000 });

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
  schematicName: chosen.schName,
  pageName: chosen.name,
  pages: allPages.map(p => p.name),
  pageCount: allPages.length,
  consistent,
  drcCount: drcViolations.length,
  drcViolations,
  netlistText,
};
"""


_LIVE_PROBE_JS = r"""
let projectName = '';
try {
  const projInfo = await eda.dmt_Project.getCurrentProjectInfo();
  if (projInfo) {
    projectName = String(projInfo.friendlyName || projInfo.name || projInfo.uuid || '');
  }
} catch (e) {
  projectName = '';
}
return { ok: true, projectName };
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
    try:
        proc = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "error": {"code": "TIMEOUT", "message": f"CLI command timed out after {timeout}s"},
        }
    return _parse_json_envelope(proc.stdout)


def list_live_sessions(
    binary: str | None = None,
    *,
    alive_only: bool = True,
    timeout_s: int = 20,
) -> list[dict[str, Any]]:
    """Return JLCEDA Pro sessions reported by `lceda-pro session list`."""
    bin_path = binary or detect_eda_binary()
    if not bin_path:
        raise RuntimeError("Neither 'lceda-pro' nor 'easyeda-pro' was found on PATH.")
    listed = _run_cli(bin_path, ["session", "list"], timeout=timeout_s)
    if not listed.get("ok"):
        raise RuntimeError(f"Failed to query JLCEDA sessions: {listed.get('error')}")
    sessions = [s for s in (listed.get("value") or []) if isinstance(s, dict)]
    if alive_only:
        sessions = [s for s in sessions if s.get("status") == "alive"]
    return sessions


def _has_open_project_title(session: dict[str, Any]) -> bool:
    title = str(session.get("title") or "").strip()
    path = str(session.get("path") or "").strip()
    if path:
        return True
    if not title:
        return False
    # JLCEDA Pro window titles for open projects follow "<ProjectName> | 嘉立创EDA(专业版)..."
    return "|" in title


def _session_matches_project(session: dict[str, Any], project_hint: str) -> bool:
    needle = project_hint.strip().lower()
    if not needle:
        return True
    haystack = " ".join(
        str(session.get(k) or "") for k in ("title", "path", "projectName", "sessionId")
    ).lower()
    return needle in haystack


def _rank_sessions(
    sessions: list[dict[str, Any]],
    *,
    project_hint: str | None = None,
) -> list[dict[str, Any]]:
    """Rank alive sessions: project match -> open project window -> user origin -> newest renderId."""

    def sort_key(s: dict[str, Any]) -> tuple[int, int, int, int]:
        hint_score = 1 if (project_hint and _session_matches_project(s, project_hint)) else 0
        has_proj = 1 if _has_open_project_title(s) else 0
        is_user = 1 if str(s.get("origin") or "").lower() == "user" else 0
        try:
            render_id = int(s.get("renderId") or 0)
        except (TypeError, ValueError):
            render_id = 0
        return (hint_score, has_proj, is_user, render_id)

    return sorted(sessions, key=sort_key, reverse=True)


def _probe_session(
    binary: str,
    session_id: str,
    *,
    timeout_s: int = 8,
) -> dict[str, Any] | None:
    """Fast health probe to verify a JLCEDA Pro session is responsive (avoids hung windows)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        probe_file = Path(tmpdir) / "pinsync_probe.js"
        probe_file.write_text(_LIVE_PROBE_JS, encoding="utf-8")
        res = _run_cli(
            binary,
            [
                "invoke",
                "--session",
                session_id,
                "--code-file",
                str(probe_file).replace("\\", "/"),
                "--timeout",
                str(timeout_s * 1000),
            ],
            timeout=timeout_s + 4,
        )
    if res.get("ok") and isinstance(res.get("value"), dict) and res["value"].get("ok"):
        return res["value"]
    return None


def resolve_live_session(
    binary: str | None = None,
    *,
    session_id: str | None = None,
    project_hint: str | None = None,
    probe: bool = True,
    probe_timeout_s: int = 8,
) -> str:
    """Select the best responsive JLCEDA Pro session without blindly picking `alive[0]`.

    Selection priority:
      1. Explicit `session_id` if provided.
      2. Sessions matching `project_hint` (strict: raises if hint is given and no session matches).
      3. Sessions with an open project title (skipping blank/start-page windows).
      4. Higher `renderId` first (newest active window), verified via a fast health probe.
    """
    if session_id:
        return session_id

    bin_path = binary or detect_eda_binary()
    if not bin_path:
        raise RuntimeError("Neither 'lceda-pro' nor 'easyeda-pro' was found on PATH.")

    alive = list_live_sessions(bin_path, alive_only=True)
    if not alive:
        raise RuntimeError("No alive JLCEDA Pro window found. Please open JLCEDA Pro first.")

    candidates = alive
    if project_hint:
        matched = [s for s in alive if _session_matches_project(s, project_hint)]
        if not matched:
            summary = "; ".join(
                f"{s.get('sessionId')} (renderId={s.get('renderId')}, title={s.get('title')!r})"
                for s in alive
            )
            raise RuntimeError(
                f"No alive JLCEDA Pro session matches project '{project_hint}'. "
                f"Open sessions: {summary}"
            )
        candidates = matched

    ranked = _rank_sessions(candidates, project_hint=project_hint)
    if not probe:
        return str(ranked[0]["sessionId"])

    tried: list[str] = []
    for cand in ranked:
        sid = str(cand.get("sessionId") or "")
        if not sid:
            continue
        probe_val = _probe_session(bin_path, sid, timeout_s=probe_timeout_s)
        if probe_val is not None:
            if project_hint:
                live_name = str(probe_val.get("projectName") or "")
                # Accept if either session metadata or live project name matches hint
                if not (
                    _session_matches_project(cand, project_hint)
                    or project_hint.strip().lower() in live_name.lower()
                ):
                    tried.append(f"{sid} (active project {live_name!r} != {project_hint!r})")
                    continue
            return sid
        tried.append(f"{sid} (renderId={cand.get('renderId')}, title={cand.get('title')!r}, unresponsive)")

    raise RuntimeError(
        "All candidate JLCEDA Pro sessions failed responsiveness probe: " + "; ".join(tried)
    )


def extract_live_session(
    *,
    session_id: str | None = None,
    project_path: str | None = None,
    project_hint: str | None = None,
    page_name: str | None = None,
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
            target_session = resolve_live_session(
                binary,
                project_hint=project_hint,
                probe=True,
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            code_file = Path(tmpdir) / "live_extract.js"
            script_text = _LIVE_EXTRACT_JS_TEMPLATE.replace(
                "__TARGET_PAGE_JSON__",
                json.dumps(page_name or ""),
            )
            code_file.write_text(script_text, encoding="utf-8")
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
                "pages": val.get("pages", []),
                "pageCount": val.get("pageCount", 1),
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
