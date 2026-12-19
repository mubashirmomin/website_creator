import logging
import os
import re
import shutil
import time
from pathlib import Path

logger = logging.getLogger(__name__)

WORKSPACE_DIR = Path("workspace").resolve()
WORKSPACE_DIR.mkdir(exist_ok=True)

MAX_FILE_BYTES = int(os.getenv("MAX_FILE_BYTES", str(512 * 1024)))  # 512 KB
MAX_WORKSPACE_BYTES = int(os.getenv("MAX_WORKSPACE_BYTES", str(10 * 1024 * 1024)))  # 10 MB
MAX_WORKSPACE_FILES = int(os.getenv("MAX_WORKSPACE_FILES", "100"))


def _validate_session_id(session_id: str) -> Path:
    """Validate session_id and return its resolved path without creating it."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", session_id):
        raise ValueError("Invalid session ID.")
    session_dir = (WORKSPACE_DIR / session_id).resolve()
    if not session_dir.is_relative_to(WORKSPACE_DIR) or session_dir == WORKSPACE_DIR:
        raise ValueError("Access denied.")
    return session_dir


def _get_existing_session_dir(session_id: str) -> Path | None:
    """Validate session_id and return workspace/<session_id> only if it exists."""
    session_dir = _validate_session_id(session_id)
    if session_dir.is_dir():
        return session_dir
    return None


def _get_session_dir(session_id: str) -> Path:
    """Ensure session_id is safe and return workspace/<session_id>, creating it if needed."""
    session_dir = _validate_session_id(session_id)
    session_dir.mkdir(parents=True, exist_ok=True)
    return session_dir


def touch_session(session_id: str) -> None:
    """Update an existing session directory's modification time to mark it active."""
    try:
        session_dir = _get_existing_session_dir(session_id)
        if session_dir is not None:
            os.utime(session_dir, None)
    except Exception:
        pass


def _get_last_activity(directory: Path) -> float:
    """Return the most recent modification timestamp across a directory and its contents."""
    try:
        latest = directory.stat().st_mtime
    except OSError:
        return 0.0

    for item in directory.rglob("*"):
        try:
            mtime = item.stat().st_mtime
            if mtime > latest:
                latest = mtime
        except OSError:
            continue
    return latest


def cleanup_inactive_workspaces(max_age_seconds: int = 86400) -> int:
    """Delete workspace/<session_id>/ folders inactive longer than max_age_seconds.

    Returns the number of deleted directories.
    """
    if not WORKSPACE_DIR.exists():
        return 0

    now = time.time()
    deleted = 0

    for entry in WORKSPACE_DIR.iterdir():
        if not entry.is_dir():
            continue
        # Safety check: only delete valid session directories strictly inside WORKSPACE_DIR
        if not re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", entry.name):
            continue
        resolved = entry.resolve()
        if not resolved.is_relative_to(WORKSPACE_DIR) or resolved == WORKSPACE_DIR:
            continue

        last_active = _get_last_activity(resolved)
        if now - last_active >= max_age_seconds:
            try:
                shutil.rmtree(resolved)
                deleted += 1
                logger.info("Cleaned up inactive workspace: %s", entry.name)
            except OSError as exc:
                logger.warning("Failed to delete workspace %s: %s", entry.name, exc)

    return deleted


def count_active_workspaces() -> int:
    """Count existing workspace subdirectories."""
    if not WORKSPACE_DIR.exists():
        return 0
    return sum(1 for entry in WORKSPACE_DIR.iterdir() if entry.is_dir())


def _safe_path(session_id: str, relative_path: str) -> Path:
    """Resolve a path and ensure it stays inside the user's session folder."""
    session_dir = _get_session_dir(session_id)
    if not relative_path or "\x00" in relative_path:
        raise ValueError("Invalid path.")
    candidate = session_dir / relative_path
    if candidate.is_symlink():
        raise ValueError("Access denied: Symlinks are not allowed.")
    target = candidate.resolve()
    if not target.is_relative_to(session_dir):
        raise ValueError("Access denied: Path escapes your workspace.")
    return target


def _safe_existing_path(session_id: str, relative_path: str) -> Path | None:
    """Resolve a path inside an existing session folder without creating the folder."""
    session_dir = _get_existing_session_dir(session_id)
    if session_dir is None:
        return None
    if not relative_path or "\x00" in relative_path:
        raise ValueError("Invalid path.")
    candidate = session_dir / relative_path
    if candidate.is_symlink():
        raise ValueError("Access denied: Symlinks are not allowed.")
    target = candidate.resolve()
    if not target.is_relative_to(session_dir):
        raise ValueError("Access denied: Path escapes your workspace.")
    return target


def _workspace_usage(session_dir: Path) -> tuple[int, int]:
    """Return (file_count, total_bytes) for regular non-symlink files."""
    count = 0
    total = 0
    for item in session_dir.rglob("*"):
        if item.is_symlink() or not item.is_file():
            continue
        try:
            total += item.stat().st_size
            count += 1
        except OSError:
            continue
    return count, total


def create_directory(session_id: str, path: str) -> str:
    try:
        target = _safe_path(session_id, path)
        target.mkdir(parents=True, exist_ok=True)
        return f"Directory created: {path}"
    except Exception as e:
        return f"Error creating directory: {e}"


def write_file(session_id: str, path: str, content: str) -> str:
    try:
        session_dir = _get_session_dir(session_id)
        target = _safe_path(session_id, path)
        if target == session_dir:
            return "Error writing file: Path must point to a file."

        encoded_size = len(content.encode("utf-8"))
        if encoded_size > MAX_FILE_BYTES:
            return f"Error writing file: Exceeds max file size ({MAX_FILE_BYTES // 1024} KB)."

        file_count, total_bytes = _workspace_usage(session_dir)
        is_overwrite = target.exists() and target.is_file()
        old_size = target.stat().st_size if is_overwrite else 0

        if not is_overwrite and file_count >= MAX_WORKSPACE_FILES:
            return f"Error writing file: Workspace file limit reached ({MAX_WORKSPACE_FILES} files)."
        if (total_bytes - old_size + encoded_size) > MAX_WORKSPACE_BYTES:
            return f"Error writing file: Workspace size limit reached ({MAX_WORKSPACE_BYTES // (1024 * 1024)} MB)."

        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"File written successfully: {path}"
    except Exception as e:
        return f"Error writing file: {e}"


def list_files(session_id: str, path: str = "") -> str:
    try:
        session_dir = _get_existing_session_dir(session_id)
        if session_dir is None:
            return "Directory is empty."
        target = _safe_existing_path(session_id, path) if path else session_dir
        if target is None or not target.exists():
            return "Path does not exist."
        items = [
            str(p.relative_to(session_dir)).replace("\\", "/")
            for p in target.rglob("*")
            if not p.is_symlink()
        ]
        return "\n".join(sorted(items)) if items else "Directory is empty."
    except Exception as e:
        return f"Error listing files: {e}"


def read_file(session_id: str, path: str) -> str:
    try:
        target = _safe_existing_path(session_id, path)
        if target is None or not target.exists() or not target.is_file():
            return f"File not found: {path}"
        return target.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return f"Error reading file: {e}"


TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "create_directory",
            "description": "Create a new directory inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative folder path, e.g. 'cafe'"}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read the full contents of an existing file inside the workspace before editing it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path, e.g. 'cafe/style.css'"}
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file with the given content inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path, e.g. 'cafe/index.html'"},
                    "content": {"type": "string", "description": "Complete text/code content of the file"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List all files and folders in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Optional subfolder path"}
                },
            },
        },
    },
]

AVAILABLE_TOOLS = {
    "create_directory": create_directory,
    "write_file": write_file,
    "list_files": list_files,
    "read_file": read_file,
}