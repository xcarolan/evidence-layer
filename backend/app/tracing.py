"""Optional Langfuse tracing for model calls.

Off unless both LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set. When on, prompts
(which include evidence text) and model outputs are sent to the Langfuse host.
A tracing failure is logged and never changes the result of a model call.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator

log = logging.getLogger(__name__)

_job_id: ContextVar[str | None] = ContextVar("job_id", default=None)


@contextmanager
def job(job_id: str) -> Iterator[None]:
    """Group the model calls made inside this block into the job's trace."""
    token = _job_id.set(job_id)
    try:
        yield
    finally:
        _job_id.reset(token)


def enabled() -> bool:
    return bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))


def trace_id(job_id: str) -> str | None:
    """The Langfuse trace ID for a job, or None when there is no Langfuse to ask.

    Seeded from the job ID: each stage is its own request, so there is no parent span to
    share, but every call, and the published record, derives the same ID.
    """
    if not enabled():
        return None
    try:
        from langfuse import Langfuse
        return Langfuse.create_trace_id(seed=job_id)
    except Exception:
        log.warning("langfuse: could not derive a trace ID", exc_info=True)
        return None


def _usage(usage: dict) -> dict:
    """Anthropic and OpenRouter name the token counts differently."""
    counts = {"input": usage.get("input_tokens", usage.get("prompt_tokens")),
              "output": usage.get("output_tokens", usage.get("completion_tokens"))}
    return {k: v for k, v in counts.items() if v is not None}


def traced(name: str, model: str, system: str, user: str,
           call: Callable[[], dict]) -> dict:
    """Run `call`, recording it as a Langfuse generation when tracing is on."""
    if not enabled():
        return call()
    try:
        from langfuse import get_client, propagate_attributes
        client = get_client()
        job_id = _job_id.get()
        grouping: dict = {}
        attributes: dict = {}
        if job_id:
            grouping["trace_context"] = {"trace_id": trace_id(job_id)}
            attributes = {"session_id": job_id, "trace_name": job_id}
        with propagate_attributes(**attributes):
            generation = client.start_observation(
                name=name, as_type="generation", model=model,
                input=[{"role": "system", "content": system},
                       {"role": "user", "content": user}], **grouping)
    except Exception:
        log.warning("langfuse: could not start a trace", exc_info=True)
        return call()

    update: dict = {}
    try:
        out = call()
        update = {"output": out["data"], "model": out["raw_model"],
                  "usage_details": _usage(out["usage"])}
        if out.get("cost_usd") is not None:
            update["cost_details"] = {"total": out["cost_usd"]}
        return out
    except Exception as e:
        update = {"level": "ERROR", "status_message": str(e)[:500]}
        raise
    finally:
        try:
            generation.update(**update)
            generation.end()
        except Exception:
            log.warning("langfuse: could not record a trace", exc_info=True)
