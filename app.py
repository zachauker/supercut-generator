from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse
from pydantic import BaseModel
import subprocess, json, uuid, re, threading, mimetypes, asyncio
from pathlib import Path
from typing import Optional, List

app = FastAPI(title="Supercut Creator")

VIDEO_EXTENSIONS = {'.mp4', '.mkv', '.avi', '.mov', '.webm', '.m4v', '.flv', '.ts', '.wmv'}
OUTPUT_DIR = Path("/output")
OUTPUT_DIR.mkdir(exist_ok=True)
TEMP_DIR = Path("/tmp/supercut")
TEMP_DIR.mkdir(exist_ok=True)
VIDEOS_ROOT = Path("/videos")

jobs: dict = {}


# ─── Helpers ──────────────────────────────────────────────────────────────────

def get_video_duration(path: str) -> float:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_entries", "format=duration", path],
            capture_output=True, text=True, timeout=15
        )
        data = json.loads(result.stdout)
        return float(data.get("format", {}).get("duration", 0))
    except Exception:
        return 0


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index():
    with open("/app/templates/index.html") as f:
        return HTMLResponse(f.read())


@app.get("/api/files")
async def list_files(folder: str):
    requested = Path(folder).resolve()
    try:
        requested.relative_to(VIDEOS_ROOT.resolve())
    except ValueError:
        raise HTTPException(status_code=403, detail="Path is outside /videos")

    if not requested.exists() or not requested.is_dir():
        raise HTTPException(status_code=404, detail=f"Directory not found: {folder}")

    files = sorted(
        [f for f in requested.iterdir() if f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS],
        key=lambda f: f.name
    )

    durations = await asyncio.gather(
        *[asyncio.to_thread(get_video_duration, str(f)) for f in files]
    )

    results = [
        {"name": f.name, "path": str(f), "duration": d}
        for f, d in zip(files, durations)
    ]

    return {"files": results, "count": len(results)}



@app.get("/api/dirs")
async def list_dirs(path: str = "/videos"):
    requested = Path(path).resolve()
    # Prevent traversal outside /videos
    try:
        requested.relative_to(VIDEOS_ROOT.resolve())
    except ValueError:
        raise HTTPException(status_code=403, detail="Path is outside /videos")

    if not requested.exists() or not requested.is_dir():
        raise HTTPException(status_code=404, detail=f"Directory not found: {path}")

    dirs = sorted(
        [d.name for d in requested.iterdir() if d.is_dir() and not d.name.startswith('.')],
    )

    parent = str(requested.parent) if requested != VIDEOS_ROOT.resolve() else None

    return {"path": str(requested), "dirs": dirs, "parent": parent}


@app.get("/video")
async def stream_video(path: str, request: Request):
    """Range-aware video streaming so the HTML5 player can seek."""
    file_path = Path(path).resolve()
    try:
        file_path.relative_to(VIDEOS_ROOT.resolve())
    except ValueError:
        raise HTTPException(status_code=403, detail="Path is outside /videos")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    file_size = file_path.stat().st_size
    mime_type, _ = mimetypes.guess_type(str(file_path))
    if not mime_type or not mime_type.startswith("video"):
        mime_type = "video/mp4"

    range_header = request.headers.get("Range")

    if range_header:
        match = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if match:
            start = int(match.group(1))
            end = int(match.group(2)) if match.group(2) else file_size - 1
            end = min(end, file_size - 1)
            length = end - start + 1

            def gen():
                with open(file_path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                        yield chunk

            return StreamingResponse(
                gen(),
                status_code=206,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Accept-Ranges": "bytes",
                    "Content-Length": str(length),
                    "Content-Type": mime_type,
                }
            )

    return FileResponse(
        str(file_path),
        media_type=mime_type,
        headers={"Accept-Ranges": "bytes"}
    )


# ─── Processing ───────────────────────────────────────────────────────────────

class VideoTrim(BaseModel):
    path: str
    start: Optional[float] = None   # seconds from beginning to start keeping
    end: Optional[float] = None     # seconds from beginning to stop keeping


class ProcessRequest(BaseModel):
    videos: List[VideoTrim]
    output_name: str
    reencode: bool = False


@app.post("/api/process")
async def start_process(req: ProcessRequest):
    if not req.videos:
        raise HTTPException(400, "No videos provided")

    job_id = str(uuid.uuid4())
    jobs[job_id] = {"status": "starting", "message": "Initializing…", "progress": 0, "output": None}

    t = threading.Thread(
        target=run_ffmpeg_job,
        args=(job_id, req.videos, req.output_name, req.reencode),
        daemon=True
    )
    t.start()

    return {"job_id": job_id}


@app.get("/api/job/{job_id}")
async def get_job_status(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return job


def run_ffmpeg_job(job_id: str, videos: List[VideoTrim], output_name: str, reencode: bool = False):
    segments: List[Path] = []
    concat_file = TEMP_DIR / f"concat_{job_id}.txt"

    try:
        total = len(videos)

        for i, v in enumerate(videos):
            jobs[job_id] = {
                "status": "processing",
                "message": f"Cutting {i+1}/{total}: {Path(v.path).name}",
                "progress": int(i / total * 80),
                "output": None,
            }

            seg_path = TEMP_DIR / f"seg_{job_id}_{i:04d}.mp4"
            segments.append(seg_path)

            cmd = ["ffmpeg", "-y"]

            if reencode:
                # Frame-accurate: seek on output side (after -i), then encode
                cmd += ["-i", v.path]
                if v.start and v.start > 0:
                    cmd += ["-ss", str(v.start)]
                if v.end and v.end > 0:
                    duration = (v.end - v.start) if (v.start and v.start > 0) else v.end
                    cmd += ["-t", str(duration)]
                cmd += ["-c:v", "libx264", "-c:a", "aac", "-preset", "fast"]
            else:
                # Fast: keyframe-accurate, stream copy
                if v.start and v.start > 0:
                    cmd += ["-ss", str(v.start)]
                cmd += ["-i", v.path]
                if v.end and v.end > 0:
                    duration = (v.end - v.start) if (v.start and v.start > 0) else v.end
                    cmd += ["-t", str(duration)]
                cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]

            cmd += [str(seg_path)]

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if result.returncode != 0:
                jobs[job_id] = {
                    "status": "error",
                    "message": f"FFmpeg error on video {i+1}:\n{result.stderr[-800:]}",
                    "output": None,
                }
                return

        jobs[job_id]["message"] = "Concatenating…"
        jobs[job_id]["progress"] = 85

        with open(concat_file, "w") as f:
            for seg in segments:
                f.write(f"file '{seg}'\n")

        if not any(output_name.endswith(ext) for ext in (".mp4", ".mkv", ".avi")):
            output_name += ".mp4"

        output_path = OUTPUT_DIR / output_name

        # Guard: prevent output_name from escaping /output
        try:
            output_path.resolve().relative_to(OUTPUT_DIR.resolve())
        except ValueError:
            jobs[job_id] = {"status": "error", "message": "Invalid output filename", "output": None}
            return

        cmd = [
            "ffmpeg", "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", str(concat_file),
            "-c", "copy",
            str(output_path),
        ]

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if result.returncode != 0:
            jobs[job_id] = {
                "status": "error",
                "message": f"Concat error:\n{result.stderr[-800:]}",
                "output": None,
            }
            return

        jobs[job_id] = {
            "status": "done",
            "message": f"Saved to {output_path}",
            "progress": 100,
            "output": str(output_path),
        }

    except Exception as e:
        jobs[job_id] = {"status": "error", "message": str(e), "output": None}

    finally:
        for seg in segments:
            try:
                seg.unlink()
            except Exception:
                pass
        try:
            concat_file.unlink()
        except Exception:
            pass
