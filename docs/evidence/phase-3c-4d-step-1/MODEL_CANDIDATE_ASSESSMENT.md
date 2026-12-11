# Phase 3C.4D Step 1: Voice Model Candidate Assessment

**Date:** `2026-11-28`  
**Important Policy Statement (§4):** Static metadata flags (`is_voice_certified=True` from Phase 3A.2.2) and vendor pricing entries do **NOT** constitute empirical Phase 3C.4D voice qualification. Zero live latency measurements exist today; all candidates remain **NOT TESTED LIVE / NOT QUALIFIED**. `openai/gpt-6.2-astra-pro` retains `is_voice_certified=False` and general-purpose reasoning continuity intact.

---

## 1. Repository OpenRouter Gateway Candidates (`DEC-008` Gateway Compatible)

| Model ID | Gateway | Stream / Tools | Context / Max Out | Reasoning Support & Control | Repo Input/Output Pricing | Cache Write Rate | Catalog `is_voice_certified` | Phase 3C.4D Voice Status |
| :--- | :---: | :---: | :---: | :--- | :--- | :---: | :---: | :--- |
| `openai/gpt-4o-mini` | OpenRouter | `True` / `True` | `128k` / `16,384` | `False` (`NO_REASONING_OVERHEAD`) | `$0.15` / `$0.60` /1M (`VERIFIED`, `cached=$0.075`) | `UNKNOWN` | `True` *(static only)* | **`NOT_TESTED_LIVE_CANDIDATE`** *(Primary low-latency candidate #1)* |
| `openai/gpt-4o` | OpenRouter | `True` / `True` | `128k` / `16,384` | `False` (`NO_REASONING_OVERHEAD`) | `$2.50` / `$10.00` /1M (`VERIFIED`, `cached=$1.25`) | `UNKNOWN` | `True` *(static only)* | **`NOT_TESTED_LIVE_CANDIDATE`** *(Candidate #2)* |
| `qwen/qwen3-235b-a22b` | OpenRouter | `True` / `True` | `131,072` / `16,384` | `False` (`NO_REASONING_OVERHEAD`) | `$0.20` / `$0.60` /1M (`VERIFIED`, `cached=$0.05`) | `UNKNOWN` | `True` *(static only)* | **`NOT_TESTED_LIVE_CANDIDATE`** *(Candidate #3 — MoE TTFT variance unmeasured)* |
| `openai/gpt-6.2-astra-pro` | OpenRouter | `True` / `True` | `1,050,000` (`<=272k` verified) / `128,000` | `True` (Pro reasoning enabled; `reasoning_details` preserved) | `$8.00` / `$40.00` /1M (`VERIFIED`, `cached=$0.40`) | `$10.00` (`VERIFIED`) | **`False`** | **`BLOCKED_NON_VOICE_CERTIFIED`** *(General-purpose Pro model; high latency risk)* |
| `anthropic/claude-sonnet-4.5` | OpenRouter | `True` / `True` | `200k` / `32,768` | `True` (configurable) | `$3.00` / `$15.00` /1M (`VERIFIED`, `cached=$0.30`) | `UNKNOWN` | `False` | `NOT_TESTED_LIVE` *(Escalation/reasoning tier)* |
| `anthropic/claude-opus-4.5` | OpenRouter | `True` / `True` | `200k` / `32,768` | `True` (configurable) | `$5.00` / `$25.00` /1M (`VERIFIED`, `cached=$0.50`) | `UNKNOWN` | `False` | `NOT_TESTED_LIVE` *(Escalation/reasoning tier)* |
| `moonshotai/kimi-k2` | OpenRouter | `True` / `True` | `1,048,576` / `32,768` | `True` (configurable) | `$3.00` / `$15.00` /1M (`VERIFIED`, `cached=$0.30`) | `UNKNOWN` | `False` | `NOT_TESTED_LIVE` *(Alt reasoning tier)* |

---

## 2. Non-OpenRouter Direct Catalog Entries (`NON_GATEWAY_DIRECT`)

Entries registered under `OPENAI` (`gpt-6-luna`, `gpt-6.1-sol`, `gpt-6-astra`), `ANTHROPIC` (`claude-haiku-4-5-20251001`, `claude-sonnet-5`, `claude-opus-5`), `MOONSHOT` (`kimi-k3`), and `ALIBABA` (`qwen3.8-flash`, `qwen3.8-max`, `qwen3.8-27b`) lack OpenRouter adapters/credentials in Nexus (`DEC-008`) and do **not** have verified OpenRouter model IDs in the repository. Their OpenRouter slugs and OpenRouter pricing are therefore recorded as **`UNKNOWN`** and were not invented.

## 3. Production Routing & General-Purpose Model Status

- **Production voice default changed?** **NO** (no new production model selected).
- **Astra Pro (`openai/gpt-6.2-astra-pro`) status changed?** **NO** (`is_voice_certified=False`, Pro reasoning and `reasoning_details` continuity intact).
- **Shortlisted candidates for future authorized live Step 2 measurement (subject to live approval + explicit OpenRouter cache-write rate verification):** `openai/gpt-4o-mini`, `openai/gpt-4o`, `qwen/qwen3-235b-a22b`.
