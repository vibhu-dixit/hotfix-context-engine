"""
ingestion/supermemory_client.py

Async wrapper around a Supermemory server (local or hosted).

Environment variables
---------------------
SUPERMEMORY_BASE_URL=http://localhost:6767
SUPERMEMORY_API_KEY=<local api key>

Optional:
SUPERMEMORY_TIMEOUT=30
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

logger = logging.getLogger(__name__)

_BASE_URL = os.getenv("SUPERMEMORY_BASE_URL", "http://localhost:6767")
_TIMEOUT = int(os.getenv("SUPERMEMORY_TIMEOUT", "30"))


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {os.environ['SUPERMEMORY_API_KEY']}",
        "Content-Type": "application/json",
    }


_retry = retry(
    reraise=True,
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type(
        (httpx.TransportError, httpx.TimeoutException)
    ),
)


@_retry
async def store_memory(
    content: str,
    container_tag: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Store a document."""

    MAX_CONTENT_CHARS = 50_000

    if len(content) > MAX_CONTENT_CHARS:
        content = (
            content[:MAX_CONTENT_CHARS]
            + "\n\n[document truncated]"
        )

    payload: dict[str, Any] = {
        "content": content,
        "containerTags": [container_tag],
    }

    if metadata:
        payload["metadata"] = metadata

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        timeout=_TIMEOUT,
    ) as client:
        response = await client.post(
            "/documents",
            headers=_headers(),
            json=payload,
        )

        if not response.is_success:
            logger.error(
                "Supermemory error %s: %s",
                response.status_code,
                response.text[:1000],
            )

        response.raise_for_status()

        result = response.json()

        logger.info(
            "Stored document id=%s",
            result.get("id"),
        )

        return result


@_retry
async def search_memories(
    query: str,
    container_tag: str,
    top_k: int = 5,
) -> list[dict[str, Any]]:
    """Semantic search."""

    payload = {
        "q": query,
        "containerTag": container_tag,
        "searchMode": "hybrid",
        "limit": top_k,
    }

    async with httpx.AsyncClient(
        base_url=_BASE_URL,
        timeout=_TIMEOUT,
    ) as client:
        response = await client.post(
            "/search",
            headers=_headers(),
            json=payload,
        )

        if not response.is_success:
            logger.error(
                "Search failed %s: %s",
                response.status_code,
                response.text[:1000],
            )

        response.raise_for_status()

        data = response.json()

        results = data.get("results", [])

        logger.info(
            "Search returned %d results",
            len(results),
        )

        return results