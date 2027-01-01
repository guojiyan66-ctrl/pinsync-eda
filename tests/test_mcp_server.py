"""Unit tests for the native zero-dependency stdio MCP server (`pinsync mcp`)."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest

from pinsync_eda.mcp_server import TOOL_DEFINITIONS, handle_jsonrpc_message, serve_stdio

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestMcpServer(unittest.TestCase):
    def test_initialize_and_tools_list(self) -> None:
        init = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05"},
            }
        )
        assert init is not None
        self.assertEqual(init["result"]["serverInfo"]["name"], "pinsync-eda")

        # Notifications must produce no response
        self.assertIsNone(
            handle_jsonrpc_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )

        listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert listed is not None
        names = {t["name"] for t in listed["result"]["tools"]}
        self.assertEqual(len(names), len(TOOL_DEFINITIONS))
        for required in (
            "pinsync_doctor",
            "pinsync_extract",
            "pinsync_lint",
            "pinsync_diff",
            "pinsync_gen_bsp",
            "pinsync_agent_fix",
            "pinsync_synth_sch",
            "pinsync_tidy",
            "pinsync_audit_layout",
            "pinsync_sch_diff",
            "pinsync_search_part",
            "pinsync_pcb_audit",
            "pinsync_pcb_place",
            "pinsync_pcb_finish",
        ):
            self.assertIn(required, names)

    def test_tool_calls_extract_lint_diff_and_synth(self) -> None:
        eprj = str(REPO_ROOT / "examples" / "case1_lx_player_esp32" / "project.eprj3")
        fw = str(REPO_ROOT / "examples" / "case1_lx_player_esp32" / "firmware")

        ext = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "pinsync_extract", "arguments": {"source": eprj}},
            }
        )
        assert ext is not None
        self.assertFalse(ext["result"]["isError"])
        self.assertGreater(ext["result"]["structuredContent"]["components"], 0)

        lint = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "pinsync_lint", "arguments": {"source": eprj}},
            }
        )
        assert lint is not None
        self.assertFalse(lint["result"]["isError"])
        self.assertTrue(lint["result"]["structuredContent"]["passed"])

        diff = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "pinsync_diff", "arguments": {"source": eprj, "firmware": fw}},
            }
        )
        assert diff is not None
        self.assertFalse(diff["result"]["isError"])
        self.assertTrue(diff["result"]["structuredContent"]["passed"])

        with tempfile.TemporaryDirectory() as tmpdir:
            synth = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tools/call",
                    "params": {
                        "name": "pinsync_synth_sch",
                        "arguments": {
                            "firmware": str(REPO_ROOT / "examples" / "case6_esp32_weather_station" / "weather_station.h"),
                            "out": tmpdir,
                            "name": "McpWeather",
                        },
                    },
                }
            )
            assert synth is not None
            self.assertFalse(synth["result"]["isError"])
            self.assertTrue(synth["result"]["structuredContent"]["converged"])

    def test_stdio_ndjson_and_content_length_framing(self) -> None:
        # 1. NDJSON framing
        req_ndjson = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n"
        ).encode("utf-8")
        out_buf = io.BytesIO()
        rc = serve_stdio(io.BytesIO(req_ndjson), out_buf)
        self.assertEqual(rc, 0)
        lines = [json.loads(ln) for ln in out_buf.getvalue().decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["id"], 1)
        self.assertEqual(lines[1]["id"], 2)

        # 2. Content-Length LSP/MCP framing
        body = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}).encode("utf-8")
        framed_in = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        out_framed = io.BytesIO()
        rc2 = serve_stdio(io.BytesIO(framed_in), out_framed)
        self.assertEqual(rc2, 0)
        raw = out_framed.getvalue()
        self.assertTrue(raw.startswith(b"Content-Length: "))
        _, json_part = raw.split(b"\r\n\r\n", 1)
        self.assertEqual(json.loads(json_part.decode("utf-8"))["id"], 99)


if __name__ == "__main__":
    unittest.main()
