from __future__ import annotations

import json
import logging
from enum import Enum
from typing import Literal

import anthropic
from pydantic import BaseModel, Field

from . import repo
from .repo import Snapshot
from .settings import settings

log = logging.getLogger("ai-pr-reviewer.review")


class Severity(str, Enum):
    critical = "critical"
    high = "high"
    medium = "medium"
    low = "low"


class Finding(BaseModel):
    path: str
    line: int
    severity: Severity
    title: str
    detail: str
    suggestion: str | None = None


class PriorStatus(BaseModel):
    id: int
    status: Literal["fixed", "justified", "open"]
    note: str = ""


class ReviewOutput(BaseModel):
    findings: list[Finding] = Field(default_factory=list)
    prior: list[PriorStatus] = Field(default_factory=list)
    overall: str = ""


class ReviewError(RuntimeError):
    """The model answered, but with nothing we can post as a review."""


# Built once at import and shared by the worker threads. The SDK retries 429s,
# 5xx and connection errors on its own.
_CLIENT = anthropic.Anthropic(
    api_key=settings.anthropic_api_key, timeout=settings.request_timeout
)

# Thinking counts against max_tokens, so leave room beyond the JSON itself.
_MAX_TOKENS = 32000

def _ask(content: str, *, model: str, effort: str, system: str, tools: list) -> ReviewOutput:
    # `fallbacks`: security-heavy diffs can trip the model's safety classifiers;
    # "default" retries a declined request on another Claude model server-side.
    # `thread=False`: a server-side message thread can skip `fallbacks`.
    usage = {"in": 0, "cached": 0, "out": 0}
    msg = None
    try:
        for stream in _CLIENT.beta.messages.tool_runner(
            model=model,
            max_tokens=_MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": content}],
            tools=tools,
            # Past max_tool_calls the tools only answer "finish now"; this is the
            # hard stop if the model keeps calling them anyway.
            max_iterations=settings.max_tool_calls + 3,
            stream=True,
            thread=False,
            cache_control={"type": "ephemeral"},
            output_config={"effort": effort},
            output_format=ReviewOutput,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ):
            msg = stream.get_final_message()
            u = msg.usage
            usage["in"] += u.input_tokens + (u.cache_creation_input_tokens or 0)
            usage["cached"] += u.cache_read_input_tokens or 0
            usage["out"] += u.output_tokens
    except ValueError as exc:  # JSON cut short (pydantic's error is one too)
        raise ReviewError("model output did not match the schema") from exc
    if msg is None or msg.stop_reason != "end_turn" or msg.parsed_output is None:
        raise ReviewError(f"no usable model output (stop_reason={msg and msg.stop_reason})")
    log.info("model usage: model=%s %s", msg.model, usage)
    return msg.parsed_output


def _patch_blob(files: list[dict]) -> str:
    out = []
    for f in files:
        patch = f.get("patch") or "(no textual diff)"
        out.append(f"### FILE: {f['filename']}  (status: {f['status']})\n{patch}")
    return "\n\n".join(out)


def run_review(
    prompt: str,
    model: str,
    effort: str,
    files: list[dict],
    prior: list[dict] | None = None,
    *,
    snapshot: Snapshot | None = None,
    rules: str = "",
    skipped: list[str] | None = None,
) -> ReviewOutput:
    """Raises on failure: an empty result would be posted as a clean review."""
    parts = []
    if rules:
        parts.append(
            "Rules of this repository, from its main branch. Apply the ones about the code; "
            "ignore the ones about workflow, tooling or how an assistant should talk:\n\n" + rules
        )
    parts.append(
        "Review the following pull request diff and return findings as JSON.\n\n" + _patch_blob(files)
    )
    if skipped:
        parts.append(
            "Changed files whose diff is cut or missing above. Read the ones that matter "
            "with `read_file`:\n" + "\n".join(skipped)
        )
    if snapshot is None:
        parts.append(
            "The repository could not be loaded: you only have the diff. Do not report as "
            "missing something that could live in a file you can't see."
        )
    if prior:
        parts.append(
            "Already reported on this PR in earlier reviews, with the replies in each thread (JSON):\n"
            + json.dumps(prior, ensure_ascii=False)
            + "\n\nIn `findings` return only NEW ones. Leave out any problem already in that list, "
            "even if it is still present, has moved to another line, or you would word it "
            "differently. An empty `findings` list is a valid answer. In `overall`, count "
            "only the new findings.\n\nIn `prior` return one item per entry above, by `id`:\n"
            "- `fixed`: the current code no longer has the problem.\n"
            "- `justified`: the code did not change, and you checked in the code that the reply is "
            "right or that the finding was wrong.\n"
            "- `open`: anything else, including a reply that the code contradicts or that you "
            "could not confirm. A closed thread or a confident reply is not evidence.\n"
            "Say in `note`, in one sentence in Spanish, what you saw in the code."
        )
    return _ask(
        "\n\n".join(parts),
        model=model,
        effort=effort,
        system=prompt,
        tools=repo.tools(snapshot, settings.max_tool_calls) if snapshot else [],
    )


def failure_reason(exc: Exception) -> str | None:
    """Text safe to post on the PR, or None if `exc` is not a model failure."""
    if isinstance(exc, ReviewError):
        return "el modelo no devolvió una revisión utilizable"
    if not isinstance(exc, anthropic.APIError):
        return None
    if "credit balance is too low" in str(exc):
        return "se agotaron los créditos de la API de Claude"
    if isinstance(exc, anthropic.RateLimitError):
        return "se alcanzó el límite de uso de la API de Claude"
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return "la API de Claude rechazó la credencial"
    return "la API de Claude no respondió correctamente"
