import asyncio
import io
import json
import logging
import os
import sqlite3
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openai import RateLimitError
from pydantic import BaseModel

from agent import MODEL, run_agent_stream
from tools import (
    MAX_WORKSPACE_BYTES,
    WORKSPACE_DIR,
    _get_existing_session_dir,
    _safe_existing_path,
    _validate_session_id,
    cleanup_inactive_workspaces,
    count_active_workspaces,
    touch_session,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Workspace cleanup settings
CLEANUP_MAX_AGE_SECONDS = int(os.getenv("WORKSPACE_MAX_AGE_SECONDS", "86400"))  # 24 hours
CLEANUP_INTERVAL_SECONDS = int(os.getenv("WORKSPACE_CLEANUP_INTERVAL_SECONDS", "3600"))  # 1 hour

# Rate-limiting settings
RATE_LIMIT_MAX = int(os.getenv("RATE_LIMIT_MAX", "5"))
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", "3600"))  # 1 hour
GLOBAL_RATE_LIMIT_DAILY = int(os.getenv("GLOBAL_RATE_LIMIT_DAILY", "200"))
GLOBAL_RATE_LIMIT_WINDOW = 86400  # 24 hours
RATE_LIMIT_DB_PATH = Path(os.getenv("RATE_LIMIT_DB_PATH", ".rate_limits.db")).resolve()
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "false").lower() in {"1", "true", "yes"}

# Input / payload guardrails
MAX_MESSAGES = int(os.getenv("MAX_MESSAGES", "40"))
MAX_MESSAGE_CHARS = int(os.getenv("MAX_MESSAGE_CHARS", "8000"))
MAX_TOTAL_PROMPT_CHARS = int(os.getenv("MAX_TOTAL_PROMPT_CHARS", "40000"))
ALLOWED_ROLES = {"user", "assistant"}

# Separate preview subdomain configuration for production isolation
PREVIEW_BASE_URL = os.getenv("PREVIEW_BASE_URL", "").rstrip("/")
PREVIEW_HOST = os.getenv("PREVIEW_HOST", "").strip().lower()
APP_ORIGIN = os.getenv("APP_ORIGIN", "").strip()


class RateLimiter:
    """SQLite-backed sliding-window rate limiter (per-IP + global daily server-key cap)."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.db_path), timeout=5)

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    client_ip TEXT NOT NULL,
                    ts REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_ip_ts ON requests (client_ip, ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests (ts)")
            conn.commit()

    def _prune(self, conn: sqlite3.Connection, now: float) -> None:
        oldest_keep = now - max(RATE_LIMIT_WINDOW, GLOBAL_RATE_LIMIT_WINDOW)
        conn.execute("DELETE FROM requests WHERE ts < ?", (oldest_keep,))

    def get_status(self, client_ip: str) -> dict:
        now = time.time()
        ip_cutoff = now - RATE_LIMIT_WINDOW
        global_cutoff = now - GLOBAL_RATE_LIMIT_WINDOW

        with self._lock, self._connect() as conn:
            self._prune(conn, now)
            rows = conn.execute(
                "SELECT ts FROM requests WHERE client_ip = ? AND ts >= ? ORDER BY ts ASC",
                (client_ip, ip_cutoff),
            ).fetchall()
            global_used = conn.execute(
                "SELECT COUNT(*) FROM requests WHERE ts >= ?",
                (global_cutoff,),
            ).fetchone()[0]
            conn.commit()

        used = len(rows)
        remaining = max(0, RATE_LIMIT_MAX - used)
        reset_in = int(RATE_LIMIT_WINDOW - (now - rows[0][0])) if rows else 0
        global_remaining = max(0, GLOBAL_RATE_LIMIT_DAILY - global_used)

        return {
            "limit": RATE_LIMIT_MAX,
            "used": used,
            "remaining": remaining,
            "window_seconds": RATE_LIMIT_WINDOW,
            "reset_in_seconds": max(0, reset_in),
            "global_limit_daily": GLOBAL_RATE_LIMIT_DAILY,
            "global_remaining_daily": global_remaining,
            "model": MODEL,
            "preview_base_url": PREVIEW_BASE_URL,
        }

    def check_and_consume(self, client_ip: str) -> None:
        now = time.time()
        ip_cutoff = now - RATE_LIMIT_WINDOW
        global_cutoff = now - GLOBAL_RATE_LIMIT_WINDOW

        with self._lock, self._connect() as conn:
            self._prune(conn, now)
            ip_used = conn.execute(
                "SELECT COUNT(*) FROM requests WHERE client_ip = ? AND ts >= ?",
                (client_ip, ip_cutoff),
            ).fetchone()[0]
            if ip_used >= RATE_LIMIT_MAX:
                conn.commit()
                raise HTTPException(
                    status_code=429,
                    detail=f"Free limit reached ({RATE_LIMIT_MAX} prompts/hour). Add your own free Gemini API key to continue immediately.",
                )

            global_used = conn.execute(
                "SELECT COUNT(*) FROM requests WHERE ts >= ?",
                (global_cutoff,),
            ).fetchone()[0]
            if global_used >= GLOBAL_RATE_LIMIT_DAILY:
                conn.commit()
                raise HTTPException(
                    status_code=429,
                    detail="Server free-tier daily quota reached. Add your own free Gemini API key to continue immediately.",
                )

            conn.execute("INSERT INTO requests (client_ip, ts) VALUES (?, ?)", (client_ip, now))
            conn.commit()


rate_limiter = RateLimiter(RATE_LIMIT_DB_PATH)


def _extract_host(request: Request) -> str:
    raw = request.headers.get("host", "")
    return raw.split(":")[0].strip().lower()


def _preview_csp_header() -> str:
    ancestors = APP_ORIGIN if APP_ORIGIN else "'self'"
    return f"sandbox allow-scripts allow-forms allow-modals; frame-ancestors {ancestors}"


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
async def security_and_preview_middleware(request: Request, call_next):
    path = request.url.path
    host = _extract_host(request)

    # Strict host isolation: if PREVIEW_HOST is configured, block app/API routes on that subdomain
    if PREVIEW_HOST and host == PREVIEW_HOST:
        if not (path.startswith("/preview/") or path == "/health"):
            return JSONResponse(status_code=404, content={"detail": "Not found."})

    # Block dotfile access or traversal segments under /preview/
    if path.startswith("/preview/"):
        parts = [p for p in path.split("/") if p]
        if any(p.startswith(".") or p == ".." for p in parts[1:]):
            return JSONResponse(status_code=403, content={"detail": "Access denied."})
        if len(parts) >= 2:
            touch_session(parts[1])

    response = await call_next(request)

    if path.startswith("/preview/"):
        response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = _preview_csp_header()

    return response


app.mount("/preview", StaticFiles(directory=str(WORKSPACE_DIR), html=True), name="preview")


def get_client_ip(request: Request) -> str:
    if TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def validate_messages(messages: list[dict]) -> list[dict]:
    if not messages:
        raise HTTPException(status_code=400, detail="Messages list cannot be empty.")
    if len(messages) > MAX_MESSAGES:
        raise HTTPException(
            status_code=413,
            detail=f"Conversation too long (max {MAX_MESSAGES} messages). Start a new chat to continue.",
        )

    sanitized: list[dict] = []
    total_chars = 0

    for msg in messages:
        if not isinstance(msg, dict):
            raise HTTPException(status_code=400, detail="Each message must be an object.")
        role = msg.get("role")
        content = msg.get("content")
        if role not in ALLOWED_ROLES:
            raise HTTPException(status_code=400, detail="Invalid message role.")
        if not isinstance(content, str):
            raise HTTPException(status_code=400, detail="Message content must be a string.")
        if not content.strip():
            raise HTTPException(status_code=400, detail="Message content cannot be empty.")
        if len(content) > MAX_MESSAGE_CHARS:
            raise HTTPException(
                status_code=413,
                detail=f"Message too long (max {MAX_MESSAGE_CHARS} characters).",
            )
        total_chars += len(content)
        if total_chars > MAX_TOTAL_PROMPT_CHARS:
            raise HTTPException(
                status_code=413,
                detail=f"Total prompt payload too large (max {MAX_TOTAL_PROMPT_CHARS} characters). Start a new chat.",
            )
        sanitized.append({"role": role, "content": content})

    return sanitized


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
        "preview_base_url": PREVIEW_BASE_URL,
    }


@app.get("/quota")
def quota_status(request: Request):
    return rate_limiter.get_status(get_client_ip(request))


@app.post("/chat")
def chat(
    req: ChatRequest,
    request: Request,
    x_api_key: str | None = Header(default=None),
):
    sanitized_messages = validate_messages(req.messages)

    try:
        _validate_session_id(req.session_id)
        touch_session(req.session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid session ID.")

    custom_key = (x_api_key or "").strip() or None
    if not custom_key:
        rate_limiter.check_and_consume(get_client_ip(request))

    def event_generator():
        try:
            for event in run_agent_stream(
                messages=sanitized_messages,
                session_id=req.session_id,
                user_api_key=custom_key,
            ):
                yield f"data: {json.dumps(event)}\n\n"
        except RateLimitError as e:
            logger.warning("Gemini RateLimitError (byok=%s): %s", bool(custom_key), e)
            if custom_key:
                payload = {
                    "type": "error",
                    "code": "rate_limit_byok",
                    "text": "Your Gemini API key has reached Google's rate limit or quota. Please wait a moment and try again, or check your usage in Google AI Studio.",
                }
            else:
                payload = {
                    "type": "error",
                    "code": "rate_limit_server",
                    "text": "The server's free-tier limit has been reached for now. Please come back later, or add your own free Gemini API key to continue immediately.",
                }
            yield f"data: {json.dumps(payload)}\n\n"
        except Exception as e:
            detail = str(e)
            body = getattr(e, "body", None)
            if body:
                detail = f"{detail} — {body}"
            logger.exception("Agent stream error: %s", detail)
            yield f"data: {json.dumps({'type': 'error', 'text': detail})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/download/{session_id}")
def download_workspace(session_id: str):
    try:
        session_dir = _get_existing_session_dir(session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid session ID.")

    if session_dir is None:
        raise HTTPException(status_code=404, detail="No files to download yet.")

    touch_session(session_id)
    files = [p for p in session_dir.rglob("*") if p.is_file() and not p.is_symlink()]
    if not files:
        raise HTTPException(status_code=404, detail="No files to download yet.")

    total_size = sum(p.stat().st_size for p in files)
    if total_size > MAX_WORKSPACE_BYTES:
        raise HTTPException(status_code=413, detail="Workspace exceeds maximum downloadable size.")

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
        session_dir = _get_existing_session_dir(session_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid session ID.")

    if session_dir is None:
        return {"files": []}

    touch_session(session_id)
    files = sorted(
        str(p.relative_to(session_dir)).replace("\\", "/")
        for p in session_dir.rglob("*")
        if p.is_file() and not p.is_symlink()
    )
    return {"files": files}


@app.get("/file/{session_id}")
def get_file_content(session_id: str, path: str):
    try:
        target = _safe_existing_path(session_id, path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    if target is None or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found.")

    touch_session(session_id)
    return {"path": path, "content": target.read_text(encoding="utf-8", errors="replace")}
