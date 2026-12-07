"""
Aether-Guard — make every degraded investigation path visible.

The RAG investigation graph was silently dead for months because an ImportError
was swallowed and the agent quietly fell back to a single LLM call. Fixing the
import was not enough: the fallback itself has to be loud. Every place where the
investigation path degrades calls record_fallback(), which:

  1. increments aether_guard_investigation_fallback_total{from_path, to_path, reason}
  2. logs at ERROR, with the traceback when there is an exception
  3. attaches {from_path, to_path, reason, error_type} to the analysis currently
     being produced (if any), so the incident report says what degraded.

Labels are low-cardinality by construction: paths are fixed constants and
reason is one of REASONS. Exception messages never become labels.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from contextlib import contextmanager
from typing import Iterator

import metrics

log = logging.getLogger("aether-guard.agent.fallbacks")

REASONS = ("import_error", "io_error", "timeout", "validation_error", "llm_error", "other")

# Per-analysis collector (set by agent.analyze_alert; None outside an analysis).
_current: contextvars.ContextVar[list[dict] | None] = contextvars.ContextVar(
    "aether_guard_fallbacks", default=None
)


def _llm_error_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = []
    try:
        import anthropic
        types.append(anthropic.APIError)
    except ImportError:  # pragma: no cover - SDK not installed
        pass
    try:
        import openai
        types.append(openai.APIError)
    except ImportError:  # pragma: no cover - SDK not installed
        pass
    return tuple(types)


def _timeout_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = [asyncio.TimeoutError, TimeoutError]
    try:
        import httpx
        types.append(httpx.TimeoutException)
    except ImportError:  # pragma: no cover
        pass
    for mod in ("anthropic", "openai"):
        try:
            types.append(__import__(mod).APITimeoutError)
        except (ImportError, AttributeError):  # pragma: no cover
            pass
    return tuple(types)


def _io_error_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = [OSError]
    try:
        import httpx
        types.append(httpx.HTTPError)
    except ImportError:  # pragma: no cover
        pass
    try:
        import docker
        types.append(docker.errors.DockerException)
    except ImportError:  # pragma: no cover
        pass
    try:
        import psycopg
        types.append(psycopg.Error)
    except ImportError:  # pragma: no cover
        pass
    return tuple(types)


def classify(exc: BaseException | None) -> str:
    """Map an exception to a low-cardinality reason. Order matters (subclasses first)."""
    if exc is None:
        return "other"
    if isinstance(exc, _timeout_types()):
        return "timeout"
    if isinstance(exc, ImportError):
        return "import_error"
    if isinstance(exc, _llm_error_types()):
        return "llm_error"
    if isinstance(exc, _io_error_types()):
        return "io_error"
    if isinstance(exc, ValueError):  # incl. json.JSONDecodeError, pydantic.ValidationError
        return "validation_error"
    return "other"


def record_fallback(
    from_path: str,
    to_path: str,
    exc: BaseException | None = None,
    *,
    reason: str | None = None,
    detail: str = "",
) -> str:
    """Count, log at ERROR, and attach one fallback. Returns the reason label used."""
    reason = reason or classify(exc)
    if reason not in REASONS:
        reason = "other"
    metrics.investigation_fallback_total.labels(
        from_path=from_path, to_path=to_path, reason=reason
    ).inc()
    log.error(
        "Investigation fallback %s → %s (reason=%s)%s%s",
        from_path, to_path, reason,
        f": {detail}" if detail else "",
        f" [{type(exc).__name__}: {exc}]" if exc is not None else "",
        exc_info=(type(exc), exc, exc.__traceback__) if exc is not None else None,
    )
    collected = _current.get()
    if collected is not None:
        collected.append({
            "from_path": from_path,
            "to_path": to_path,
            "reason": reason,
            "error_type": type(exc).__name__ if exc is not None else None,
        })
    return reason


@contextmanager
def collect() -> Iterator[list[dict]]:
    """Collect the fallbacks recorded inside this block (one analysis)."""
    bucket: list[dict] = []
    token = _current.set(bucket)
    try:
        yield bucket
    finally:
        _current.reset(token)
