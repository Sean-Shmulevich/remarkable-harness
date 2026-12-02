# Diary Roadmap: Project Ports & Rich Visuals

This document captures the next architectural phase for the **Diary** app in this fork:
1. **One Main Orchestrator Chat + Per-Project Colour "Ports"** in the sidebar so multi-project work kicked off by voice stays calm and organised instead of flooding one stream.
2. **Real Images on the Page** (diagrams, screenshots, sketches, and pen redlines) alongside calligraphy strokes.

---

## 1. Main Chat + Per-Project Colour Ports

### Goal
When work is kicked off across several projects by voice, sessions finish turns with follow-up questions, design/plan choices, deploy go-aheads, or offers of next steps. Dumping all of those into one chat is overwhelming; hiding them makes you forget what is waiting.

The Diary splits **focus** from **memory**:
- **One Big Main Chat (`Main`):** Your calm primary page with the orchestrator (works in both `Scroll` and `Fade` modes). Routine session chatter and project-specific questions never interrupt or flood `Main`.
- **Per-Project Ports in the Sidebar:** Each active project gets its own **Port** in the sidebar, with its own distinct Gallery 3 e-paper colour and a small **waiting count badge** (`1`, `3`, …). A Port is a quiet little inbox where questions and decisions for that project wait until *you* open it.
- **One Unified Orchestrator History:** When you open a Port and write your answer by hand, the answer routes through the **same single orchestrator brain and unified history** (`orchestrator-session.json` + `backlog.jsonl`), tagged with the project and item — so whether you speak by voice later or write in `Main`, the orchestrator already knows everything you decided in every Port.

### Architecture

```mermaid
flowchart LR
    VC["voice-connector MCP<br/>(sessions, asks, offers, deploy_go)"] --> D["diaryd.py<br/>Port Sync + Router"]
    PS["personal-system MCP<br/>(vault, calendar, reminders, chats)"] --> D
    D <-->|"tailscale nc :5910"| T["Tablet Diary App"]
    subgraph Tablet["Tablet Sidebar & Canvas"]
      M["Main Chat<br/>(Scroll or Fade)"]
      P1["Port: voice-connector (Blue) [2]"]
      P2["Port: personal-system (Green) [1]"]
      P3["Port: design-languages (Ochre) [0]"]
    end
    T --- Tablet
    D --> H["Unified Orchestrator Session<br/>+ Screenshot Backlog"]
```

### How Ports Work End-to-End

1. **Port Discovery & Colour Palette**
   - `diaryd.py` polls `voice-connector`'s open-items / session view (`list_sessions`) on connect and after turns (plus lightweight background refresh while connected).
   - Every project with active sessions or open items gets a Port entry with a deterministic colour from a Gallery-3-tuned 7-ink palette (cobalt blue, brick red, forest green, amber ochre, plum purple, deep teal, warm umber), overridable in `~/.config/rmdiary/ports.json`.
   - Note: passkey/Face-ID-bound security ceremonies (OS `sudo`, shell command approvals, raw tool-permission holds) remain on the phone approval page; Ports collect **conversational questions, option picks, plan/design reviews, deploy go-aheads, and unclaimed offers**.

2. **Sidebar Layout (`Q&A & Ports` Drawer)**
   - Top section: **`Main Orchestrator`** row + **Project Ports list**, sorted with non-zero waiting badges on top:
     - Colour swatch bar (`8px` wide in the project's ink colour) + project name + pill badge (`[2]` in inverted colour when items are waiting; muted `0` when clear).
   - Bottom section: **Recent Q&A History** (filterable to `All` or the currently open Port, with colour dot per project).

3. **Inside a Project Port**
   - Opening a Port tints the page's margin/header rule in **that project's colour** so you always know where you are at a glance.
   - Each waiting item renders as a concise card at the top (session name, harness badge if non-default, and the question/decision summary — rendered with `voice-connector`'s untrusted `session_output` framing so session text is treated strictly as data, never executable instructions).
   - **Answering by hand:** Write your answer or decision underneath (e.g., *"Go with option 2 and merge"*, *"Park this for weekend"*, or a quick sketch) and pause:
     - Works with both **`Scroll`** (keeps a per-project ruled thread) and **`Fade`** (your handwritten answer dissolves, the orchestrator writes a brief confirmation or the next waiting question in that Port, and decrements the badge).

4. **Flowing Back Into One Big History**
   - Every Port turn is sent through the **single shared `OrchestratorMind` session** with structured context (`port_project`, `session_name`, `item_id` / `request_id` / `offer_key`).
   - The orchestrator executes the matching `voice-connector` tool (`answer_question`, `send_message`, `log_note`, `list_sessions` with `dropped`, etc.), writes its confirmation back to the Port, marks the Port item resolved, and appends the turn + `954 × 1696` page screenshot to the unified `backlog.jsonl` (tagged with `"port": "<project>"`).

---

## 2. Showing Real Images on the Page (Options & Effort)

Today, Diary renders text via Hershey `.jhf` stroke fonts (`ASCII 32..126`) and simple line drawings via `<svg>` polylines (`ink.svg_to_strokes`). However, the tablet's AppLoad `qtfb` surface (`/dev/shm/qtfb_*`) is already a full **`954 × 1696` 16-bit `RGB565` framebuffer** driving a Gallery 3 colour e-paper panel.

Below are the four concrete options for bringing real diagrams, screenshots, and sketches onto Diary pages:

| Option | Best For | Effort | How It Works & Tradeoffs |
|---|---|---|---|
| **1. Dithered `RGB565` Raster Cards over `tailscale nc`** | **Screenshots, UI mockups, photos, charts, rendered Mermaid/Typst/HTML** | **Small** *(~0.5 day)* | Mac decodes/resizes any PNG/JPEG/rendered diagram to page width (`~800px`), applies Gallery-3-tuned Atkinson/Floyd–Steinberg colour dithering, and sends `zlib`-compressed `RGB565` bytes in the reply JSON (`images: [{x, y, w, h, data}]`). Tablet blits straight to `qtfb` and fires one `request_full_refresh()`. Images store as sidecar `.rgb565.z` files next to `pages.json` so scrolling stays instant. |
| **2. Upgraded SVG + `<text>` + Mermaid-to-Strokes** | **Architecture diagrams, flowcharts, state machines, labeled technical sketches** | **Small–Medium** *(~1 day)* | Extend `ink.svg_to_strokes` on the Mac to support `<text>` (laid out with Hershey glyphs at SVG coordinates), `transform` (`translate`/`scale`/`rotate`), arrowheads (`<marker>`), and dashed lines, plus optional CLI rendering of Mermaid / Graphviz -> SVG -> strokes. Draws live with the animated pen, uses tiny JSON storage, and never needs a full-screen colour flash — but cannot show photos or UI screenshots. |
| **3. Edge + Cross-Hatch Plotter Conversion** | **Turning photos/objects into "hand-drawn" ink illustrations** | **Medium** *(~1–2 days)* | Convert raster images on the Mac into Canny/DoG contour polylines + luminance hatching strokes so the quill physically sketches the image onto the paper. Matches the handwritten diary aesthetic, but loses small UI text in dense screenshots. |
| **4. Hybrid (Option 1 + Option 2) + Pen Redline Round-Trip** *(Recommended)* | **Full workflow: crisp vector diagrams + real UI screenshots you can mark up with the pen** | **Medium** *(~1.5–2 days)* | Combine **Option 2** (live-drawn labeled vector diagrams) with **Option 1** (dithered `RGB565` raster cards + tap-to-zoom full-screen loupe). Because user pen strokes share the same coordinate space, circling or writing notes *on top of* a screenshot lets `diaryd.py` composite your redline markup onto the PNG and hand it straight to the orchestrator / project session. |

### Key Gallery 3 E-Ink Implementation Notes (for Option 1 / Option 4)
- **Refresh mode coordination:** Diary keeps `REFRESH_MODE_UFAST` active while the pen is moving so handwriting stays zero-latency. `UFAST` quantizes intermediate greys/colours harshly, so whenever a raster image card lands (or finishes scrolling into view), the tablet calls `client.request_full_refresh()` once — the same pattern already used for colour SVG strokes.
- **Storage hygiene on tablet:** Keep `pages.json` lightweight by storing raster payloads in `/home/root/.local/share/diary/images/<sha12>.bin` (capped LRU on the tablet, while the Mac backlog keeps every full-resolution PNG permanently).
