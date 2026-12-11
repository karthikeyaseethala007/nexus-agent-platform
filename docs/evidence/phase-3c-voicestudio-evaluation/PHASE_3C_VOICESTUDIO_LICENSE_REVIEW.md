# Nexus Agent Platform — Phase 3C: VoiceStudio Licensing & Commercial-Use Review

**Retrieval Date:** `2026-11-27`  
**Upstream Reference:** `https://github.com/debpalash/VoiceStudio` (commit `a9c0b550ea1322f97cfc052632c8f0450b153794`, `v0.5.9-beta.9`)  
**Policy Rule:** `UNKNOWN` or incomplete component closure must **never** be treated as commercial permission.

---

## 1. Application, Code, Bundled Runtime & Dependency Analysis (§6)

1. **VoiceStudio Application (`LICENSE`, `LICENSE-NOTICE.md`, `package.json`):**
   - **License:** `GNU Affero General Public License v3.0 only` (`AGPL-3.0-only`).
   - **Network-Service Impact for Nexus:** Under AGPL-3.0 §13, if Nexus modifies VoiceStudio and exposes a service over a network (or incorporates AGPL code into Nexus backend processes), Nexus would be required to make complete corresponding source code available to network users under AGPL-3.0 — **unless** Nexus operates unmodified VoiceStudio strictly behind an isolated service boundary (with legal review verifying whether network interaction with end users triggers AGPL §13 or a separate commercial license from Yupcha Softwares Private Limited is needed). Electron T3-adapted UI pieces retain MIT (`electron/T3CODE-LICENSE.txt`).
2. **Bundled `omnivoice` Package (`LICENSE-NOTICE.md`, `pyproject.toml`):**
   - Code licensed under **Apache-2.0** by Han Zhu et al.
   - **CRITICAL:** Apache-2.0 applies ONLY to the Python code, **NOT** the pretrained weights!
3. **Default Model (`k2-fsa/OmniVoice`) & Tokenizer Terms (`backend/config/model_licenses.json`, `LICENSE-NOTICE.md`):**
   - **`k2-fsa/OmniVoice` (pinned revision `c5fdb5ccb189668d56333f77ba2629f4cd7535f4`):**
     - Code license: `Apache-2.0`.
     - Weights license: `CC-BY-NC` (version unspecified on model card) — **RESTRICTED / NON-COMMERCIAL**.
     - `audio_tokenizer/LICENSE`: Adds **Boson AI Higgs Audio 2** and **Meta Llama 3** community terms (which impose output/LLM improvement restrictions and separate license terms). `component_closure: "incomplete"`, `commercial_outputs: "unknown"`.
     - Note: Upstream commit `d90e9d4edb8aa9966c9ab28d87de75efda20d35f` (`2026-11-27`) specifically added tokenizer license checking against the installed revision (`#4498`).
4. **Bundled Native Binaries & Third-Party Dependencies (`LICENSE-NOTICE.md`, `docs/licensing/pyav-15.1.0-audit.md`):**
   - **PyAV `15.1.0` wheels:** Bundle **FFmpeg**, **x264** (`GPL`), and **x265** (`GPL`) native libraries with unresolved redistribution requirements documented in `pyav-15.1.0-audit.md` (`RESTRICTED` / `UNKNOWN` for proprietary redistribution).
   - **`bin/omnivoice-tts-*` native binaries (`omnivoice_gguf`)**, `bun.lock`, `uv.lock`, Rust `Cargo.lock` dependencies, and `LICENSE-GATED` engines (`supertonic3`, `pockettts`) carry independent licenses (`core/engine_licenses.py`).
5. **Watermarking & Generated Output Rights (`services/watermark.py`, `backend/config/model_licenses.json`):**
   - VoiceStudio embeds AudioSeal watermarks (`mark_synthetic`) and explicitly marks `commercial_outputs: "unknown"` (or `"restricted"` e.g. `Drama-3`) across ALL 75 entries in `model_licenses.json` as of `2026-11-27`. Upstream's `LICENSE-NOTICE.md` explicitly states: *"no production model currently has the complete evidence needed for this reviewed workflow."*

---

## 2. Model-by-Model Licensing & Commercial-Use Table (§6)

Evaluated directly from upstream `backend/config/model_licenses.json` (`75` total catalogued models; representative core TTS, cloning, tokenizer, and STT families shown below):

| Engine / Model | Code License | Weight License | Commercial Use | Redistribution | Evidence |
|---|---|---|---|---|---|
| **VoiceStudio App** (`debpalash/VoiceStudio`) | `AGPL-3.0-only` | N/A (app) | **RESTRICTED** (AGPL-3.0 §13 / copyleft or paid commercial license) | **RESTRICTED** (AGPL-3.0 source-offer obligations) | [`LICENSE`](https://github.com/debpalash/VoiceStudio/blob/a9c0b550ea1322f97cfc052632c8f0450b153794/LICENSE), [`LICENSE-NOTICE.md`](https://github.com/debpalash/VoiceStudio/blob/a9c0b550ea1322f97cfc052632c8f0450b153794/LICENSE-NOTICE.md) |
| **Default TTS: `k2-fsa/OmniVoice`** (`omnivoice`, `omnivoice-subprocess`) | `Apache-2.0` (`omnivoice/`) | `CC-BY-NC` (unspecified ver.) + Boson Higgs Audio 2 + Meta Llama 3 | **RESTRICTED** (`commercial_inference: restricted`, `commercial_outputs: unknown`) | **RESTRICTED** (NC weights + incomplete component closure) | `backend/config/model_licenses.json`, HF rev `c5fdb5cc...` |
| **`Serveurperso/OmniVoice-GGUF`** (`omnivoice-gguf`) | GGML / `Apache-2.0` (`omnivoice`) | `CC-BY-NC-4.0`; Higgs Audio 2; Meta Llama 3 | **RESTRICTED** (`noncommercial`) | **RESTRICTED** | `backend/config/model_licenses.json` |
| **`eustlb/higgs-audio-v2-tokenizer`** (OmniVoice dependency) | `UNKNOWN` | `NOASSERTION` (`Higgs Audio 2` / `Llama 3` family) | **UNKNOWN** (`commercial_use: false`) | **UNKNOWN** | `backend/config/model_licenses.json` |
| **`openbmb/VoxCPM2`** (`voxcpm2`) | `Apache-2.0` (upstream) | `Apache-2.0` (model card metadata; `commercial_use: false` / `unreviewed` in VoiceStudio) | **UNKNOWN** (upstream card claims Apache-2.0, unreviewed component/output closure in VoiceStudio) | **UNKNOWN** | `backend/config/model_licenses.json` |
| **`KittenML/kitten-tts-mini-0.8`** (`kittentts`) | `Apache-2.0` (metadata) | `Apache-2.0` (metadata; `unreviewed`) | **UNKNOWN** | **UNKNOWN** | `backend/config/model_licenses.json` |
| **`OpenMOSS-Team/MOSS-TTS-Nano`** / **`MOSS-TTS-v1.5`** + `MOSS-Audio-Tokenizer` | `Apache-2.0` (metadata) | `Apache-2.0` (metadata; `unreviewed`) | **UNKNOWN** | **UNKNOWN** | `backend/config/model_licenses.json` |
| **`Lourdle/Fun-CosyVoice3-0.5B-2512-GGUF`** (`cosyvoice-gguf`) | `Apache-2.0` (metadata) | `Apache-2.0` (unreviewed) | **UNKNOWN** | **UNKNOWN** | `backend/config/model_licenses.json` |
| **`kyutai/pocket-tts`** (`pockettts`) | `MIT` / license-gated (`engine_licenses.py`) | `CC-BY-4.0` (metadata; unreviewed) | **UNKNOWN** (gated in UI; output/consent unverified) | **UNKNOWN** | `backend/config/model_licenses.json`, `backend/core/engine_licenses.py` |
| **`Supertone/supertonic-3`** (`supertonic3`) | License-gated | `OpenRAIL` (`openrail`; unreviewed) | **UNKNOWN** (OpenRAIL use restrictions apply; needs full review) | **UNKNOWN** | `backend/config/model_licenses.json`, `backend/core/engine_licenses.py` |
| **`IndexTeam/IndexTTS-2.5`** (`indextts2`) | `other` | `other` (unreviewed) | **UNKNOWN** | **UNKNOWN** | `backend/config/model_licenses.json` |
| **`Jmica/Drama-3-GGUF`** (`audiocpp-drama3`) | `GPL`/`other` | `fish-audio-community-license-v1.0` | **RESTRICTED** (`noncommercial` inference & outputs) | **RESTRICTED** | `backend/config/model_licenses.json` |
| **MLX-Audio (`Kokoro` / `MeloTTS-English-v3-MLX` / `OuteTTS` / `Chatterbox`)** | `MIT` (MLX-Audio framework, needs dependency check) | Mixed: `MeloTTS`=`MIT`, `OuteTTS`=`CC-BY-NC-SA-4.0 + Llama-3.2`, `Chatterbox`=`NOASSERTION` | **RESTRICTED** (`OuteTTS`) / **UNKNOWN** (`MeloTTS`, `Chatterbox` unreviewed) | **RESTRICTED** / **UNKNOWN** | `backend/config/model_licenses.json` |
| **ASR: `Systran/faster-whisper-*` / `mlx-community/whisper-large-v3-mlx` / `ggerganov/whisper.cpp` / `UsefulSensors/moonshine-*`** | `MIT` / `Apache-2.0` | `MIT` / `Apache-2.0` (`unreviewed` by VoiceStudio) | **UNKNOWN** (upstream metadata permissive `MIT`/`Apache-2.0`, requires Nexus legal sign-off on weights + tokenizer closure) | **UNKNOWN** | `backend/config/model_licenses.json`, `docs/licensing/model-inventory.md` |
| **ASR: `nvidia/parakeet-tdt-0.6b-v3` (`parakeet-mlx` / `nemo-parakeet`)** | `Apache-2.0` (`NeMo`) / `MIT` (`mlx`) | `CC-BY-4.0` (unreviewed; attribution required) | **UNKNOWN** (attribution & derivative output review needed) | **UNKNOWN** | `backend/config/model_licenses.json` |
| **ASR: `mlx-community/whisper-large-v3-turbo` / `iic/SenseVoiceSmall`** | Mixed | `NOASSERTION` (`SenseVoiceSmall` on ModelScope, failed HF metadata) | **UNKNOWN** | **UNKNOWN** | `backend/config/model_licenses.json`, `docs/licensing/model-inventory.md` |
| **Diarization / Separation: `pyannote/speaker-diarization-3.1` / `adefossez/HTDemucs`** | `MIT` | `MIT` (`pyannote` HF-gated; `HTDemucs` `NOASSERTION`) | **UNKNOWN** | **UNKNOWN** | `backend/config/model_licenses.json` |
| **Translation: `facebook/nllb-200-distilled-600M`** | `MIT` | `CC-BY-NC-4.0` | **RESTRICTED** (`noncommercial`) | **RESTRICTED** | `backend/config/model_licenses.json` |
| **PyAV `15.1.0` + FFmpeg/x264/x265 wheels** | `BSD-3` (`PyAV`) + `LGPL/GPL` (`FFmpeg/x264/x265`) | N/A | **UNKNOWN** | **RESTRICTED** (unresolved GPL codec/FFmpeg notices) | `docs/licensing/pyav-15.1.0-audit.md` |

---

## 3. Commercial-Use Gate Summary

- **Default Model (`k2-fsa/OmniVoice`):** **NOT cleared for commercial production use** (`CC-BY-NC` weights + Boson Higgs Audio 2 + Meta Llama 3 terms).
- **Zero Cleared Default Engines:** All `75` models in `backend/config/model_licenses.json` currently have `commercial_use: false` and incomplete component/output review (`CLEAR: 0`). Before any commercial Nexus deployment, Nexus legal must both resolve AGPL-3.0 architecture/licensing boundaries **and** explicitly clear a specific permissive-weight model (e.g., verifying primary Hugging Face/GitHub weights + tokenizers + vocoders for `Apache-2.0`/`MIT` engines such as `VoxCPM2`, `MOSS-TTS-Nano`, `CosyVoice3`, `Faster-Whisper`/`Whisper.cpp`) — **never** the default `OmniVoice` model.
