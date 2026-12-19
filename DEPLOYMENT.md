# Deployment Guide

This app is containerized with Docker and ready to deploy on Render, Railway, Fly.io, or any container host.

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `GEMINI_API_KEY` | *(required)* | Server-side Google Gemini API key (never exposed to clients) |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Model ID passed to Gemini's OpenAI-compatible endpoint |
| `RATE_LIMIT_MAX` | `5` | Max free-tier prompts per IP per window |
| `RATE_LIMIT_WINDOW` | `3600` | Sliding rate-limit window in seconds (1 hour) |
| `GLOBAL_RATE_LIMIT_DAILY` | `200` | Global daily free-tier cap across all IPs |
| `RATE_LIMIT_DB_PATH` | `.rate_limits.db` | SQLite file persisting rate-limit counters across restarts |
| `TRUST_PROXY_HEADERS` | `false` | Set `true` behind Render/Railway/Fly.io so `X-Forwarded-For` is used safely |
| `WORKSPACE_MAX_AGE_SECONDS` | `86400` | Delete inactive `workspace/<session_id>/` folders after this many seconds (24 hours) |
| `WORKSPACE_CLEANUP_INTERVAL_SECONDS` | `3600` | How often the background cleanup job runs (1 hour) |
| `MAX_FILE_BYTES` | `524288` | Max size per generated file (512 KB) |
| `MAX_WORKSPACE_BYTES` | `10485760` | Max total size per workspace (10 MB) |
| `MAX_WORKSPACE_FILES` | `100` | Max number of files per workspace |
| `MAX_MESSAGES` | `40` | Max messages accepted per `/chat` request |
| `MAX_MESSAGE_CHARS` | `8000` | Max characters per single message |
| `MAX_TOTAL_PROMPT_CHARS` | `40000` | Max combined characters across all messages in a request |
| `APP_ORIGIN` | *(empty)* | Builder origin allowed to frame previews (e.g. `https://builder.example.com`) |
| `PREVIEW_BASE_URL` | *(empty)* | Separate subdomain base URL for previews (e.g. `https://preview.example.com`) |
| `PREVIEW_HOST` | *(empty)* | Hostname locked down to `/preview/*` and `/health` only (e.g. `preview.example.com`) |

## Separate Preview Subdomain (Recommended for Production)

Serving AI-generated HTML/JS from a separate subdomain prevents generated scripts from ever sharing an origin with the builder UI (`localStorage`, API endpoints, etc.):

1. Point two custom domains to your deployed service (both pointing to the same container, which reads the `Host` header):
   - Main builder: `builder.example.com`
   - Isolated previews: `preview.example.com`
2. Set these environment variables on your host:
   ```env
   APP_ORIGIN=https://builder.example.com
   PREVIEW_BASE_URL=https://preview.example.com
   PREVIEW_HOST=preview.example.com
   TRUST_PROXY_HEADERS=true
   ```
3. Behavior once enabled:
   - Requests to `preview.example.com` can **only** access `/preview/*` and `/health` (all other routes return `404`).
   - All `/preview/*` responses include `Content-Security-Policy: sandbox allow-scripts allow-forms allow-modals; frame-ancestors https://builder.example.com`, `X-Robots-Tag: noindex, nofollow, noarchive`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`.
   - The builder UI automatically loads both the `<iframe>` and **Open in new tab** links from `https://preview.example.com/preview/<session_id>/...`.
   - Locally (when left blank), previews still run safely inside `<iframe sandbox="allow-scripts allow-forms allow-modals">`.

> **Also recommended:** Configure a hard daily/monthly quota cap and budget alert in Google AI Studio for your server `GEMINI_API_KEY`.

## 1. Local Docker

```bash
docker build -t ai-website-builder .
docker run --rm -p 8000:8000 --env-file .env ai-website-builder
```

Open `http://127.0.0.1:8000`. The container includes a built-in health check at `GET /health`.

## 2. Render

1. Push this repo to GitHub.
2. In Render, choose **New → Blueprint** and select the repo (`render.yaml` is already configured).
3. Enter your `GEMINI_API_KEY` (and optional custom domain vars) when prompted and deploy.

## 3. Railway

1. Push this repo to GitHub.
2. In Railway, choose **New Project → Deploy from GitHub Repo** (Railway automatically detects `Dockerfile`).
3. Add `GEMINI_API_KEY` and `TRUST_PROXY_HEADERS=true` under **Variables**.
4. Railway injects `PORT` automatically; the container binds to `${PORT:-8000}`.

## 4. Fly.io

```bash
fly launch --copy-config --no-deploy
fly secrets set GEMINI_API_KEY=your_gemini_api_key_here
fly deploy
```
