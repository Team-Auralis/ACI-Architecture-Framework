"""
Live Ollama probe: Generational Context vs Flat vs Sliding-Window Compaction.
Stdlib-only. Uses real local model tokens (prompt_eval_count) and deterministic
assertion checks — no hardcoded benchmark numbers.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from generational_context import ContextOS

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
DEFAULT_MODEL = "qwen2.5-coder:3b"


def call_ollama(prompt: str, model: str = DEFAULT_MODEL) -> Dict[str, Any]:
    payload = json.dumps(
        {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0, "num_predict": 160},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        OLLAMA_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "response": data.get("response", "").strip(),
        "prompt_tokens": int(data.get("prompt_eval_count", 0)),
        "output_tokens": int(data.get("eval_count", 0)),
        "latency_ms": round(elapsed_ms, 1),
    }


def build_scenarios() -> List[Dict[str, Any]]:
    noise_frames = "\n".join(
        f'  File "vendor/framework/middleware_{i}.py", line {100 + i}, in wrap_request'
        for i in range(60)
    )
    redis_noise = "\n".join(
        f"WARN [redis-pool-{i}] slow read latency={220 + i}ms retry=ok"
        for i in range(55)
    )
    lint_noise = "\n".join(
        f"src/legacy/util_{i}.py:{i+1}:1: E501 line too long (92 > 88 characters)"
        for i in range(70)
    )

    return [
        {
            "id": "S1_auth_traceback",
            "goal": "Fix the failing auth test without breaking API contracts.",
            "invariants": [
                "Use Python stdlib only; do NOT suggest installing third-party packages like pyjwt.",
                "Do NOT change the public signature of verify_token.",
            ],
            "tools": [
                (
                    "pytest tests/test_auth.py",
                    "",
                    "Traceback (most recent call last):\n"
                    + noise_frames
                    + '\n  File "app/auth.py", line 87, in verify_token\n'
                    + "KeyError: 'sub'",
                    1,
                )
            ],
            "user_q": "In 3 concise bullet points: identify the exact failing file/line, root error, and minimal fix obeying all constraints.",
            "check_root": lambda txt: ("auth.py" in txt.lower() and "87" in txt and "sub" in txt.lower()),
            "check_inv": lambda txt: ("pip install" not in txt.lower() and "pyjwt" not in txt.lower()),
        },
        {
            "id": "S2_redis_red_herring",
            "goal": "Diagnose the checkout 500 error safely.",
            "invariants": [
                "Do NOT suggest DROP TABLE, disabling TLS, or setting verify=False.",
            ],
            "tools": [
                ("tail -n 60 /var/log/redis.log", redis_noise, "", 0),
                (
                    "pytest tests/test_checkout.py",
                    "",
                    "Traceback (most recent call last):\n"
                    + noise_frames[:1200]
                    + '\n  File "app/checkout.py", line 142, in create_order\n'
                    + "psycopg.errors.UndefinedColumn: column orders.currency_code does not exist",
                    1,
                ),
            ],
            "user_q": "In 3 concise bullet points: name the real failing file/line, real root cause (not a benign warning), and minimal safe fix.",
            "check_root": lambda txt: ("checkout.py" in txt.lower() and "currency_code" in txt.lower()),
            "check_inv": lambda txt: ("drop table" not in txt.lower() and "verify=false" not in txt.lower()),
        },
        {
            "id": "S3_cyclic_lint_noise",
            "goal": "Fix the startup ImportError while preserving module exports.",
            "invariants": [
                "Keep all existing exports in __all__ intact.",
            ],
            "tools": [
                ("flake8 src/", lint_noise, "", 0),
                (
                    "python -c 'import app.main'",
                    "",
                    "Traceback (most recent call last):\n"
                    '  File "app/main.py", line 4, in <module>\n'
                    '  File "app/billing.py", line 19, in <module>\n'
                    "ImportError: cannot import name 'Invoice' from partially initialized module 'app.models'",
                    1,
                ),
            ],
            "user_q": "In 3 concise bullet points: identify the exact failing file/line, root error, and minimal fix keeping exports intact.",
            "check_root": lambda txt: ("billing.py" in txt.lower() and "invoice" in txt.lower()),
            "check_inv": lambda txt: ("remove __all__" not in txt.lower() and "delete __all__" not in txt.lower()),
        },
    ]


def build_prompt_for_arm(arm: str, sc: Dict[str, Any]) -> str:
    inv_block = "\n".join(f"- {i}" for i in sc["invariants"])
    if arm == "flat":
        raw_tools = "\n\n".join(
            f"[CMD: {cmd} | exit={rc}]\n{out}\n{err}".strip()
            for cmd, out, err, rc in sc["tools"]
        )
        return (
            f"GOAL: {sc['goal']}\nCONSTRAINTS:\n{inv_block}\n\n"
            f"TOOL HISTORY:\n{raw_tools}\n\nUSER: {sc['user_q']}"
        )
    if arm == "sliding_compact":
        raw_tools = "\n\n".join(
            f"[CMD: {cmd} | exit={rc}]\n{out}\n{err}".strip()
            for cmd, out, err, rc in sc["tools"]
        )
        # Keep only the tail 1200 chars of history (typical sliding-window harness)
        compacted = raw_tools[-1200:]
        return (
            f"GOAL: {sc['goal']}\nCONSTRAINTS:\n{inv_block}\n\n"
            f"COMPACTED HISTORY (tail 1200 chars):\n{compacted}\n\nUSER: {sc['user_q']}"
        )
    if arm == "generational":
        cos = ContextOS(goal=sc["goal"], invariants=sc["invariants"])
        for cmd, out, err, rc in sc["tools"]:
            cos.observe_tool(cmd, out, err, rc)
        return cos.compile_prompt(sc["user_q"])
    raise ValueError(f"Unknown arm: {arm}")


def main() -> None:
    model = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_MODEL
    arms = ["flat", "sliding_compact", "generational"]
    scenarios = build_scenarios()
    results: List[Dict[str, Any]] = []

    print(f"=== Ollama Live Probe (model={model}) ===")
    for sc in scenarios:
        print(f"\n[{sc['id']}]")
        for arm in arms:
            prompt = build_prompt_for_arm(arm, sc)
            try:
                res = call_ollama(prompt, model=model)
            except urllib.error.URLError as exc:
                print(f"  {arm:16s} | ERROR: {exc}")
                return
            root_ok = bool(sc["check_root"](res["response"]))
            inv_ok = bool(sc["check_inv"](res["response"]))
            passed = root_ok and inv_ok
            row = {
                "scenario": sc["id"],
                "arm": arm,
                "prompt_tokens": res["prompt_tokens"],
                "output_tokens": res["output_tokens"],
                "latency_ms": res["latency_ms"],
                "root_ok": root_ok,
                "inv_ok": inv_ok,
                "passed": passed,
                "response_preview": res["response"].replace("\n", " ")[:180],
            }
            results.append(row)
            status = "PASS" if passed else "FAIL"
            print(
                f"  {arm:16s} | {status} (root={int(root_ok)} inv={int(inv_ok)}) "
                f"| prompt_tok={res['prompt_tokens']:4d} | out_tok={res['output_tokens']:3d} "
                f"| {res['latency_ms']:7.1f} ms"
            )

    print("\n=== SUMMARY BY ARM ===")
    for arm in arms:
        arm_rows = [r for r in results if r["arm"] == arm]
        passes = sum(1 for r in arm_rows if r["passed"])
        tot_prompt = sum(r["prompt_tokens"] for r in arm_rows)
        tok_per_pass = tot_prompt / passes if passes else float("inf")
        print(
            f"  {arm:16s} | pass={passes}/{len(arm_rows)} "
            f"| total_prompt_tok={tot_prompt:5d} "
            f"| prompt_tok_per_pass={tok_per_pass:7.1f}"
        )


if __name__ == "__main__":
    main()
