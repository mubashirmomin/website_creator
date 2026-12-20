import logging
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

WORKSPACE_DIR = Path("workspace").resolve()
WORKSPACE_DIR.mkdir(exist_ok=True)
STAGING_ROOT = WORKSPACE_DIR / ".staging"

MAX_FILE_BYTES = int(os.getenv("MAX_FILE_BYTES", str(512 * 1024)))  # 512 KB
MAX_WORKSPACE_BYTES = int(os.getenv("MAX_WORKSPACE_BYTES", str(10 * 1024 * 1024)))  # 10 MB
MAX_WORKSPACE_FILES = int(os.getenv("MAX_WORKSPACE_FILES", "100"))
STAGING_MAX_AGE_SECONDS = int(os.getenv("STAGING_MAX_AGE_SECONDS", "3600"))  # 1 hour

_SESSION_LOCKS_GUARD = threading.Lock()
_SESSION_LOCKS: dict[str, threading.Lock] = {}


def _get_session_lock(session_id: str) -> threading.Lock:
    with _SESSION_LOCKS_GUARD:
        lock = _SESSION_LOCKS.get(session_id)
        if lock is None:
            lock = threading.Lock()
            _SESSION_LOCKS[session_id] = lock
        return lock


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
    """Delete inactive workspace/<session_id>/ folders and stale .staging entries.

    Returns the number of deleted directories.
    """
    if not WORKSPACE_DIR.exists():
        return 0

    now = time.time()
    deleted = 0

    for entry in WORKSPACE_DIR.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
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

    # Also reap abandoned staging directories left behind by hard crashes
    if STAGING_ROOT.is_dir():
        for staged in STAGING_ROOT.iterdir():
            if not staged.is_dir():
                continue
            try:
                last_active = _get_last_activity(staged.resolve())
                if now - last_active >= STAGING_MAX_AGE_SECONDS:
                    shutil.rmtree(staged, ignore_errors=True)
                    logger.info("Cleaned up stale staging dir: %s", staged.name)
            except OSError:
                continue

    return deleted


def count_active_workspaces() -> int:
    """Count existing user workspace subdirectories (excluding internal dot-dirs)."""
    if not WORKSPACE_DIR.exists():
        return 0
    return sum(
        1 for entry in WORKSPACE_DIR.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    )


def _safe_path_in_root(root_dir: Path, relative_path: str) -> Path:
    """Resolve relative_path and verify it stays strictly inside root_dir."""
    if not relative_path or "\x00" in relative_path:
        raise ValueError("Invalid path.")
    candidate = root_dir / relative_path
    if candidate.is_symlink():
        raise ValueError("Access denied: Symlinks are not allowed.")
    target = candidate.resolve()
    if not target.is_relative_to(root_dir):
        raise ValueError("Access denied: Path escapes your workspace.")
    return target


def _safe_path(session_id: str, relative_path: str) -> Path:
    """Resolve a path and ensure it stays inside the user's session folder."""
    return _safe_path_in_root(_get_session_dir(session_id), relative_path)


def _safe_existing_path(session_id: str, relative_path: str) -> Path | None:
    """Resolve a path inside an existing session folder without creating the folder."""
    session_dir = _get_existing_session_dir(session_id)
    if session_dir is None:
        return None
    return _safe_path_in_root(session_dir, relative_path)


def _workspace_usage(root_dir: Path) -> tuple[int, int]:
    """Return (file_count, total_bytes) for regular non-symlink files."""
    count = 0
    total = 0
    for item in root_dir.rglob("*"):
        if item.is_symlink() or not item.is_file():
            continue
        try:
            total += item.stat().st_size
            count += 1
        except OSError:
            continue
    return count, total


def _create_directory_in(root_dir: Path, path: str) -> str:
    try:
        target = _safe_path_in_root(root_dir, path)
        target.mkdir(parents=True, exist_ok=True)
        return f"Directory created: {path}"
    except Exception as e:
        return f"Error creating directory: {e}"


def _write_file_in(root_dir: Path, path: str, content: str) -> str:
    try:
        target = _safe_path_in_root(root_dir, path)
        if target == root_dir:
            return "Error writing file: Path must point to a file."

        encoded_size = len(content.encode("utf-8"))
        if encoded_size > MAX_FILE_BYTES:
            return f"Error writing file: Exceeds max file size ({MAX_FILE_BYTES // 1024} KB)."

        file_count, total_bytes = _workspace_usage(root_dir)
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


def _list_files_in(root_dir: Path, path: str = "") -> str:
    try:
        target = _safe_path_in_root(root_dir, path) if path else root_dir
        if not target.exists():
            return "Path does not exist."
        items = [
            str(p.relative_to(root_dir)).replace("\\", "/")
            for p in target.rglob("*")
            if not p.is_symlink()
        ]
        return "\n".join(sorted(items)) if items else "Directory is empty."
    except Exception as e:
        return f"Error listing files: {e}"


def _read_file_in(root_dir: Path, path: str) -> str:
    try:
        target = _safe_path_in_root(root_dir, path)
        if not target.exists() or not target.is_file():
            return f"File not found: {path}"
        return target.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return f"Error reading file: {e}"


def create_directory(session_id: str, path: str) -> str:
    return _create_directory_in(_get_session_dir(session_id), path)


def write_file(session_id: str, path: str, content: str) -> str:
    return _write_file_in(_get_session_dir(session_id), path, content)


def list_files(session_id: str, path: str = "") -> str:
    session_dir = _get_existing_session_dir(session_id)
    if session_dir is None:
        return "Directory is empty."
    return _list_files_in(session_dir, path)


def read_file(session_id: str, path: str) -> str:
    session_dir = _get_existing_session_dir(session_id)
    if session_dir is None:
        return f"File not found: {path}"
    return _read_file_in(session_dir, path)


class WorkspaceTransaction:
    """Copy-on-write staging transaction for multi-file agent turns.

    All tool reads/writes operate against an isolated staging directory inside
    workspace/.staging/. The live workspace/<session_id>/ is only swapped in
    when commit() is called after a clean turn completion. Any interruption,
    exception, or client disconnect automatically rolls back via __exit__().
    """

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.live_dir = _validate_session_id(session_id)
        self._lock = _get_session_lock(session_id)
        self.staging_dir: Path | None = None
        self.dirty = False
        self.change_count = 0
        self._committed = False

    def __enter__(self) -> "WorkspaceTransaction":
        STAGING_ROOT.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex[:12]
        self.staging_dir = (STAGING_ROOT / f"{self.session_id}_{token}").resolve()

        with self._lock:
            if self.live_dir.is_dir():
                shutil.copytree(
                    self.live_dir,
                    self.staging_dir,
                    symlinks=False,
                    ignore_dangling_symlinks=True,
                )
            else:
                self.staging_dir.mkdir(parents=True, exist_ok=True)

        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        if not self._committed:
            self.rollback()

    def execute_tool(self, fn_name: str, fn_args: dict) -> tuple[str, bool]:
        """Run a tool strictly inside the staging directory.

        Returns (result_message, did_mutate_successfully).
        """
        if self.staging_dir is None:
            return "Error: Transaction is not active.", False

        try:
            if fn_name == "create_directory":
                result = _create_directory_in(self.staging_dir, **fn_args)
                mutated = result.startswith("Directory created:")
            elif fn_name == "write_file":
                result = _write_file_in(self.staging_dir, **fn_args)
                mutated = result.startswith("File written successfully:")
            elif fn_name == "list_files":
                result = _list_files_in(self.staging_dir, **fn_args)
                mutated = False
            elif fn_name == "read_file":
                result = _read_file_in(self.staging_dir, **fn_args)
                mutated = False
            else:
                return f"Unknown tool: {fn_name}", False
        except TypeError as exc:
            return f"Invalid arguments for {fn_name}: {exc}", False

        if mutated:
            self.dirty = True
            self.change_count += 1
        return result, mutated

    def commit(self) -> bool:
        """Atomically swap the staged workspace into workspace/<session_id>/.

        Uses same-filesystem os.replace() with backup rollback if the second
        rename fails. Returns True if changes were committed.
        """
        if self._committed or self.staging_dir is None:
            return False
        if not self.dirty:
            self.rollback()
            self._committed = True
            return False

        backup_dir = (STAGING_ROOT / f"{self.session_id}_backup_{uuid.uuid4().hex[:8]}").resolve()

        with self._lock:
            had_live = self.live_dir.exists()
            try:
                if had_live:
                    os.replace(self.live_dir, backup_dir)
                os.replace(self.staging_dir, self.live_dir)
            except OSError:
                # Restore previous live workspace if swap failed partway through
                if had_live and backup_dir.exists() and not self.live_dir.exists():
                    try:
                        os.replace(backup_dir, self.live_dir)
                    except OSError:
                        pass
                raise
            else:
                if backup_dir.exists():
                    shutil.rmtree(backup_dir, ignore_errors=True)
                try:
                    os.utime(self.live_dir, None)
                except OSError:
                    pass
                self._committed = True
                return True

    def rollback(self) -> None:
        """Discard the staging directory, leaving the live workspace untouched."""
        if self.staging_dir is not None and self.staging_dir.exists():
            shutil.rmtree(self.staging_dir, ignore_errors=True)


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
