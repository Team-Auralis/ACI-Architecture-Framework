"""Stdlib-only unit tests for the generational_context MCP server."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class TestMCPServer(unittest.TestCase):
    def test_stdio_initialize_list_run_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, GC_MCP_STATE_DIR=tmp)
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "gc_run",
                        "arguments": {
                            "command": (
                                f'"{sys.executable}" -c '
                                '"import sys; '
                                "[print(f'noise line {i}', file=sys.stderr) for i in range(80)]; "
                                "print('ValueError: boom on line 42', file=sys.stderr); "
                                'sys.exit(1)"'
                            )
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "gc_stats", "arguments": {}},
                },
            ]
            payload = "\n".join(json.dumps(r) for r in requests) + "\n"
            proc = subprocess.run(
                [sys.executable, "-m", "generational_context.mcp_server"],
                input=payload,
                capture_output=True,
                text=True,
                env=env,
                cwd=str(Path(__file__).resolve().parent.parent),
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            lines = [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]
            self.assertEqual(len(lines), 4)
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "generational-context")
            tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
            self.assertEqual(tool_names, ["gc_run", "gc_stats"])

            run_text = lines[2]["result"]["content"][0]["text"]
            self.assertIn("ValueError: boom on line 42", run_text)
            self.assertIn("tokens: raw=", run_text)
            self.assertNotIn("noise line 10", run_text)

            stats_text = lines[3]["result"]["content"][0]["text"]
            self.assertIn("calls=1", stats_text)
            self.assertIn("saved=", stats_text)

    def test_short_output_passthrough_no_wrapper_tax(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, GC_MCP_STATE_DIR=tmp)
            requests = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "gc_run",
                        "arguments": {
                            "command": f'"{sys.executable}" -c "import sys; print(\'No module named foo\', file=sys.stderr); sys.exit(1)"'
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "gc_stats", "arguments": {}},
                },
            ]
            payload = "\n".join(json.dumps(r) for r in requests) + "\n"
            proc = subprocess.run(
                [sys.executable, "-m", "generational_context.mcp_server"],
                input=payload,
                capture_output=True,
                text=True,
                env=env,
                cwd=str(Path(__file__).resolve().parent.parent),
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            lines = [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]
            text = lines[0]["result"]["content"][0]["text"]
            self.assertEqual(text, "No module named foo")
            self.assertIn("saved=0", lines[1]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
