# Model ID and Capability Verification: `openai/gpt-6.2-astra-pro`

**Date:** `2026-11-28`  
**Authoritative Reference:** `https://openrouter.ai/openai/gpt-6.2-astra-pro/` (retrieved via search index on `2026-11-28`; zero provider API/DNS calls)

---

## 1. Published Model Specifications vs Nexus Representation

| Property | Official OpenRouter Reference | Nexus Representation (`register_gpt62_astra_pro_model`) | Status |
| :--- | :--- | :--- | :---: |
| **Exact Model ID** | `openai/gpt-6.2-astra-pro` | `openai/gpt-6.2-astra-pro` | **Verified & Registered** |
| **Reasoning Support** | Active (`reasoning.mode = "pro"`, OpenRouter `reasoning` param) | `supports_reasoning_effort = True` *(Note: ChatRequest lacks `reasoning.max_tokens` / `reasoning.mode` control)* | **Verified (Param gap noted)** |
| **Reasoning Metadata Continuity** | Returns `reasoning_details` array; multi-turn continuity requires passing `reasoning_details` back in assistant turns | `OpenRouterAdapter.normalize_request` & `normalize_response` & `normalize_stream_chunk` preserve `reasoning_details` opaquely and separate from `content` | **Verified & Tested Offline** |
| **Streaming Support** | Yes (SSE + `stream_options={"include_usage": true}`) | `supports_streaming = True` | **Verified & Tested Offline** |
| **Tool-Call Support** | Yes (`tools`, `tool_choice`, tool call IDs + JSON arguments) | `supports_tools = True`; `ToolCall(id, name, arguments)` preserved | **Verified & Tested Offline** |
| **Context Window** | `~1,050,000` tokens (`272,000` standard input tier threshold) | `context_window = 1_050_000` (`context_length_tier="<=272k"` enforced for standard rate) | **Verified & Enforced `<=272k`** |
| **Max Output Tokens** | `128,000` tokens (combined reasoning + visible completion) | `max_output_tokens = 128_000` | **Verified** |
| **Voice Certification** | Not certified for low-latency real-time voice | **`is_voice_certified = False`** | **Explicit Blocker for Voice Pipeline** |
