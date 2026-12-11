# Step 2Q Dependency Legal Handoff Package (Finalized for External Counsel)
## Phase 3C.4D, Step 2Q

**Required Status:** **`LEGAL_REVIEW_REQUIRED`**  
**Project License (Owner-Approved):** **Apache License 2.0** (`LICENSE` and ADR-000 confirmed 2026-11-28)  
**Disclaimer:** Observed metadata and local license texts only; not a legal conclusion. No dependencies, lockfiles, or Docker configuration were modified.

---

## 1. Intended Source & Docker Image Distribution Model (`VERIFIED`)

1. **Public Source Repository (`Apache-2.0`):** Nexus Agent Platform source code, architecture documentation, and declarative dependency manifests (`pyproject.toml`, `requirements.txt`, `poc/voice-agent/pyproject.toml`, `poc/voice-agent/requirements.lock`) are intended for open-source release under **Apache License 2.0**. The source repository declares dependencies by name/version without bundling third-party Python wheels.
2. **Docker Container Distribution (`poc/voice-agent/docker/Dockerfile`):** Lines 33–34 copy `poc/voice-agent/requirements.lock` (`2,169` SHA-256 digests) and run `pip install --no-cache-dir --require-hashes --no-deps -r /app/requirements.lock` into a `python:3.12-slim-bookworm` container image. All 9 dependencies below are **pinned in `requirements.lock`** and installed inside built container images.

---

## 2. Included Reference Artifacts (`VERIFIED`)

| Artifact | Purpose | Path |
|---|---|---|
| CycloneDX 1.5 SBOM | Installed-environment inventory (104 packages, 230 edges) | `docs/evidence/phase-3c-4d-step-2k/sbom_cyclonedx.json` |
| Detailed Dependency Packet | Direct/transitive paths & `.dist-info` metadata | `docs/evidence/phase-3c-4d-step-2p/step2p_qualified_legal_review_packet.md` |
| Hash-Pinned Lockfile | Exact container dependency set (`2,169` SHA-256 hashes) | `poc/voice-agent/requirements.lock` |
| Container Build Definition | Docker image build instructions (`--require-hashes --no-deps`) | `poc/voice-agent/docker/Dockerfile` |
| Complete `MODEL_LICENSE` Text | Verbatim LiveKit Model License Agreement (`113` lines) | Attached in **Appendix A** below |

---

## 3. Counsel Handoff Table (9 Flagged Dependencies)

| Package | Pinned Version (`requirements.lock`) | In Docker Image? | Local License Evidence (`VERIFIED` in `.venv`) | Counsel Questions |
|---|---|---|---|---|
| `psycopg` | `3.3.9` | **Yes** | `LGPL-3.0-only` (`psycopg-3.3.9.dist-info/licenses/LICENSE.txt`) | LGPL-3.0-only obligations for source declarations vs. Docker container distribution. |
| `psycopg-binary` | `3.3.9` | **Yes** | `LGPL-3.0-only` (`psycopg_binary-3.3.9.dist-info/licenses/LICENSE.txt`) | LGPL-3.0-only relinking, source-offer, and notice obligations for bundled binary wheels in containers. |
| `psycopg-pool` | `3.3.3` | **Yes** | `LGPL-3.0-only` (`psycopg_pool-3.3.3.dist-info/licenses/LICENSE.txt`) | Same LGPL-3.0-only container distribution check. |
| `crc32c` | `2.8` | **Yes** | `LGPL-2.1-or-later` (`crc32c-2.8.dist-info/licenses/LICENSE*`, transitive via `oci`) | LGPL-2.1-or-later obligations in distributed container images. |
| `certifi` | `2026.11.20` | **Yes** | `MPL-2.0` (`certifi-2026.11.20.dist-info/licenses/LICENSE`, transitive) | Unmodified MPL-2.0 notice/source-availability compliance in container redistribution. |
| `livekit-local-inference` | `0.3.2` | **Yes** | `Apache-2.0` (`LICENSE`) + **`MODEL_LICENSE`** (Appendix A, transitive via `livekit-agents`) | Compatibility of framework-restricted `MODEL_LICENSE` (prohibiting standalone use or model-output training) with Apache-2.0 repo & Docker image distribution. |
| `colorama` | `0.4.6` | **Yes** | **Metadata discrepancy:** `NOASSERTION` in `License-Expression`, while `colorama-0.4.6.dist-info/licenses/LICENSE.txt` contains BSD-3-Clause text | Confirm BSD-3-Clause notice compliance despite missing metadata field. |
| `markdown-it-py` | `4.3.0` | **Yes** | **Metadata discrepancy:** `NOASSERTION` in `License-Expression`, while `markdown_it_py-4.3.0.dist-info/licenses/LICENSE` contains MIT text | Confirm MIT notice compliance despite missing metadata field. |
| `mdurl` | `0.1.2` | **Yes** | **Metadata discrepancy:** `NOASSERTION` in `License-Expression`, while `mdurl-0.1.2.dist-info/LICENSE` contains MIT text | Confirm MIT notice compliance despite missing metadata field. |

---

## 4. Specific Questions for Qualified Counsel (Including Identified Evidence Gaps)

1. **Apache-2.0 Source & Docker Distribution:** Can Nexus be distributed under Apache-2.0 (source repo and Docker image built from `requirements.lock`) alongside the dependencies above?
2. **LGPL-3.0-only & LGPL-2.1-or-later (`psycopg*`, `crc32c`):** What notice, attribution, relinking, or corresponding-source obligations apply to distributed Docker images?
3. **MPL-2.0 (`certifi`):** What notice or source-availability obligations apply to unmodified `certifi` in container images?
4. **Evidence Gap 1 — Missing Root `NOTICE` File:** The repository currently has **no root `NOTICE` file**. Does Apache-2.0 source release or Docker container distribution require creating a root `NOTICE` file consolidating third-party attributions (e.g., `cryptography`, `livekit*`, `psycopg*`, `MODEL_LICENSE` copyright notices)?
5. **Evidence Gap 2 — Complete `MODEL_LICENSE` Terms (Appendix A):** Please review the complete `livekit-local-inference==0.3.2` `MODEL_LICENSE` attached in Appendix A (including Section 3 limitation on standalone/non-LiveKit-Agents use, Section 3(ii) output restriction, Section 8 automatic termination, and Section 9 California governing law) for compatibility with open-source Apache-2.0 distribution and container redistribution.
6. **Evidence Gap 3 — Remaining 104-Package SBOM & Offline Resolution:** `sbom_cyclonedx.json` was generated offline from `poc/voice-agent/.venv` without a line-by-line audit of all 104 `.dist-info/licenses/*` files or fresh PyPI resolution. Please advise whether full primary-text verification of all transitive packages and the 3 `NOASSERTION` metadata packages (`colorama`, `markdown-it-py`, `mdurl`) is required prior to release.

---

## Appendix A: Complete Verbatim `MODEL_LICENSE` (`livekit-local-inference==0.3.2`)

Source: `livekit_local_inference-0.3.2.dist-info/licenses/MODEL_LICENSE` (`5,623` bytes, `113` lines)

```text
LIVEKIT MODEL LICENSE AGREEMENT

1. Introduction

   LiveKit Incorporated ("LiveKit") is making available its proprietary models for
   use pursuant to the terms and conditions of this Agreement. As further
   described below, you may use these LiveKit models freely but can only use them
   together with the LiveKit Agents framework. You cannot use the LiveKit models
   on a standalone basis or with any other frameworks.

   BY CLICKING "I ACCEPT," OR BY DOWNLOADING, INSTALLING, OR OTHERWISE ACCESSING
   OR USING THE LIVEKIT MATERIALS, YOU AGREE THAT YOU HAVE READ AND UNDERSTOOD,
   AND, AS A CONDITION TO YOUR USE OF THE LIVEKIT MATERIALS, YOU AGREE TO BE
   BOUND BY, THE FOLLOWING TERMS AND CONDITIONS.

2. Definitions

   "Agreement" means this LiveKit Model License Agreement.

   "Documentation" means the specifications, manuals, and documentation
   accompanying any LiveKit Model and distributed by LiveKit.

   "Licensee" or "you" means the individual or entity agreeing to be bound by
   this Agreement.

   "LiveKit Agents" means the proprietary LiveKit software framework for building
   real-time multimodal AI applications with programmable backend participants.

   "LiveKit Materials" means, collectively, the LiveKit Models and Documentation.

   "LiveKit Model" means any of LiveKit's proprietary software models or
   algorithms, including machine-learning software code, model weights,
   inference-enabling software code, training-enabling software code, and
   fine-tuning enabling software code. Any derivative works of a LiveKit Model,
   whether developed by LiveKit, you, or any third party, will be deemed the
   "LiveKit Model" for the purposes of this Agreement.

3. License Rights

   Right to Use LiveKit Materials. Subject to the terms and conditions of this
   Agreement, including the requirements of Section 3.b, LiveKit grants you a
   nonexclusive, nontransferable, worldwide, royalty-free license under LiveKit's
   intellectual property rights to use, reproduce, distribute, copy, and create
   derivative works of the LiveKit Materials.

   Limitation on Use. As a condition to your use of the LiveKit Materials, you
   agree: (i) not to use any LiveKit Models on a standalone basis or with any
   frameworks other than LiveKit Agents; (ii) not to use any LiveKit Materials or
   any output from, or results of using, LiveKit Models (including any derivative
   works thereof) to improve or otherwise develop any other models that are not
   LiveKit Models; or (iii) distribute or otherwise make available the LiveKit
   Materials (including any derivative works thereof) except (x) pursuant to the
   terms of this Agreement, and (y) you reproduce the above copyright notice.

4. Intellectual Property

   The LiveKit Materials are owned by LiveKit and its licensors. Except for the
   rights granted to you under this Agreement, all rights are reserved and no
   other express or implied rights are granted.

   You will own any derivative works that you created from the LiveKit Materials,
   subject to the terms of this Agreement.

5. Disclaimer

   UNLESS REQUIRED BY APPLICABLE LAW OR AGREED TO IN WRITING, LIVEKIT PROVIDES
   THE LIVEKIT MATERIALS, AND ANY OUTPUT OR RESULTS THEREFROM, ON AN "AS IS"
   BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, EITHER EXPRESS OR IMPLIED,
   INCLUDING, WITHOUT LIMITATION, ANY WARRANTIES OR CONDITIONS OF TITLE,
   NON-INFRINGEMENT, MERCHANTABILITY, OR FITNESS FOR A PARTICULAR PURPOSE. YOU
   ARE SOLELY RESPONSIBLE FOR DETERMINING THE APPROPRIATENESS OF USING OR
   REDISTRIBUTING THE LIVEKIT MATERIALS AND ASSUME ANY RISKS ASSOCIATED WITH YOUR
   USE OF THE LIVEKIT MATERIALS AND ANY OUTPUT AND RESULTS.

6. Limitation of Liability

   IN NO EVENT AND UNDER NO LEGAL THEORY, WHETHER IN TORT (INCLUDING NEGLIGENCE),
   CONTRACT, OR OTHERWISE, UNLESS REQUIRED BY APPLICABLE LAW (SUCH AS DELIBERATE
   AND GROSSLY NEGLIGENT ACTS) OR AGREED TO IN WRITING, WILL LIVEKIT BE LIABLE TO
   YOU FOR INDIRECT DAMAGES, INCLUDING ANY SPECIAL, INCIDENTAL, OR CONSEQUENTIAL
   DAMAGES OF ANY CHARACTER ARISING AS A RESULT OF THIS AGREEMENT OR OUT OF THE
   USE OF, OR INABILITY TO USE, THE LIVEKIT MATERIALS OR ANY OUTPUT AND RESULTS
   THEREFROM (INCLUDING BUT NOT LIMITED TO DAMAGES FOR LOSS OF GOODWILL, WORK
   STOPPAGE, COMPUTER FAILURE OR MALFUNCTION, OR ANY AND ALL OTHER COMMERCIAL
   DAMAGES OR LOSSES), EVEN IF LIVEKIT HAS BEEN ADVISED OF THE POSSIBILITY OF
   SUCH DAMAGES.

7. Trademarks

   This Agreement does not grant permission to use the trade names, trademarks,
   service marks, or product names of LiveKit, except as required for reasonable
   and customary use in describing the origin of the LiveKit Materials.

8. Term and Termination

   The term of this Agreement commences upon your acceptance of this Agreement
   and continues in effect until you cease using the LiveKit Materials or it is
   terminated by either party (on immediate written notice to the other party).
   This Agreement will automatically terminate if you breach any of its terms.
   Upon termination, you must immediately cease all use of the LiveKit Materials.
   Sections 4, 5, 6, and 9 will survive termination.

9. Governing Law and Venue

   This Agreement is subject to the laws of the State of California, without
   regard to its conflict of laws principles. The UN Convention on Contracts for
   the International Sale of Goods does not apply to this Agreement. The courts
   located in San Francisco, California, have exclusive jurisdiction for any
   dispute arising out of this Agreement.

+ + + +

Last Updated: November 25, 2024
```
