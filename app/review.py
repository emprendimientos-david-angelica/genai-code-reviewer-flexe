from __future__ import annotations

import json
import logging
from enum import Enum
from typing import Literal, TypeVar

import anthropic
from pydantic import BaseModel, Field, ValidationError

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


class ReviewOutput(BaseModel):
    findings: list[Finding] = Field(default_factory=list)
    overall: str = ""


class ResolvedStatus(BaseModel):
    path: str
    title: str
    status: Literal["resolved", "open", "unknown"]
    note: str = ""


class ResolvedOutput(BaseModel):
    items: list[ResolvedStatus] = Field(default_factory=list)


class ReviewError(RuntimeError):
    """The model answered, but with nothing we can post as a review."""


# Built once at import and shared by the worker threads. The SDK retries 429s,
# 5xx and connection errors on its own.
_CLIENT = anthropic.Anthropic(
    api_key=settings.anthropic_api_key, timeout=settings.request_timeout
)

# Thinking counts against max_tokens, so leave room beyond the JSON itself.
_MAX_TOKENS = 32000

T = TypeVar("T", bound=BaseModel)


def _ask(content: str, schema: type[T], *, model: str, effort: str, system: str | None = None) -> T:
    # `fallbacks`: security-heavy diffs can trip the model's safety classifiers;
    # "default" retries a declined request on another Claude model server-side.
    try:
        with _CLIENT.beta.messages.stream(
            model=model,
            max_tokens=_MAX_TOKENS,
            system=system if system else anthropic.omit,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": effort},
            output_format=schema,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as stream:
            msg = stream.get_final_message()
    except ValidationError as exc:  # JSON cut short
        raise ReviewError("model output did not match the schema") from exc
    if msg.stop_reason != "end_turn" or msg.parsed_output is None:
        raise ReviewError(f"no usable model output (stop_reason={msg.stop_reason})")
    log.info(
        "model call: model=%s in=%d out=%d",
        msg.model, msg.usage.input_tokens, msg.usage.output_tokens,
    )
    return msg.parsed_output


def _patch_blob(files: list[dict]) -> str:
    out = []
    for f in files:
        patch = f.get("patch") or "(no textual diff — binary or too large)"
        if len(patch) > settings.max_patch_chars:
            patch = patch[: settings.max_patch_chars] + "\n... [truncated] ..."
        out.append(f"### FILE: {f['filename']}  (status: {f['status']})\n{patch}")
    return "\n\n".join(out)


def run_review(
    prompt: str, model: str, effort: str, files: list[dict], prior: list[dict] | None = None
) -> ReviewOutput:
    """Raises on failure: an empty result would be posted as a clean review."""
    content = (
        "Review the following pull request diff and return findings as JSON.\n\n"
        + _patch_blob(files)
    )
    if prior:
        # Every finding opens a thread that blocks the merge, so a repeat costs
        # the author twice. Open ones are already tracked by check_resolved.
        content += (
            "\n\nAlready reported on this PR in earlier reviews (JSON):\n"
            + json.dumps(prior, ensure_ascii=False)
            + "\n\nReturn only NEW findings. Leave out any problem already in that list, "
            "even if it is still present, has moved to another line, or you would word it "
            "differently. An empty `findings` list is a valid answer. In `overall`, count "
            "only the new findings."
        )
    return _ask(
        content,
        ReviewOutput,
        model=model,
        effort=effort,
        system=prompt,
    )


def check_resolved(prior: list[dict], model: str, files: list[dict]) -> list[ResolvedStatus]:
    if not prior:
        return []
    content = (
        "Prior review findings (JSON):\n"
        + json.dumps(prior, ensure_ascii=False)
        + "\n\nCurrent PR diff:\n\n"
        + _patch_blob(files)
        + "\n\nFor each prior finding, decide whether it is now `resolved` in the "
        "current diff, still `open`, or `unknown`. Keep the same path/title."
    )
    try:
        return _ask(content, ResolvedOutput, model=model, effort="low").items
    except (ReviewError, anthropic.APIError):
        # Secondary to the review itself: post the findings without the re-check.
        log.exception("resolved-check failed")
        return []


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
