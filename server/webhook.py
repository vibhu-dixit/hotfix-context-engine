"""
server/webhook.py
─────────────────
FastAPI webhook server — heart of the resolution pipeline.

Endpoints
---------
POST /webhook/sentry
    Receives Sentry error/issue alert payloads, validates the HMAC-SHA256
    signature, queries Supermemory for relevant git context, runs the Gemini
    root-cause deduction, and dispatches the brief to Slack/Discord.

GET  /health
    Lightweight liveness probe.

GET  /
    API info.

Running locally:
    uvicorn server.webhook:app --host 0.0.0.0 --port 8080 --reload

Exposing via ngrok (free):
    ngrok http 8080
    # Copy the HTTPS forwarding URL → paste into Sentry Webhook URL field
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

# ── Load .env early so sub-modules see env vars ───────────────────────────────
from pathlib import Path
for _env_path in [Path(__file__).parent.parent / ".env", Path.cwd() / ".env"]:
    if _env_path.exists():
        load_dotenv(_env_path)
        break

from server.models import SentryWebhookPayload
from ingestion.supermemory_client import search_memories
from engine.correlator import deduce_root_cause
from notifier.dispatcher import ContextBrief, dispatch

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("server.webhook")


# ─────────────────────────────────────────────────────────────────────────────
#  Application lifecycle
# ─────────────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(
        "🚀 Hot Fix Context Engine starting on %s:%s",
        os.environ.get("SERVER_HOST", "0.0.0.0"),
        os.environ.get("SERVER_PORT", "8080"),
    )
    yield
    logger.info("🛑 Hot Fix Context Engine shutting down.")


app = FastAPI(
    title="Hot Fix Context Engine",
    description=(
        "Bridges Sentry crash telemetry to git commit history via Supermemory. "
        "Generates AI-powered root-cause briefs with Gemini and delivers them to Slack/Discord."
    ),
    version="1.0.0",
    lifespan=lifespan,
)


# ─────────────────────────────────────────────────────────────────────────────
#  Sentry signature validation
# ─────────────────────────────────────────────────────────────────────────────

def _verify_sentry_signature(secret: str, body: bytes, sentry_signature: str) -> bool:
    """
    Validate the Sentry-Hook-Signature header.

    Sentry signs POST bodies with HMAC-SHA256 using the shared secret
    configured under Project → Settings → Integrations → Webhooks.

    Header format:  sha256=<hex_digest>
    """
    if not secret:
        # Secret not configured — skip validation (dev mode)
        logger.warning("SENTRY_WEBHOOK_SECRET not set — skipping signature validation!")
        return True

    if not sentry_signature:
        return False

    algorithm, _, provided_digest = sentry_signature.partition("=")
    if algorithm != "sha256":
        return False

    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, provided_digest)


# ─────────────────────────────────────────────────────────────────────────────
#  Routes
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/", tags=["meta"])
async def root():
    return {
        "service": "Hot Fix Context Engine",
        "version": "1.0.0",
        "endpoints": {
            "sentry_webhook": "POST /webhook/sentry",
            "health": "GET /health",
        },
    }


@app.get("/health", tags=["meta"])
async def health():
    return {"status": "ok", "timestamp": time.time()}


@app.post("/webhook/sentry", tags=["webhook"])
async def sentry_webhook(request: Request) -> JSONResponse:
    """
    Main Sentry webhook endpoint.

    Pipeline:
      1. Read & validate raw body against HMAC-SHA256 signature.
      2. Parse the Sentry payload into typed models.
      3. Build a natural-language query from the crash details.
      4. Query Supermemory for semantically related git context.
      5. Ask Gemini to deduce the root cause.
      6. Dispatch the brief to Slack / Discord.
      7. Return a 200 with a summary (Sentry requires a 2xx response or it retries).
    """
    raw_body = await request.body()

    # ── 1. Signature validation ───────────────────────────────────────────────
    sentry_sig = request.headers.get("Sentry-Hook-Signature", "")
    secret = os.environ.get("SENTRY_WEBHOOK_SECRET", "")

    if not _verify_sentry_signature(secret, raw_body, sentry_sig):
        logger.warning("Invalid Sentry signature — request rejected.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature.",
        )

    # ── 2. Parse payload ──────────────────────────────────────────────────────
    try:
        import json
        raw_dict: dict[str, Any] = json.loads(raw_body)
        payload = SentryWebhookPayload(**raw_dict)
    except Exception as exc:
        logger.error("Failed to parse Sentry payload: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Payload parse error: {exc}",
        )

    error_summary = payload.error_summary()
    query = payload.crash_context_query()

    logger.info("Received crash: %s", error_summary)

    # ── 3 & 4. Supermemory search ─────────────────────────────────────────────
    container_tag = os.environ.get("SUPERMEMORY_CONTAINER_TAG", "hotfix-context-engine")
    top_k = int(os.environ.get("SUPERMEMORY_TOP_K", 5))

    try:
        memories = await search_memories(query=query, container_tag=container_tag, top_k=top_k)
    except Exception as exc:
        logger.error("Supermemory search failed: %s", exc)
        memories = []  # Degrade gracefully — still attempt Gemini with empty context

    logger.info("Supermemory returned %d result(s)", len(memories))

    # ── 5. Gemini root-cause deduction ────────────────────────────────────────
    try:
        root_cause = await deduce_root_cause(error_summary=error_summary, memories=memories)
    except Exception as exc:
        logger.error("Gemini deduction failed: %s", exc)
        root_cause = (
            "AI analysis unavailable — check GEMINI_API_KEY and quota. "
            f"Raw error: {exc}"
        )

    # ── 6. Dispatch to chat ───────────────────────────────────────────────────
    event = payload.get_event()
    issue = payload.get_issue()

    brief = ContextBrief(
        error_summary=error_summary,
        root_cause=root_cause,
        sentry_url=issue.permalink if issue else None,
        environment=event.environment if event else None,
        release=event.release if event else None,
    )

    try:
        notify_results = await dispatch(brief)
    except Exception as exc:
        logger.error("Notification dispatch failed: %s", exc)
        notify_results = {}

    # ── 7. Respond to Sentry ──────────────────────────────────────────────────
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "status": "processed",
            "error_summary": error_summary,
            "root_cause": root_cause,
            "supermemory_results": len(memories),
            "notifications": notify_results,
        },
    )
