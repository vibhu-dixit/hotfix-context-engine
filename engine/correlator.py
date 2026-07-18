"""
engine/correlator.py
────────────────────
Root-cause deduction module powered by Google Gemini.

Uses the current `google-genai` SDK (replaces deprecated `google-generativeai`).
Model: gemini-2.5-flash  (free tier via Google AI Studio)
"""

from __future__ import annotations

import asyncio
import logging
import os
import textwrap
from typing import Any

from google import genai
from google.genai import types
from tenacity import retry, stop_after_attempt, wait_exponential

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
#  Prompt templates
# ─────────────────────────────────────────────────────────────────────────────

_SYSTEM_PROMPT = textwrap.dedent("""\
    You are an expert software engineer specializing in production incident
    root-cause analysis. You will be given:
      1. A production crash report (error type, message, and file/line reference).
      2. A set of recent git commit fragments (diffs + developer intent) that
         were retrieved because they semantically relate to the crash location.

    Your task is to deduce the single most likely root cause: which recent code
    change introduced or triggered this error, and why.

    Rules:
    - Be concise. Your entire response must be 5 sentences or fewer.
    - Lead with the most probable root cause.
    - Reference the specific commit SHA (first 8 chars) and file if possible.
    - If no commit clearly caused the error, say so honestly.
    - Do not repeat the stack trace verbatim.
    - Output plain text only — no Markdown formatting.
""")

_USER_PROMPT_TEMPLATE = textwrap.dedent("""\
    ## Production Crash Report
    {error_summary}

    ## Recent Code Changes (from git history)
    {context_fragments}

    Based on the code changes above, what is the most likely root cause of this
    production error?
""")

_MAX_FRAGMENT_CHARS = 1_200
_MAX_TOTAL_CONTEXT_CHARS = 6_000


# ─────────────────────────────────────────────────────────────────────────────
#  Memory fragment formatter
# ─────────────────────────────────────────────────────────────────────────────

def _format_fragments(memories: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    total = 0

    for i, mem in enumerate(memories, start=1):
        raw_content: str = (
            mem.get("content")
            or mem.get("document", {}).get("content", "")
            or str(mem)
        )
        if len(raw_content) > _MAX_FRAGMENT_CHARS:
            raw_content = raw_content[:_MAX_FRAGMENT_CHARS] + "\n… [truncated]"

        chunk = f"--- Fragment {i} ---\n{raw_content}\n"
        total += len(chunk)
        if total > _MAX_TOTAL_CONTEXT_CHARS:
            parts.append("… [additional fragments omitted to stay within token budget]")
            break
        parts.append(chunk)

    return "\n".join(parts) if parts else "_No relevant git history found in workspace._"


# ─────────────────────────────────────────────────────────────────────────────
#  Retry decorator
# ─────────────────────────────────────────────────────────────────────────────

_retry = retry(
    reraise=True,
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=8),
)


# ─────────────────────────────────────────────────────────────────────────────
#  Public interface
# ─────────────────────────────────────────────────────────────────────────────

@_retry
async def deduce_root_cause(
    error_summary: str,
    memories: list[dict[str, Any]],
) -> str:
    """
    Ask Gemini to produce a root-cause hypothesis.

    Parameters
    ----------
    error_summary:
        Concise crash description built from the Sentry payload.
    memories:
        Ordered list of Supermemory results (most relevant first).

    Returns
    -------
    A plain-text root-cause brief (≤ 5 sentences).
    """
    context_text = _format_fragments(memories)
    max_tokens = int(os.environ.get("GEMINI_MAX_TOKENS", 512))
    model_name = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    api_key = os.environ.get("GEMINI_API_KEY", "")

    if not api_key:
        raise EnvironmentError("GEMINI_API_KEY is not set.")

    prompt = _USER_PROMPT_TEMPLATE.format(
        error_summary=error_summary,
        context_fragments=context_text,
    )

    logger.debug("Gemini prompt length: %d chars", len(prompt))

    # google-genai client is synchronous — run in thread pool to keep FastAPI async
    def _call() -> str:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=_SYSTEM_PROMPT,
                max_output_tokens=max_tokens,
                temperature=0.2,
            ),
        )
        return response.text.strip()

    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, _call)
    logger.info("Gemini deduction: %s", result[:120])
    return result
