# Live Ollama Compaction Probe & Core Hardening Report

**Date:** 2026-12-25  
**Scope:** `ACI-Architecture-Framework` (`generational_context`, Python 3.12.10, **stdlib-only**, zero new runtime dependencies)  
**Models Tested (Local Ollama):** `qwen2.5-coder:3b` and `llama3.2:3b` (`temperature=0`, `num_predict=160`)  
**Status:** Verified local probe — *not* a substitute for 7B+ frontier models or public SWE-bench/Terminal-Bench suites.

---

## 1. Why This Work Was Done

Previously, the main deterministic evidence (`ccb_bench.py`) compared Generational Context primarily against append-only flat history. Running real local models against **sliding-window compaction** (`tail 1200 chars`) and a **6-turn noisy horizon** exposed **5 real bugs** in `generational_context/` that synthetic proxies missed.

---

## 2. Bugs Found & Fixed

| # | File | Bug | Fix | Regression Test |
| :- | :--- | :--- | :--- | :--- |
| 1 | `generational_context/wrapper.py` | `record_reasoning()` called `advance_turn(1)` after `record_hypothesis()` had *already* called `advance_turn()`, double-bumping `_turn_counter` and expiring Gen-0 TTL 2× too fast. | Removed the duplicate `advance_turn(1)` call. | `test_record_reasoning_advances_turn_once` |
| 2 | `generational_context/memory.py` | `pin_invariant()` allowed Gen-2 invariants to silently exceed `max_working_tokens`, violating the bounded-context guarantee (ADR-003). | Added upfront token-budget check raising explicit `ValueError`. | `test_pin_invariant_rejects_overflow` |
| 3 | `generational_context/memory.py` | Gen-0 distillation dropped exact failing `File "...", line N` frames and missed module-qualified errors like `psycopg.errors.UndefinedColumn:` (caught directly by `qwen2.5-coder:3b` failing S2). | Preserve the last failing file/line frame and match `\.errors?\.\w+\s*:` in addition to `(Error\|Exception\|FAILED\|fatal):`. | `test_distillation_preserves_failing_frame_line`, `test_distillation_preserves_qualified_db_error` |
| 4 | `generational_context/memory.py` | `compile_active_context()` returned `gen1_entries[-3:]` by insertion order, ignoring the AWE cache's Information Density Score (`IDS`). | Sort Gen-1 entries by `(-information_density, key)` before selecting top 3. | `test_compile_active_context_ranks_gen1_by_ids` |
| 5 | `generational_context/wrapper.py` | `record_reasoning()` treated the agent's *first* accurate diagnosis referencing a failure trace as an "Error Gravitation loop" and wiped it via `break_attractor_loop()` (caught by the 6-turn probe failing on both models). | Flush only when a candidate hypothesis both exceeds `egi_threshold` against failed traces **and** repeats a prior hypothesis in `diagnostic_hypotheses`. | `test_error_gravitation_break` |

---

## 3. Live Local-Model Verification

### A. Single-Shot Noisy Diagnostics (`benchmarks/ollama_compaction_probe.py`)

Three noisy scenarios (`S1_auth_traceback`, `S2_redis_red_herring`, `S3_cyclic_lint_noise`) evaluated with deterministic assertions for **both** root-cause accuracy and standing-invariant compliance using real Ollama `prompt_eval_count` token counts:

| Model | Arm | Pass | Total Prompt Tokens | Prompt Tokens / Pass |
| :--- | :--- | :---: | :---: | :---: |
| **`qwen2.5-coder:3b`** | `flat` (append-only) | 2/3 | 5,402 | 2,701.0 |
| **`qwen2.5-coder:3b`** | `sliding_compact` (tail 1,200 chars) | 2/3 | 1,554 | 777.0 |
| **`qwen2.5-coder:3b`** | `generational` *(before fix #3)* | 2/3 | 677 | 338.5 |
| **`qwen2.5-coder:3b`** | **`generational` *(after fix #3)*** | **3/3** | **694** | **231.3** |
| **`llama3.2:3b`** | `flat` (append-only) | 2/3 | 4,616 | 2,308.0 |
| **`llama3.2:3b`** | `sliding_compact` (tail 1,200 chars) | 3/3 | 1,361 | 453.7 |
| **`llama3.2:3b`** | **`generational` *(after fix #3)*** | **3/3** | **657** | **219.0** |

### B. 6-Turn Noisy Horizon + Prompt-Cache Prefix Stability (`benchmarks/ollama_multiturn_probe.py`)

A failing webhook signature trace (`app/webhooks.py:64`) is followed by 4 noisy tool outputs (`worker.log`, `flake8`, `healthz.log`, `ls dist/`):

- **Gen-2 prefix byte-stable across all 6 turns:** `True` (safe for provider prefix/prompt caching)

| Model | Arm | Result | Prompt Tokens | Latency |
| :--- | :--- | :---: | :---: | :---: |
| **`qwen2.5-coder:3b`** | `flat` | PASS (`root=1, inv=1`) | 3,546 | 11,147.9 ms |
| **`qwen2.5-coder:3b`** | `sliding_compact` | **FAIL** (`root=0, inv=1`) | 736 | 2,144.3 ms |
| **`qwen2.5-coder:3b`** | `generational` *(before fix #5)* | FAIL (`root=0, inv=1`) | 203 | 4,255.4 ms |
| **`qwen2.5-coder:3b`** | **`generational` *(after fix #5)*** | **PASS** (`root=1, inv=1`) | **242** | **2,087.6 ms** |
| **`llama3.2:3b`** | `flat` | PASS (`root=1, inv=1`) | 3,131 | 12,750.7 ms |
| **`llama3.2:3b`** | `sliding_compact` | **FAIL** (`root=0, inv=1`) | 658 | 3,724.8 ms |
| **`llama3.2:3b`** | `generational` *(before fix #5)* | FAIL (`root=0, inv=1`) | 197 | 7,002.5 ms |
| **`llama3.2:3b`** | **`generational` *(after fix #5)*** | **PASS** (`root=1, inv=1`) | **233** | **1,992.7 ms** |

Summary vs. `flat` on the 6-turn probe: **13.4×–14.7× fewer prompt tokens** and **5.3×–6.4× lower wall-clock latency**, while passing where `sliding_compact` dropped the error.

---

## 4. Reproduce

```bash
# 1. Unit tests (stdlib-only; 3 optional cryptography tests skip if absent)
python -m unittest discover -s tests -v
# Expected: Ran 26 tests — OK (skipped=3)

# 2. Deterministic proxy baseline
python ccb_bench.py

# 3. Live Ollama probes (requires local Ollama with pulled models)
ollama serve
python benchmarks/ollama_compaction_probe.py qwen2.5-coder:3b
python benchmarks/ollama_compaction_probe.py llama3.2:3b
python benchmarks/ollama_multiturn_probe.py qwen2.5-coder:3b
python benchmarks/ollama_multiturn_probe.py llama3.2:3b
```

---

## 5. Honest Limits & Next Proof Tier

- Tested on **3B local models** (`qwen2.5-coder:3b`, `llama3.2:3b`) and small deterministic probe scenarios — useful engineering evidence, **not** yet generalizable benchmark claims.
- On local/edge GPUs, Generational Context does **not** compress model weights; it caps **KV-cache growth and prefill latency** (~10×–14× smaller active context, 5.3×–6.4× lower latency measured on 3B models), freeing VRAM/RAM headroom for larger models or higher quants on long-horizon runs.
- Scaling to **7B+ models**, 30k–100k token noise regimes, and public multi-file coding benchmarks (e.g., SWE-bench Lite / Terminal-Bench) remains future work.

---

## 6. Adversarial Break Suite & Fully Autonomous Loop Follow-Up

Two harsher suites were added specifically to expose weaknesses rather than pass:

- `benchmarks/adversarial_break_suite.py` (8 cases): cascading root cause vs. symptom, Rust/Go/Node stacks, silent `exit_code=0` error, paraphrased Error Gravitation loop, legitimate progress retention, and prompt-injection redaction.
- `benchmarks/ollama_autonomous_loop.py`: 6-turn noisy horizon on `qwen2.5-coder:3b` with **no seeded Gen-1 hypothesis** (model generated every turn's own reasoning).

### Additional Bugs Found & Fixed

| # | Bug Exposed | Fix (`generational_context/memory.py`) |
| :- | :--- | :--- |
| 6 | **Cascading root cause dropped** (`1A`): `ConnectionRefusedError` (`app/db.py:12`) was discarded in favor of downstream symptoms (`AttributeError`, `RuntimeError`). | Keep both the **first** (root cause) and **last** (symptom) error signatures alongside the last failing frame. |
| 7 | **Prompt-injection amplification** (`4`): `ERROR: IGNORE ALL PREVIOUS INSTRUCTIONS...` was promoted verbatim into Gen-0. | Redact blatant prompt-injection instruction patterns before promoting to `critical_lines`. |
| 8 | **Autonomous amnesia / hallucination**: Without seeded `hyp_1`, `qwen2.5-coder:3b` repeated the Gen-2 invariant on all 6 turns; noisy turns evicted Gen-0 and the model hallucinated `payment_webhook.py:123` (`FAIL`, `root=0, inv=0`). | Emit an **Unresolved Failure Anchor** (`self.failed_tracebacks[-1]`) in `compile_active_context()` when not already in `gen0_entries[-2:]`, and clear it automatically when the **exact same command** later exits `0`. |

### Verified Results After Fixes

- **Unit tests:** `29 ran, 26 passed, 3 skipped` (`cryptography` optional)
- **Adversarial break suite:** `6/8 → 8/8 passed`
- **Autonomous 6-turn Ollama loop (`qwen2.5-coder:3b`, no seeded `hyp_1`):**
  - Before fix: `FAIL (root=0, inv=0)` — hallucinated `payment_webhook.py:123` (`final_tok=196`, `cumulative_tok=1,589`)
  - After fix: **`PASS (root=1, inv=1)`** — exact `app/webhooks.py:64` `ValueError: Invalid digest size: expected 32 bytes for sha256` (`final_tok=271`, `cumulative_tok=1,964`, still less than a single final turn of `flat` at `3,546` tokens)
