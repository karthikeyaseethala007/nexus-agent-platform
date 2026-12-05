# Open-Source Licensing Inventory & Legal Obligations — Nexus Agent Platform

This document catalogs the exact licenses, copyright notices, third-party dependencies, and legal obligations across all 18 candidate repositories evaluated for the Nexus Agent Platform.

---

## 1. Candidate Licensing Master Table

| Candidate Repository | Pinned Commit SHA | Primary SPDX License | Commercial Use Permitted? | Patent Grant Clause? | Attribution Requirements |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`skillspector`** | `9ef0ee182fb8f3a39e944efd15e581179d671be6` | `Apache-2.0` | **Yes (Unrestricted)** | **Yes (Section 3)** | Preserve copyright notice and `LICENSE` in distributions. |
| **`Agent-Reach`** | `cf95d081fdb41b9d4c79ea011e4fce9d3fe52e85` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text and copyright notice. |
| **`browser-use`** | `e682e0dc02d77a307a5b2aedf17142c2cd69af5b` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text and copyright notice. |
| **`playwright-mcp`** | `2337aff0213d28db41d3e3daf48cee19b3d0bd82` | `Apache-2.0` | **Yes (Unrestricted)** | **Yes (Section 3)** | Preserve Microsoft copyright and Apache 2.0 terms. |
| **`hyperframes`** | `e8f52dc866221ff8ffad06ce4c198d0d969aaa05` | `Apache-2.0` | **Yes (Unrestricted)** | **Yes (Section 3)** | Preserve HeyGen copyright, NOTICE file, and Apache 2.0 terms. |
| **`remotion`** | `970849fc1921ed7e0c3175132fe9580e8875ab2f` | `Custom (Two-Tier)` | **RESTRICTED** | No | **Free only for individuals & companies with $\le 3$ employees. Paid commercial license required for companies with $> 3$ employees.** |
| **`motionmaxxing`** | `8c8ec0f2a6f6c9a0da15cd24f7b1298ab298368c` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text and NOTICE. |
| **`smashcut`** | `49c822aa5c68d83d2801a09469c2e69937e4b0e3` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text. |
| **`video-production-master`** | `12af1003027ced1c159a9060e57b65e90ae64fae` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text. |
| **`blendrelay-mcp`** | `f080d89cea14907fb8ab74323a7761d0fe3810c1` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text. |
| **`blender-production`** | `941f74d39888e4f9cad3f804ab8807a6824c1058` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text. |
| **`three.js`** | `06f796f88e9522a6194a08fa7d125260614b4cb5` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text and Mr.doob copyright. |
| **`react-three-fiber`** | `d74622ea8ed717f7212d7e19d65ff3e325508389` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text and Pmndrs copyright. |
| **`instagram-agent-skill`** | `19a005aed06fe575cb99d8d3a472dbfdf0ff6d3e` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text. |
| **`instagram-agent`** | `acd7615e7ad906809cd65284d70319dd7fe4dfac` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text and NateGold copyright. |
| **`earshot`** | `7a7f7c5c70d4a763a1eca4b3666af7c77e313f97` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text. |
| **`voicestudio`** | `51a0cf64aa7b2091aaab41a85b271a680410e500` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text. |
| **`PaperOrchestra`** | `6a319132932ee031e2d759b0f7f5075cf77bd1cf` | `MIT` | **Yes (Unrestricted)** | No | Preserve MIT license text and arXiv attribution. |

---

## 2. Critical Legal & Licensing Analysis

### 2.1 The Remotion Two-Tier Commercial License Restriction
- **Legal Analysis:** Remotion operates under a custom two-tier license:
  - It is free for individuals, non-profits, and for-profit entities with **at most 3 employees**.
  - For-profit companies with **4 or more employees** must purchase a commercial Company License from Remotion Innovation GmbH.
- **Architectural Consequence for Nexus:**
  - As an open-source, production-oriented platform, **Nexus cannot bundle Remotion as a hard mandatory dependency**. Doing so would impose commercial licensing fees on any downstream business user with 4+ employees.
  - **Resolution:**
    1. Nexus designates **HyperFrames (Apache 2.0)** and **FFmpeg** as its primary unencumbered, fully open-source video rendering pipeline.
    2. Remotion support is maintained as an **optional, decoupled adapter/plugin**. Users who qualify for Remotion's free tier or hold a commercial license can enable the plugin via configuration.

### 2.2 Apache License 2.0 vs. MIT License in Nexus
- The evaluated ecosystem contains a blend of MIT (14 repositories) and Apache 2.0 (4 repositories).
- Both licenses are fully permissive and mutually compatible. MIT-licensed components can be integrated into or wrapped by Apache 2.0-licensed projects without conflict, provided that original copyright notices and license texts are retained.
- **Apache 2.0 Advantages for Nexus Core:** Protects users and contributors via express patent grants (Section 3) and patent retaliation defense, which MIT lacks.

### 2.3 FFmpeg Licensing Considerations
- Video assembly workflows rely heavily on `ffmpeg` for transcoding, concatenation, and muxing.
- FFmpeg is licensed under **LGPL v2.1+** by default, but switches to **GPL v2+** if compiled with certain flags (e.g. `--enable-gpl`, `--enable-libx264`, `--enable-libx265`).
- **Resolution:** Nexus interacts with FFmpeg exclusively via command-line invocation (`subprocess` with explicit argument lists) or standard container binaries, maintaining a clean process boundary that preserves LGPL/GPL compliance without contaminating Nexus's own codebase.

### 2.4 Separation from n8n Community Edition License
- **n8n Community Edition** is licensed under the **Sustainable Use License (fair-code)**.
- Under this license, self-hosted internal usage is completely free, but providing n8n as a commercial hosted service (SaaS) requires an enterprise commercial license.
- Nexus is an external integration platform communicating with n8n strictly through public webhooks and REST APIs. It is **not** a fork, modification, or derivative work of n8n.
- All Nexus capability manifests, agent specifications, and services maintain strict license separation from n8n.

---

## 3. Attribution Ledger Template

Every component adapted from external repositories into the Nexus Capability Registry must be logged in the Attribution Ledger (`docs/attribution/THIRD_PARTY_NOTICES.md`):

```markdown
### Component Attribution Record: `blender-production`
- **Origin Repository:** `https://github.com/per-simmons/blender-production`
- **Pinned Commit:** `941f74d39888e4f9cad3f804ab8807a6824c1058`
- **License:** MIT License
- **Copyright:** (c) 2026 Per Simmons
- **Nexus Usage:** Adapted into Blender Production specialist agent skills.
- **Modifications:** Added container health checks and MCP socket bindings.
```

