# Supercut Creator v2 — Design Spec

Date: 2026-06-20

## Overview

Add folder browsing, video reordering, re-encode mode, and general polish to the existing supercut-creator Docker app (FastAPI + vanilla JS + ffmpeg). Work is layered: bug fixes first, then features, then polish.

---

## Layer 1 — Bug Fixes

### 1.1 Blocking event loop in `/api/files`

`get_video_duration` calls `subprocess.run` (blocking) inside an `async` FastAPI endpoint. For large folders this freezes the server.

**Fix:** Wrap each `get_video_duration` call with `asyncio.to_thread(get_video_duration, str(f))` inside the list comprehension.

### 1.2 Poll loop never terminates on HTTP errors

In the frontend `pollJob`, if `/api/job/{id}` returns a non-200, `res.json()` can throw and the `catch` swallows it — the interval keeps running forever.

**Fix:** Check `res.ok` before calling `res.json()`. If not ok, stop polling and show an error.

---

## Layer 2 — Features

### 2.1 Folder Browser

**Goal:** Replace manual path typing with a drill-down tree anchored below the header path input.

**Backend — new endpoint:**
```
GET /api/dirs?path=/videos/SomeFolder
```
Returns immediate subdirectories of `path`, sorted alphabetically. Rejects paths that escape `/videos` (path traversal guard).

Response:
```json
{ "dirs": ["SubA", "SubB"], "path": "/videos/SomeFolder", "parent": "/videos" }
```

**Frontend:**
- Add a 📁 icon button to the right of the existing folder path `<input>`.
- Clicking it fetches `/api/dirs?path=<current input value>` and renders a floating dropdown anchored below the header row (absolute position, z-index above main content).
- Dropdown rows:
  - `▲ ..` row — navigates to `parent` path (re-fetches dirs, updates dropdown)
  - One row per subdirectory — single-click drills into it (re-fetches, updates dropdown + path input)
  - On hover each row shows a small `Load →` button — clicking it calls `loadFiles()` with that path and closes the dropdown
- Clicking outside the dropdown closes it (`document.addEventListener('click', ...)` with a guard).
- The path input stays in sync as the user drills: each drill updates the input value to the browsed path.

### 2.2 Video Reordering

**Goal:** Let the user change the order of videos before generating.

**Frontend only — no backend changes.**

Each video card gets:
- **▲ / ▼ buttons** in the card top-right — clicking swaps the card with its neighbor, re-renders.
- **HTML5 drag-and-drop** — `draggable="true"` on each `.vcard`, with `dragstart`, `dragover`, `drop` handlers.
  - `dragstart`: record `dragSrcIndex`.
  - `dragover`: `preventDefault()` to allow drop, add a visual highlight class to the target card.
  - `drop`: splice `dragSrcIndex` out of `videos`, insert at target index, call `render()`.
- The currently active video (in the player) tracks its video object by reference, not by index — so reordering doesn't affect the player state.

### 2.3 Re-encode Toggle

**Goal:** Frame-accurate cuts at the cost of speed.

**Backend — `ProcessRequest` change:**
```python
class ProcessRequest(BaseModel):
    videos: List[VideoTrim]
    output_name: str
    reencode: bool = False
```

In `run_ffmpeg_job`:
- **Fast mode** (`reencode=False`, current behavior): `-ss` before `-i`, `-c copy`, `-avoid_negative_ts make_zero`
- **Accurate mode** (`reencode=True`): `-ss` after `-i` (output-side seeking for frame accuracy), encode with `-c:v libx264 -c:a aac -preset fast`

The final concat step stays `-c copy` in both modes (segments are already properly encoded).

**Frontend:**
Two-state toggle button in the footer between the filename input and Generate button:

```
Output: [filename input] [⚡ Fast | 🎯 Accurate]  [Generate Supercut]
```

- Active mode is highlighted (accent color).
- JS boolean `reencodeMode = false` sent as `reencode` in the POST body.
- Tooltip on hover: "Fast: keyframe-accurate, very fast" / "Accurate: frame-perfect, slower (re-encodes)".

---

## Layer 3 — Polish

### 3.1 Loading state during file fetch
- Disable folder input + Load button while fetching.
- Show a spinner + "Loading videos…" placeholder in the list panel while the request is in flight.

### 3.2 Progress bar
- Thin bar above the footer (fixed height ~3px) that fills 0→100% driven by `job.progress` from the poll loop.
- Resets to 0 when a new job starts, disappears when done.

### 3.3 Job cancel (UI only)
- Small ✕ button in the status bar while a job is running.
- Clicking it stops the poll interval and re-enables Generate.
- Backend job continues to completion (daemon thread), but the UI unblocks. This is acceptable for a single-user local tool.

### 3.4 Error display improvement
- Status bar errors shown in red (already done).
- Long ffmpeg stderr truncated in the status bar but available on hover via `title` attribute.

---

## Files Changed

| File | Changes |
|------|---------|
| `app.py` | Fix async blocking; add `/api/dirs`; add `reencode` param to process endpoint |
| `templates/index.html` | Folder browser dropdown; reorder (drag + buttons); re-encode toggle; polish |

No new files. No changes to `Dockerfile`, `docker-compose.yml`, or `requirements.txt`.

---

## Out of Scope

- Authentication / multi-user
- Persisting trim state across page reloads
- Actual backend job cancellation (SIGTERM to ffmpeg subprocess)
- Download link for the output file in the UI
