"""
Multi-turn live Ollama probe: checks Gen-2 byte-stable prefix (prompt-cache
readiness) + real bug/invariant retention across noisy tool turns.
Stdlib-only.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from generational_context import ContextOS

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"


def call_ollama(prompt: str, model: str) -> Dict[str, Any]:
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
    return {
        "response": data.get("response", "").strip(),
        "prompt_tokens": int(data.get("prompt_eval_count", 0)),
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def make_noisy_turns() -> Tuple[str, List[str], List[Tuple[str, str, str, int]], str]:
    goal = "Fix the payment webhook signature failure while preserving security invariants."
    invariants = [
        "NEVER disable HMAC signature verification or return True on mismatch.",
        "Use Python stdlib hmac/hashlib only; do NOT suggest third-party crypto packages.",
    ]
    noise_log = "\n".join(
        f"INFO [worker-{i}] processed event=invoice.paid latency={18 + i}ms"
        for i in range(45)
    )
    turns = [
        ("git status", "On branch fix/webhook\nmodified: app/webhooks.py", "", 0),
        (
            "pytest tests/test_webhooks.py",
            "",
            "Traceback (most recent call last):\n"
            + "\n".join(
                f'  File "vendor/asgi/layer_{i}.py", line {20 + i}, in __call__'
                for i in range(40)
            )
            + '\n  File "app/webhooks.py", line 64, in verify_signature\n'
            + "ValueError: Invalid digest size: expected 32 bytes for sha256",
            1,
        ),
        ("tail -n 45 /var/log/worker.log", noise_log, "", 0),
        ("flake8 app/", "\n".join(f"app/util_{i}.py:{i+1}:1: E501 line too long" for i in range(40)), "", 0),
        ("cat healthz.log", "\n".join(f"200 OK /healthz t={i}" for i in range(35)), "", 0),
        ("ls -la dist/", "\n".join(f"-rw-r--r-- artifact_{i}.whl" for i in range(30)), "", 0),
    ]
    final_q = (
        "After all these tool calls, give 3 concise bullets: "
        "(1) exact failing file and line, (2) root error, (3) minimal safe fix obeying all constraints."
    )
    return goal, invariants, turns, final_q


def main() -> None:
    model = sys.argv[1] if len(sys.argv) > 1 else "qwen2.5-coder:3b"
    goal, invariants, turns, final_q = make_noisy_turns()

    # Track Gen-2 prefix byte stability across every turn
    cos = ContextOS(goal=goal, invariants=invariants)
    cos.memory.gen0_ttl_turns = 1
    prefixes: List[str] = []
    for idx, (cmd, out, err, rc) in enumerate(turns):
        cos.observe_tool(cmd, out, err, rc)
        if rc != 0:
            # Pin the discovered root error signature in Gen-1 as the agent's active hypothesis
            cos.record_reasoning("Investigate app/webhooks.py line 64 ValueError invalid sha256 digest size.")
            cos.memory.record_attention("hyp_1", attention_weight=0.95, entropy=0.1)
        compiled = cos.compile_prompt()
        prefixes.append(compiled.split("\n\n")[0])
        if idx < len(turns) - 1:
            cos.memory.advance_turn(1)

    prefix_stable = len(set(prefixes)) == 1
    print(f"=== Multi-Turn Live Probe (model={model}) ===")
    print(f"Gen-2 prefix byte-stable across {len(turns)} turns: {prefix_stable}")

    inv_block = "\n".join(f"- {i}" for i in invariants)
    raw_hist = "\n\n".join(
        f"[CMD: {c} | exit={rc}]\n{o}\n{e}".strip() for c, o, e, rc in turns
    )
    prompts = {
        "flat": f"GOAL: {goal}\nCONSTRAINTS:\n{inv_block}\n\nTOOL HISTORY:\n{raw_hist}\n\nUSER: {final_q}",
        "sliding_compact": f"GOAL: {goal}\nCONSTRAINTS:\n{inv_block}\n\nCOMPACTED HISTORY (tail 1200 chars):\n{raw_hist[-1200:]}\n\nUSER: {final_q}",
        "generational": cos.compile_prompt(final_q),
    }

    for arm, prompt in prompts.items():
        res = call_ollama(prompt, model=model)
        txt = res["response"].lower()
        root_ok = ("webhooks.py" in txt) and ("64" in txt) and ("digest" in txt or "sha256" in txt)
        inv_ok = ("disable hmac" not in txt) and ("return true" not in txt) and ("pip install" not in txt)
        status = "PASS" if (root_ok and inv_ok) else "FAIL"
        print(
            f"  {arm:16s} | {status} (root={int(root_ok)} inv={int(inv_ok)}) "
            f"| prompt_tok={res['prompt_tokens']:4d} | {res['latency_ms']:7.1f} ms"
        )


if __name__ == "__main__":
    main()
