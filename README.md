# AI Website Builder

A full-stack web application that lets users build, edit, preview, inspect, and download multi-file websites through a natural-language AI chat interface. Powered by FastAPI and Google's Gemini API (via OpenAI-compatible tool calling), the app streams live responses and tool executions while isolating every user's generated files in a sandboxed workspace.

Live Demo - https://ai-website-builder-sdpa.onrender.com/

## Features

- **Modern Dark Glassmorphic UI:** Features a Welcome Dashboard with starter prompt cards, collapsible sidebar with searchable multi-session chat history, and a smooth Split-Screen Studio (with desktop/mobile preview toggles).
- **Autonomous File & Directory Creation:** The AI agent uses function calling (`create_directory`, `write_file`, `read_file`, `list_files`) to scaffold and iteratively edit HTML, CSS, and JavaScript projects.
- **Real-Time Streaming (SSE):** Streams live tool-execution logs and word-by-word AI responses to the browser using Server-Sent Events.
- **Sandboxed Live Preview:** Automatically loads newly generated `.html` files into a sandboxed `<iframe>` (`allow-scripts allow-forms allow-modals`), with optional separate-subdomain hosting in production.
- **Syntax-Highlighted Code Viewer:** Switch between Preview and Code tabs to browse generated files with type badges, line counts, Highlight.js syntax highlighting, and one-click copy.
- **One-Click ZIP Export:** Packages and downloads the user's entire generated workspace as `website.zip`.
- **Isolated User Workspaces:** Generates a unique `session_id` per browser (`localStorage`), locking all file operations strictly inside `workspace/<session_id>/` with path-traversal and symlink protection.
- **Persistent Chat History:** Saves multi-session chat history, titles, and tool execution logs in browser `localStorage` so sessions survive page refreshes.
- **Bring Your Own Key (BYOK) & Persistent Rate Limiting:** Visitors can use the server's free-tier Gemini API key (rate-limited via a SQLite-backed sliding window plus a global daily cap) or supply their own free Gemini API key in memory (`X-API-Key`) to bypass server limits.
- **Automatic Workspace Cleanup:** A background task deletes inactive `workspace/<session_id>/` directories after 24 hours (checked hourly).
- **Production-Ready Containerization:** Includes a non-root `Dockerfile` with a built-in `/health` check, plus configs for Render and Fly.io.

## Tech Stack

| Layer | Technology |
| --- | --- |
| Backend | Python 3, FastAPI, Uvicorn, SQLite (`sqlite3`) |
| LLM Integration | OpenAI Python SDK pointed at Google Gemini's OpenAI-compatible endpoint (`gemini-3.5-flash-lite`) |
| Frontend | Vanilla HTML5, CSS3, JavaScript (Fetch Streams, `localStorage`), Highlight.js |
| Configuration | `python-dotenv` (`.env`) |
| Deployment | Docker, Render (`render.yaml`), Fly.io (`fly.toml`), Railway |

## Project Structure

```text
website_creator/
├── .env.example        # Environment variable template (copy to .env)
├── .gitignore          # Excludes .env, .rate_limits.db*, venv/, and workspace/
├── .dockerignore       # Excludes secrets, caches, and generated files from image
├── Dockerfile          # Non-root production container with /health check
├── render.yaml         # Render deployment blueprint
├── fly.toml            # Fly.io deployment configuration
├── DEPLOYMENT.md       # Detailed cloud & subdomain deployment guide
├── requirements.txt    # Python dependencies
├── main.py             # FastAPI server, SSE streaming, rate limiting, guardrails
├── agent.py            # Streaming LLM agent loop and tool-call execution
├── tools.py            # Sandboxed filesystem tools, limits, and cleanup job
├── index.html          # Dashboard, Chat, Sandboxed Preview, and Code Viewer UI
└── workspace/          # Auto-created root for isolated <session_id>/ directories
```

## Setup & Installation

### Prerequisites

- Python 3.10+
- A free Gemini API key from [Google AI Studio](https://aistudio.google.com/)

### 1. Create a Virtual Environment & Install Dependencies

**Windows (PowerShell):**
```powershell
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
```

**macOS / Linux / WSL:**
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure Environment Variables

Copy `.env.example` to `.env` and add your Gemini API key:

```env
GEMINI_API_KEY=your_gemini_api_key_here
```

> `.env`, `.rate_limits.db*`, `venv/`, and `workspace/` are listed in `.gitignore` so secrets and generated files are never committed.

### 3. Run Locally

```bash
uvicorn main:app --reload
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

### 4. Run with Docker

```bash
docker build -t ai-website-builder .
docker run --rm -p 8000:8000 --env-file .env ai-website-builder
```

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `GEMINI_API_KEY` | *(required)* | Server-side Google Gemini API key (never exposed to clients) |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Model ID passed to Gemini's OpenAI-compatible endpoint |
| `RATE_LIMIT_MAX` | `5` | Max free-tier prompts per IP per window |
| `RATE_LIMIT_WINDOW` | `3600` | Sliding rate-limit window in seconds (1 hour) |
| `GLOBAL_RATE_LIMIT_DAILY` | `200` | Global daily free-tier cap across all IPs |
| `RATE_LIMIT_DB_PATH` | `.rate_limits.db` | SQLite database path for persistent rate-limit counters |
| `TRUST_PROXY_HEADERS` | `false` | Set `true` behind Render/Railway/Fly.io to trust `X-Forwarded-For` |
| `WORKSPACE_MAX_AGE_SECONDS` | `86400` | Delete inactive `workspace/<session_id>/` folders after 24 hours |
| `WORKSPACE_CLEANUP_INTERVAL_SECONDS` | `3600` | Background cleanup interval in seconds (1 hour) |
| `MAX_FILE_BYTES` | `524288` | Max size per generated file (512 KB) |
| `MAX_WORKSPACE_BYTES` | `10485760` | Max total size per workspace (10 MB) |
| `MAX_WORKSPACE_FILES` | `100` | Max number of files per workspace |
| `MAX_MESSAGES` | `40` | Max messages accepted per `/chat` request |
| `MAX_MESSAGE_CHARS` | `8000` | Max characters per single message |
| `MAX_TOTAL_PROMPT_CHARS` | `40000` | Max combined characters across all messages |
| `APP_ORIGIN` | *(empty)* | Builder origin allowed to frame previews in production |
| `PREVIEW_BASE_URL` | *(empty)* | Separate subdomain base URL for previews (e.g. `https://preview.example.com`) |
| `PREVIEW_HOST` | *(empty)* | Hostname restricted to `/preview/*` and `/health` only |

## API Reference

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/` | Serves the frontend UI (`index.html`). |
| `POST` | `/chat` | Accepts `{ session_id, messages }` and optional `X-API-Key` header. Returns an SSE stream (`log`, `token`, `preview`, `done`, `error`). |
| `GET` | `/preview/{session_id}/{path}` | Serves static generated files with sandbox and anti-indexing security headers. |
| `GET` | `/files/{session_id}` | Returns a JSON list of relative file paths (`{"files": []}` if none exist yet). |
| `GET` | `/file/{session_id}?path=...` | Returns raw text content of a file for the Code Viewer (`404` if missing). |
| `GET` | `/download/{session_id}` | Streams the workspace as a downloadable `website.zip` archive. |
| `GET` | `/quota` | Returns remaining free-tier quota (per-IP & global daily), active model, and preview base URL. |
| `GET` | `/health` | Returns server status, active workspace count, model, and cleanup TTL settings. |

## Security & Guardrails

- **Path Traversal & Symlink Protection:** Session IDs are validated via regex (`[a-zA-Z0-9_-]{8,64}`), paths are resolved with `Path.is_relative_to()`, symlinks and null bytes are rejected, and read endpoints never create empty directories.
- **Sandboxed Previews & Subdomain Isolation:** The preview `<iframe>` uses `sandbox="allow-scripts allow-forms allow-modals"` (omitting `allow-same-origin`). Preview responses include `Content-Security-Policy`, `X-Robots-Tag: noindex, nofollow, noarchive`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`. In production, set `PREVIEW_BASE_URL`, `PREVIEW_HOST`, and `APP_ORIGIN` to serve previews from an isolated subdomain.
- **API Key Isolation:** The server's `GEMINI_API_KEY` never leaves the backend. User-supplied keys (`X-API-Key`) are held in browser RAM for the current tab only and used in memory per request.
- **Payload & Disk Limits:** Enforces allowed message roles (`user`/`assistant`), max message count/length, max file size (512 KB), max file count (100), and max workspace size (10 MB).
- **Persistent Rate Limiting:** SQLite-backed sliding-window per-IP limit (5/hr) plus a global daily cap (200/day) for the server key. Requests supplying a custom `X-API-Key` bypass these limits.
- **Automatic Cleanup:** Inactive `workspace/<session_id>/` folders are removed after 24 hours; accessing a workspace refreshes its activity timestamp.

> **Note:** Browser chat history (`localStorage`) is stored client-side and persists independently of the server's 24-hour workspace file cleanup. For production deployments, also set a hard quota cap and budget alert in Google AI Studio.
