import asyncio
import io
import json
import logging
import os
import time
import zipfile
from collections import defaultdict
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from agent import MODEL, run_agent_stream
from tools import (
    WORKSPACE_DIR,
    _get_session_dir,
    _safe_path,
    cleanup_inactive_workspaces,
    count_active_workspaces,
    touch_session,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

CLEANUP_MAX_AGE_SECONDS = int(os.getenv("WORKSPACE_MAX_AGE_SECONDS", "86400"))  # 24 hours
CLEANUP_INTERVAL_SECONDS = int(os.getenv("WORKSPACE_CLEANUP_INTERVAL_SECONDS", "3600"))  # 1 hour

RATE_LIMIT_MAX = int(os.getenv("RATE_LIMIT_MAX", "5"))
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", "3600"))  # 1 hour
ip_requests: dict[str, list[float]] = defaultdict(list)


async def _workspace_cleanup_loop() -> None:
    """Periodically delete inactive workspace/<session_id>/ folders."""
    while True:
        try:
            removed = await asyncio.to_thread(
                cleanup_inactive_workspaces, CLEANUP_MAX_AGE_SECONDS
            )
            if removed:
                logger.info(
                    "Workspace cleanup removed %d inactive session(s) (max age %ds).",
                    removed,
                    CLEANUP_MAX_AGE_SECONDS,
                )
        except Exception as exc:
            logger.exception("Error during workspace cleanup: %s", exc)
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    cleanup_task = asyncio.create_task(_workspace_cleanup_loop())
    logger.info(
        "Started workspace cleanup job (max_age=%ds, interval=%ds).",
        CLEANUP_MAX_AGE_SECONDS,
        CLEANUP_INTERVAL_SECONDS,
    )
    try:
        yield
    finally:
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="AI Website Builder", lifespan=lifespan)


@app.middleware("http")
async def touch_preview_session(request: Request, call_next):
    if request.url.path.startswith("/preview/"):
        parts = request.url.path.split("/")
        if len(parts) >= 3 and parts[2]:
            touch_session(parts[2])
    return await call_next(request)


app.mount("/preview", StaticFiles(directory=str(WORKSPACE_DIR), html=True), name="preview")


def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def get_remaining_quota(client_ip: str) -> dict:
    now = time.time()
    recent = [t for t in ip_requests[client_ip] if now - t < RATE_LIMIT_WINDOW]
    ip_requests[client_ip] = recent
    remaining = max(0, RATE_LIMIT_MAX - len(recent))
    reset_in = int(RATE_LIMIT_WINDOW - (now - recent[0])) if recent else 0
    return {
        "limit": RATE_LIMIT_MAX,
        "used": len(recent),
        "remaining": remaining,
        "window_seconds": RATE_LIMIT_WINDOW,
        "reset_in_seconds": max(0, reset_in),
        "model": MODEL,
    }


def check_rate_limit(client_ip: str):
    now = time.time()
    recent = [t for t in ip_requests[client_ip] if now - t < RATE_LIMIT_WINDOW]
    if len(recent) >= RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=429,
            detail=f"Free limit reached ({RATE_LIMIT_MAX} prompts/hour). Add your own free Gemini API key to continue immediately.",
        )
    recent.append(now)
    ip_requests[client_ip] = recent


class ChatRequest(BaseModel):
    session_id: str
    messages: list[dict]


@app.get("/")
def serve_ui():
    return FileResponse("index.html")


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "model": MODEL,
        "active_sessions": count_active_workspaces(),
        "cleanup_max_age_hours": round(CLEANUP_MAX_AGE_SECONDS / 3600, 2),
        "cleanup_interval_minutes": round(CLEANUP_INTERVAL_SECONDS / 60, 2),
    }


@app.get("/quota")
def quota_status(request: Request):
    return get_remaining_quota(get_client_ip(request))


@app.post("/chat")
def chat(
    req: ChatRequest,
    request: Request,
    x_api_key: str | None = Header(default=None),
):
    try:
        _get_session_dir(req.session_id)
        touch_session(req.session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid session ID.")

    if not x_api_key:
        check_rate_limit(get_client_ip(request))

    def event_generator():
        try:
            for event in run_agent_stream(
                messages=req.messages,
                session_id=req.session_id,
                user_api_key=x_api_key,
            ):
                yield f"data: {json.dumps(event)}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'text': str(e)})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/download/{session_id}")
def download_workspace(session_id: str):
    try:
        session_dir = _get_session_dir(session_id)
        touch_session(session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid session ID.")

    files = [p for p in session_dir.rglob("*") if p.is_file()]
    if not files:
        raise HTTPException(status_code=404, detail="No files to download yet.")

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_path in files:
            zf.write(file_path, arcname=file_path.relative_to(session_dir))
    zip_buffer.seek(0)

    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=website.zip"},
    )


@app.get("/files/{session_id}")
def get_files(session_id: str):
    try:
        session_dir = _get_session_dir(session_id)
        touch_session(session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid session ID.")

    files = sorted(
        str(p.relative_to(session_dir)).replace("\\", "/")
        for p in session_dir.rglob("*")
        if p.is_file()
    )
    return {"files": files}


@app.get("/file/{session_id}")
def get_file_content(session_id: str, path: str):
    try:
        target = _safe_path(session_id, path)
        touch_session(session_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found.")

    return {"path": path, "content": target.read_text(encoding="utf-8", errors="replace")}