"""
server/models.py
────────────────
Pydantic models for parsing inbound Sentry webhook payloads.

Sentry sends an ``issue`` alert or ``error`` event webhook depending on the
notification rule configured.  This module covers both the compact
``issue`` alert format and the richer ``event`` format so the server can
handle either without extra configuration.

Reference: https://docs.sentry.io/product/integrations/integration-platform/webhooks/
"""

from __future__ import annotations

from typing import Any
from pydantic import BaseModel, Field


# ── Stack-frame model ─────────────────────────────────────────────────────────

class StackFrame(BaseModel):
    filename: str | None = None
    abs_path: str | None = None
    module: str | None = None
    function: str | None = None
    lineno: int | None = None
    colno: int | None = None
    context_line: str | None = None
    in_app: bool = False

    @property
    def location(self) -> str:
        """Human-readable file:line reference."""
        path = self.filename or self.abs_path or self.module or "<unknown>"
        line = f":{self.lineno}" if self.lineno else ""
        return f"{path}{line}"


# ── Exception value ────────────────────────────────────────────────────────────

class ExceptionValue(BaseModel):
    type: str | None = None
    value: str | None = None
    frames: list[StackFrame] = Field(default_factory=list)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "ExceptionValue":
        frames_raw = (
            raw.get("stacktrace", {}).get("frames", [])
            if raw.get("stacktrace")
            else []
        )
        return cls(
            type=raw.get("type"),
            value=raw.get("value"),
            frames=[StackFrame(**f) for f in frames_raw],
        )

    @property
    def in_app_frames(self) -> list[StackFrame]:
        """Return only application frames (filter out stdlib/vendor)."""
        in_app = [f for f in self.frames if f.in_app]
        return in_app if in_app else self.frames  # fall back if none flagged


# ── Sentry Issue (alert webhook) ──────────────────────────────────────────────

class SentryIssue(BaseModel):
    """
    Condensed issue object sent inside a Sentry webhook alert action.
    """
    id: str | None = None
    title: str | None = None
    culprit: str | None = None
    short_id: str | None = None
    level: str | None = None
    status: str | None = None
    permalink: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


# ── Sentry Event (full event webhook) ────────────────────────────────────────

class SentryEvent(BaseModel):
    """
    Full event payload from a Sentry webhook.  Only fields relevant to
    root-cause analysis are captured; everything else is stored in
    ``extra`` for optional downstream use.
    """
    event_id: str | None = None
    timestamp: float | str | None = None
    level: str | None = None
    logger: str | None = None
    platform: str | None = None
    release: str | None = None
    environment: str | None = None
    transaction: str | None = None
    message: str | None = None
    exception: list[ExceptionValue] = Field(default_factory=list)
    tags: list[list[str]] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "SentryEvent":
        exceptions_raw = (
            raw.get("exception", {}).get("values", [])
            if isinstance(raw.get("exception"), dict)
            else []
        )
        return cls(
            event_id=raw.get("event_id"),
            timestamp=raw.get("timestamp"),
            level=raw.get("level"),
            logger=raw.get("logger"),
            platform=raw.get("platform"),
            release=raw.get("release"),
            environment=raw.get("environment"),
            transaction=raw.get("transaction"),
            message=raw.get("message") or raw.get("logentry", {}).get("message"),
            exception=[ExceptionValue.from_raw(e) for e in exceptions_raw],
            tags=raw.get("tags", []),
            extra={k: v for k, v in raw.items() if k not in cls.model_fields},
        )


# ── Top-level webhook envelope ────────────────────────────────────────────────

class SentryWebhookPayload(BaseModel):
    """
    Envelope that Sentry POSTs to the webhook URL.

    Sentry wraps the payload differently depending on the trigger type:
      • Issue alert  → ``action``, ``data.issue``
      • Error event  → ``action``, ``data.event``
    """
    action: str | None = None
    installation: dict[str, Any] | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    actor: dict[str, Any] | None = None

    # ── Convenience extractors ────────────────────────────────────────────────

    def get_issue(self) -> SentryIssue | None:
        raw = self.data.get("issue")
        return SentryIssue(**raw) if raw else None

    def get_event(self) -> SentryEvent | None:
        raw = self.data.get("event")
        return SentryEvent.from_raw(raw) if raw else None

    def primary_exception(self) -> ExceptionValue | None:
        event = self.get_event()
        if event and event.exception:
            return event.exception[-1]  # Sentry orders innermost last
        return None

    def error_summary(self) -> str:
        """
        Build a concise error description string suitable for a
        Supermemory semantic search query.

        Format:  ``<ErrorType>: <message> @ <file>:<line>``
        """
        exc = self.primary_exception()
        issue = self.get_issue()

        if exc:
            error_type = exc.type or "Error"
            message = exc.value or ""
            frames = exc.in_app_frames
            location = frames[-1].location if frames else (
                issue.culprit if issue else "<unknown>"
            )
            return f"{error_type}: {message} @ {location}"

        if issue:
            return f"{issue.title} @ {issue.culprit or 'unknown'}"

        return "Unknown error"

    def crash_context_query(self) -> str:
        """
        Compose a natural-language query for Supermemory.

        Includes the error summary plus the top in-app file paths so the
        semantic search can surface commits that touched the same files.
        """
        exc = self.primary_exception()
        summary = self.error_summary()

        file_refs: list[str] = []
        context_lines: list[str] = []
        functions: list[str] = []

        if exc:
            for f in exc.in_app_frames:
                if f.filename or f.abs_path:
                    file_refs.append(f.filename or f.abs_path or "")
                if f.function:
                    functions.append(f.function)
                if f.context_line and f.context_line.strip():
                    context_lines.append(f.context_line.strip())

            file_refs = list(dict.fromkeys(file_refs))

        parts = [f"Production error: {summary}"]

        if file_refs:
            parts.append(f"Files changed: {', '.join(file_refs[:5])}")
        if functions:
            parts.append(f"Functions involved: {', '.join(dict.fromkeys(functions))}")
        if context_lines:
            parts.append(f"Code at crash site: {' | '.join(context_lines[:3])}")
        if exc and exc.type:
            parts.append(f"Error type: {exc.type}")

        return "\n".join(parts)
