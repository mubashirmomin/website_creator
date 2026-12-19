# Deployment Guide

This app is containerized with Docker and ready to deploy on Render, Railway, Fly.io, or any container host.

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `GEMINI_API_KEY` | *(required)* | Server-side Google Gemini API key (never exposed to clients) |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Model ID passed to Gemini's OpenAI-compatible endpoint |
| `RATE_LIMIT_MAX` | `5` | Max free-tier prompts per IP per window |
| `RATE_LIMIT_WINDOW` | `3600` | Sliding rate-limit window in seconds (1 hour) |
| `WORKSPACE_MAX_AGE_SECONDS` | `86400` | Delete inactive `workspace/<session_id>/` folders after this many seconds (24 hours) |
| `WORKSPACE_CLEANUP_INTERVAL_SECONDS` | `3600` | How often the background cleanup job runs (1 hour) |

## 1. Local Docker

```bash
docker build -t ai-website-builder .
docker run --rm -p 8000:8000 --env-file .env ai-website-builder
```

Open `http://127.0.0.1:8000`. The container includes a built-in health check at `GET /health`.

## 2. Render

1. Push this repo to GitHub.
2. In Render, choose **New → Blueprint** and select the repo (`render.yaml` is already configured).
3. Enter your `GEMINI_API_KEY` when prompted and deploy.

## 3. Railway

1. Push this repo to GitHub.
2. In Railway, choose **New Project → Deploy from GitHub Repo** (Railway automatically detects `Dockerfile`).
3. Add `GEMINI_API_KEY` under **Variables**.
4. Railway injects `PORT` automatically; the container binds to `${PORT:-8000}`.

## 4. Fly.io

```bash
fly launch --copy-config --no-deploy
fly secrets set GEMINI_API_KEY=your_gemini_api_key_here
fly deploy
```
