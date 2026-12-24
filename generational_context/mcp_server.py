"""
Minimal zero-dependency MCP server (JSON-RPC 2.0 over stdio) for dogfooding
generational_context inside Antigravity / OpenCode / any MCP client.

Tools:
  - gc_run(command, cwd?): Run a command, distill stdout/stderr via Gen-0,
    save raw output locally, and log real token savings to telemetry.jsonl.
  - gc_stats(): Report cumulative raw vs. distilled token savings.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from generational_context.memory import GenerationalMemory
else:
    from .memory import GenerationalMemory

PROTOCOL_VERSION = "2024-11-05"
STATE_DIR = Path(
    os.environ.get(
        "GC_MCP_STATE_DIR",
        str(Path.home() / ".generational_context"),
    )
)
TELEMETRY_FILE = STATE_DIR / "telemetry.jsonl"
RAW_DIR = STATE_DIR / "raw"

TOOLS = [
    {
        "name": "gc_run",
        "description": (
            "Run a noisy shell command (pytest, builds, linters, logs) and return "
            "Gen-0 distilled output (exact failing frame, root cause + last symptom, "
            "prompt-injection redaction) instead of raw token bloat. Raw output is "
            "saved locally and real token savings are logged."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to execute."},
                "cwd": {"type": "string", "description": "Optional working directory."},
            },
            "required": ["command"],
        },
    },
    {
        "name": "gc_stats",
        "description": "Return cumulative raw vs. distilled token savings logged by gc_run.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _run_gc(command: str, cwd: Optional[str] = None) -> Dict[str, Any]:
    mem = GenerationalMemory()
    started = time.time()
    proc = subprocess.run(
        command,
        shell=True,
        cwd=cwd or None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    elapsed_ms = round((time.time() - started) * 1000.0, 1)
    obs = mem.record_tool_result(command, proc.stdout, proc.stderr, proc.returncode)

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{started}:{command}".encode("utf-8")).hexdigest()[:8]
    raw_path = RAW_DIR / f"{int(started)}_{digest}.log"
    raw_path.write_text(
        f"$ {command}\n[exit={proc.returncode}]\n--- STDOUT ---\n{proc.stdout}\n--- STDERR ---\n{proc.stderr}",
        encoding="utf-8",
    )

    raw_output = f"{proc.stdout}{proc.stderr}".strip()
    if obs.raw_token_count <= 40:
        # Short output: skip distillation wrapper so tiny errors never grow tokens
        record = {
            "ts": round(started, 3),
            "command": command,
            "exit_code": proc.returncode,
            "raw_tokens": obs.raw_token_count,
            "distilled_tokens": obs.raw_token_count,
            "saved_tokens": 0,
            "elapsed_ms": elapsed_ms,
            "raw_log": str(raw_path),
            "passthrough": True,
        }
        TELEMETRY_FILE.parent.mkdir(parents=True, exist_ok=True)
        with TELEMETRY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
        return {
            "content": [{"type": "text", "text": raw_output or f"(exit={proc.returncode}, no output)"}],
            "isError": False,
        }

    saved = max(0, obs.raw_token_count - obs.distilled_token_count)
    ratio = (
        round((saved / obs.raw_token_count) * 100.0, 1)
        if obs.raw_token_count > 0
        else 0.0
    )
    record = {
        "ts": round(started, 3),
        "command": command,
        "exit_code": proc.returncode,
        "raw_tokens": obs.raw_token_count,
        "distilled_tokens": obs.distilled_token_count,
        "saved_tokens": saved,
        "elapsed_ms": elapsed_ms,
        "raw_log": str(raw_path),
    }
    TELEMETRY_FILE.parent.mkdir(parents=True, exist_ok=True)
    with TELEMETRY_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")

    lines = [
        f"[{obs.summary}] (exit={proc.returncode}, {elapsed_ms} ms)",
        *[f"  > {ln}" for ln in obs.critical_lines],
        f"[tokens: raw={obs.raw_token_count} -> distilled={obs.distilled_token_count} (-{ratio}%)]",
        f"[raw_log: {raw_path}]",
    ]
    return {"content": [{"type": "text", "text": "\n".join(lines)}], "isError": False}


def _get_stats() -> Dict[str, Any]:
    if not TELEMETRY_FILE.exists():
        text = "No gc_run calls logged yet."
        return {"content": [{"type": "text", "text": text}], "isError": False}

    calls = 0
    raw_total = 0
    dist_total = 0
    for line in TELEMETRY_FILE.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        calls += 1
        raw_total += int(row.get("raw_tokens", 0))
        dist_total += int(row.get("distilled_tokens", 0))

    saved = max(0, raw_total - dist_total)
    pct = round((saved / raw_total) * 100.0, 1) if raw_total > 0 else 0.0
    summary = (
        f"calls={calls} | raw_tokens={raw_total} | distilled_tokens={dist_total} "
        f"| saved={saved} (-{pct}%) | log={TELEMETRY_FILE}"
    )
    return {"content": [{"type": "text", "text": summary}], "isError": False}


def handle_request(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = req.get("method", "")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "generational-context", "version": "0.4.0"},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            if name == "gc_run":
                cmd = args.get("command")
                if not isinstance(cmd, str) or not cmd.strip():
                    raise ValueError("gc_run requires a non-empty 'command' string")
                result = _run_gc(cmd, args.get("cwd"))
            elif name == "gc_stats":
                result = _get_stats()
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"gc_mcp error: {exc}"}],
                    "isError": True,
                },
            }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Unknown method: {method}"},
    }


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        resp = handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
