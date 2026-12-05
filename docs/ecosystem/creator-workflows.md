# Nexus Agent Platform: Creator Workflow Walkthroughs

## 1. Overview

This document provides exhaustive, step-by-step architectural walkthroughs for two primary real-world creator workflows supported by the **Nexus Agent Platform**:
1. **Workflow 1: "Create a YouTube tutorial about building a futuristic city in Blender"** (Dual deliverable: 16:9 Long-Form Master + 9:16 Vertical Instagram Reel).
2. **Workflow 2: "Create an interactive 3D website for the futuristic city"** (Responsive WebGL/WebGPU web application built with Three.js / React Three Fiber).

These walkthroughs illustrate how the Nexus Supervisor Agent decomposes high-level intent, orchestrates specialized agents, invokes sandboxed capabilities across compute tiers, enforces security boundaries, and integrates human-in-the-loop approval gates.

---

## 2. Workflow 1: Dual-Format YouTube & Instagram Video Production

### 2.1 Workflow Objective & Specifications
- **Prompt:** *"Create a complete tutorial on building a procedural futuristic sci-fi city in Blender 4.3 using Geometry Nodes. Generate a 16:9 YouTube master video (1080p60) with narrated voiceover, code overlays, and animated title cards, plus an engaging 9:16 vertical Instagram Reel teaser."*
- **Target Deliverables:**
  - `futuristic_city_tutorial_16x9_1080p.mp4` (~6–8 minutes, EBU R128 -14 LUFS audio, chapter markers, burned-in subtitles).
  - `futuristic_city_reel_9x16_1080x1920.mp4` (~45 seconds, vertical crop, rapid hook, captions, background audio beat).
  - Social metadata bundle (SEO title, description, tags, timestamps, Instagram caption & hashtag cluster).

---

### 2.2 Execution Walkthrough Across the 10-Stage Lifecycle

```
[User Request Ingestion]
           |
           v
[Stage 1 & 2: Intent Decomposition & DAG Generation]
           |
           +-----------------------+-----------------------+
           |                       |                       |
           v                       v                       v
    [Research Agent]       [Scriptwriting Agent]   [Social Strategy Agent]
   (Blender 4.3 Nodes)      (A/V Script & Beats)    (Reel Hook & SEO Plan)
           |                       |                       |
           +-----------------------+-----------------------+
                                   |
                                   v
                      [CHECKPOINT: SCRIPT_APPROVED]
                                   |
           +-----------------------+-----------------------+
           |                                               |
           v                                               v
  [Voice & Audio Agent]                           [3D Scene Agent (Blender)]
 (VoiceStudio MCP + Earshot)                     (blendrelay-mcp / bpy script)
           |                                               |
           v                                               v
   [Audio Tracks Generated]                      [Tier C Headless Render]
           |                                     (Blender Cycles/EEVEE-Next)
           |                                               |
           +-----------------------+-----------------------+
                                   |
                                   v
                      [CHECKPOINT: ASSETS_RENDERED]
                                   |
           +-----------------------+-----------------------+
           |                                               |
           v                                               v
[Motion Graphics Agent]                         [Assembly & Render Agent]
(HyperFrames Title/Lower-Thirds)                (video-production-master)
           |                                               |
           +-----------------------+-----------------------+
                                   |
                                   v
                         [Reviewer / Jury Agent]
                         (Quality, Sync, Glitches)
                                   |
                                   v
                     [HUMAN APPROVAL GATE (n8n)]
                     (Token Verification Required)
                                   |
                                   v
                    [DELIVERY & NOTIFICATION STAGE]
```

#### Stage 1: Understand
- **Supervisor Analysis:**
  - Identifies dual aspect ratio requirements (16:9 landscape and 9:16 portrait).
  - Detects technical requirements: Blender 4.3+ Geometry Nodes API, procedural mesh generation, lighting shaders, multitrack audio mixing.
  - Identifies compute tier requirement: Blender rendering requires Tier C (GPU worker).

#### Stage 2: Plan (DAG Generation)
- The Supervisor establishes milestones and dependencies:
  - `Task 1.1`: Technical research on Blender 4.3 Geometry Nodes setup.
  - `Task 1.2`: Two-column A/V scriptwriting (Visual cues vs. Spoken audio).
  - `Task 1.3`: Instagram Reel adaptation script (45s high-energy cut).
  - `Task 2.1`: Voiceover synthesis (`voicestudio` MCP) & SFX generation (`earshot`).
  - `Task 2.2`: Blender Python script creation (`generate_city.py`).
  - `Task 2.3`: Headless 3D viewport and camera path rendering (Tier C Worker).
  - `Task 3.1`: Programmatic motion graphics overlays (`hyperframes`).
  - `Task 3.2`: Multitrack video assembly & audio loudness mastering (`video-production-master`).
  - `Task 4.1`: Reviewer Agent QA audit.
  - `Task 4.2`: Human approval gate before publishing.

#### Stage 3: Select Agents
- Supervisor assigns specialized roles:
  - **Research Agent:** Information retrieval on geometry nodes.
  - **Scriptwriting Agent:** Creative direction and narrative pacing.
  - **Voice & Sound Agent:** Narration and audio Foley generation.
  - **3D Scene Agent:** Blender scene construction and procedural scripting.
  - **Motion Graphics Agent:** Lower-thirds, shortcut prompts, and title sequences.
  - **Assembly Agent:** Video timeline stitching and FFmpeg mastering.
  - **Reviewer Agent:** Independent artifact audit.
  - **Social Strategy Agent:** Post metadata and captioning.

#### Stage 4: Select Capabilities
- Binds toolsets from Capability Registry:
  - Research: `playwright-mcp` (sandboxed documentation search).
  - Scripting: LLM reasoning prompt template.
  - Voice: `voicestudio` MCP tools (`generate_speech`, `normalize_audio`).
  - Sound: `earshot` prompt engine for ambient sci-fi soundscapes.
  - 3D: `blendrelay-mcp` WebSocket RPC + `blender-production` validation scripts.
  - Motion Graphics: `hyperframes` JSON composition schema.
  - Video Assembly: `video-production-master` composition engine + hardware FFmpeg.
  - Social: `nategoldai/instagram-agent` post generator.

#### Stage 5: Assign Sandbox & Resource Quotas
- Tasks dispatched by tier:
  - Tasks 1.1–1.3: Tier A (Control Plane) / Tier B (Ephemeral Chromium).
  - Tasks 2.1 & 3.1: Tier B (Node/Python container, 2 CPU, 2 GB RAM).
  - Tasks 2.2, 2.3 & 3.2: Tier C (External GPU Worker with NVENC/Metal, 8 CPU, 16 GB RAM).

#### Stage 6: Execution Walkthrough

##### Step 1: Research & Scriptwriting
- The **Research Agent** verifies the exact Blender 4.3 node names (`Distribute Points on Faces`, `Instance on Points`, `Mesh to Curve`).
- The **Scriptwriting Agent** outputs a structured two-column script:
  ```json
  {
    "project": "futuristic_city_blender_tutorial",
    "timeline": [
      {
        "id": "scene_01",
        "timestamp_start": "00:00:00",
        "timestamp_end": "00:00:15",
        "visual_action": "Cinematic camera fly-through among glowing skyscrapers with volumetric neon fog.",
        "spoken_text": "In this tutorial, we will build an entire procedural futuristic city from scratch using Blender 4.3 Geometry Nodes.",
        "ui_overlay": "Blender 4.3 Tutorial: Procedural Sci-Fi City",
        "audio_sfx": "subtle_cinematic_whoosh.wav"
      },
      {
        "id": "scene_02",
        "timestamp_start": "00:00:15",
        "timestamp_end": "00:00:45",
        "visual_action": "Grid generation in Geometry Nodes editor, connecting plane to Distribute Points.",
        "spoken_text": "First, create a new grid mesh and add a Geometry Nodes modifier. We distribute points across the surface to define building plots.",
        "ui_overlay": "Shortcut: Shift + A > Mesh > Grid",
        "audio_sfx": "keyboard_click_soft.wav"
      }
    ]
  }
  ```
- Simultaneously, the script is adapted into a 45-second high-retention vertical Reel script with fast cuts (1.5s per scene change) and auto-caption styling.

##### Step 2: Voiceover & Sound Design
- **Voice Agent** calls `voicestudio:generate_speech` with a calm, articulate technical narrator voice. Each segment is saved as lossless 24-bit 48kHz WAV.
- **Sound Agent** utilizes `earshot` prompt patterns to generate audio textures:
  - `cinematic_whoosh`: "Low-frequency deep cinematic sub-bass transition whoosh with digital glitch edge."
  - `ambient_city_hum`: "Subtle continuous cyberpunk ambient hum, rain on glass, distant sirens, low synth drone."
- Audio levels are normalized according to broadcast standards: Dialogue at -14 LUFS, background music ducked to -24 LUFS during speech.

##### Step 3: Procedural 3D Scene Generation (Tier C Worker)
- **3D Scene Agent** crafts `generate_city.py` and dispatches it via `blendrelay-mcp` to the headless Blender instance on the Tier C worker:
  ```python
  import bpy
  import math

  # Clean existing scene
  bpy.ops.wm.read_factory_settings(use_empty=True)

  # Create procedural building base
  bpy.ops.mesh.primitive_grid_add(x_subdivisions=20, y_subdivisions=20, size=200)
  grid = bpy.context.active_object
  grid.name = "City_Ground"

  # Procedural skyscraper generator logic
  # Adds geometry node modifier with random scale extrusion and emissive materials
  # Sets up animated camera with Bezier follow-curve
  ```
- Headless Blender executes the script, sets active renderer to EEVEE-Next, renders the viewport camera sequence, and exports a 60fps ProRes intermediate video.

##### Step 4: Programmatic Motion Graphics
- **Motion Graphics Agent** utilizes `hyperframes` (Apache 2.0) to generate title overlays, dynamic shortcut callouts (e.g. `Shift + A`), and chapter transitions.
- Renders lightweight transparent WebM / PNG sequence layers matching the 16:9 and 9:16 aspect ratios.

##### Step 5: Multi-Track Timeline Assembly
- **Assembly Agent** (`video-production-master`) executes FFmpeg assembly:
  - Video Track 0: Blender 3D render clips.
  - Video Track 1: HyperFrames title cards and shortcut overlays (alpha composite).
  - Audio Track 0: Master voiceover dialogue.
  - Audio Track 1: SFX transitions (whooshes, clicks).
  - Audio Track 2: Background ambient music track with dynamic sidechain ducking.
- Generates:
  - `futuristic_city_tutorial_16x9.mp4` (1920x1080 @ 60fps, H.264 High Profile, AAC 320kbps).
  - `futuristic_city_reel_9x16.mp4` (1080x1920 @ 60fps, centered keyframe tracking, burnt-in animated captions).

#### Stage 7: Handle Failures & Fallbacks
- *Simulated Recovery:* If Tier C GPU worker reports VRAM exhaustion during rendering, the 3D Scene Agent intercepts the error, reduces viewport shadow map resolution from 4096 to 2048, and re-renders successfully without human intervention.

#### Stage 8: Human Approval Gate (n8n Integration)
- The workflow reaches the `CHECKPOINT_FINAL_REVIEW` gate.
- The Supervisor halts execution, generates a cryptographically signed approval payload (HMAC-SHA256), and triggers an n8n webhook.
- n8n dispatches an interactive notification to the user's Slack/Discord channel with:
  - Low-resolution streaming preview links of both videos.
  - Generated thumbnail candidates and YouTube description/tags.
  - Two buttons: `[Approve & Publish]` and `[Request Revisions]`.
- Execution remains suspended until the user clicks `Approve`.

#### Stage 9: Collect & Verify Results (Reviewer Agent)
- The **Reviewer Agent** runs automated quality checks:
  - Verifies audio synchronization across scene transitions.
  - Scans for black frame artifacts or clipping audio peaks (> -0.5 dBTP).
  - Validates that YouTube guidelines and Instagram reel specifications are met.

#### Stage 10: Deliver
- Publishes final MP4s to object storage.
- Archives execution logs, token costs, and render time telemetry.
- Dispatches completion webhook back to n8n for downstream archival and social distribution.

---

## 3. Workflow 2: Interactive 3D Web Application Deployment

### 3.1 Workflow Objective & Specifications
- **Prompt:** *"Take the futuristic 3D city scene created in Blender and convert it into a production-ready, interactive Three.js / React Three Fiber web application. The website must allow users to orbit, inspect buildings, click structures to view district telemetry, and achieve 60fps on modern mobile and desktop browsers."*
- **Target Deliverables:**
  - Optimized Draco-compressed 3D model asset (`futuristic_city.glb` < 15 MB).
  - Complete, modular React Three Fiber source code repository (`package.json`, Vite configuration, Tailwind CSS UI).
  - Automated Playwright end-to-end tests validating WebGL canvas rendering, frame rate, and UI interactions.

---

### 3.2 Execution Walkthrough

```
[Blender .blend Scene Asset]
              |
              v
[Step 1: 3D Scene Optimization & Draco GLTF Export]
 (Tier C Worker: Decimation, Texture Baking, KTX2/Draco)
              |
              v
     [futuristic_city.glb (<15MB)]
              |
              v
[Step 2: Frontend Agent - Three.js / R3F Code Generation]
 (Canvas, OrbitControls, Bloom Shaders, Instanced Meshes)
              |
              v
[Step 3: Interactive UI Overlay Implementation]
 (Tailwind HUD, Telemetry Cards, Camera Jump Coordinates)
              |
              v
[Step 4: Automated Testing with Playwright MCP]
 (Headless Chromium WebGL validation, 60fps bench, Raycast test)
              |
              v
[Step 5: Human Approval Gate & Production Build]
```

#### Step 1: 3D Asset Optimization & Draco glTF Export
- Executed on Tier C worker via automated Blender Python script:
  1. **Geometry Decimation:** Applies automated LOD (Level of Detail) decimation to background buildings while preserving silhouette edges.
  2. **Material Consolidation:** Bakes multiple procedural procedural shaders into consolidated 2K PBR texture atlases (BaseColor, Normal, Roughness/Metalness, Emissive).
  3. **Compression:** Exports via Blender `bpy.ops.export_scene.gltf()` with Draco mesh compression enabled (compression level 7) and KTX2 texture compression.
  4. **Output Verification:** The resulting `.glb` file size is verified to be 11.4 MB (well within the 15 MB budget).

#### Step 2: Three.js / React Three Fiber Code Generation
- The **Frontend Specialist Agent** generates the application architecture:
  ```
  web-3d-city/
  ├── index.html
  ├── package.json
  ├── vite.config.ts
  ├── src/
  │   ├── main.tsx
  │   ├── App.tsx
  │   ├── components/
  │   │   ├── CityCanvas.tsx        # WebGL Canvas & Render Pipeline
  │   │   ├── CityModel.tsx         # useGLTF loader with suspense & instancing
  │   │   ├── CameraController.tsx  # Smooth camera transition manager
  │   │   ├── PostProcessing.tsx    # Selective bloom & vignette shaders
  │   │   └── TelemetryOverlay.tsx  # Tailwind HUD for building data
  │   └── state/
  │       └── useCityStore.ts       # Zustand store for selected building & camera
  ```

##### Core Render Pipeline Implementation (`CityCanvas.tsx`):
```tsx
import React, { Suspense } from 'react';
import { Canvas } from '@react-three/fiber';
import { OrbitControls, Preload } from '@react-three/drei';
import { CityModel } from './CityModel';
import { PostProcessing } from './PostProcessing';

export const CityCanvas: React.FC = () => {
  return (
    <div className="w-screen h-screen bg-slate-950">
      <Canvas
        camera={{ position: [100, 80, 120], fov: 45 }}
        gl={{ antialias: false, powerPreference: 'high-performance' }}
        dpr={[1, 2]} // Dynamic pixel ratio scaling for mobile
      >
        <color attach="background" args={['#030712']} />
        <ambientLight intensity={0.2} />
        <directionalLight position={[50, 100, 50]} intensity={1.5} castShadow />
        
        <Suspense fallback={null}>
          <CityModel />
          <PostProcessing />
          <Preload all />
        </Suspense>

        <OrbitControls
          enableDamping
          dampingFactor={0.05}
          maxPolarAngle={Math.PI / 2.1} // Prevent looking below ground plane
          minDistance={20}
          maxDistance={300}
        />
      </Canvas>
    </div>
  );
};
```

#### Step 3: Interactive Raycasting & UI Telemetry Overlay
- The **Frontend Agent** implements raycasting interaction on the building meshes:
  - Hovering over a skyscraper highlights its emissive rim.
  - Clicking a building triggers a smooth camera fly-to transition using `@react-three/fiber` frame loops (`THREE.MathUtils.damp3`).
  - The clicked building ID updates the Zustand state store, displaying a sleek cyberpunk telemetry card showing:
    - District Name (e.g., "District 7: Quantum Grid")
    - Power Consumption & Grid Stability Metrics
    - Procedural Wireframe Thumbnail

#### Step 4: Automated Testing with Playwright MCP
- The **Reviewer Agent** uses `playwright-mcp` in Tier B (sandboxed Chromium container) to execute an automated test suite:
  1. **Canvas Initialization:** Confirms that `<canvas>` element exists and acquires a valid `webgl2` context without shader compilation errors.
  2. **Frame Rate Benchmark:** Measures `requestAnimationFrame` delta times over 500 frames, ensuring average framerate $\ge 58\text{ fps}$.
  3. **Interaction Simulation:** Simulates mouse clicks at specific canvas pixel coordinates to verify that the telemetry drawer opens and displays expected text.
  4. **Responsive Layout Check:** Renders viewport at 375x812 (iPhone 13 viewport) and verifies that touch events work without horizontal overflow.

#### Step 5: Production Build & Delivery Gate
- Vite executes static bundling (`npm run build`), generating minified assets.
- An interactive live preview URL is staged.
- The human approval gate is notified via n8n. Upon approval, the application bundle is ready for deployment to Cloudflare Pages or Netlify.

