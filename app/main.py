from __future__ import annotations

import logging
import threading
import time
from fnmatch import fnmatch

import anthropic
import sentry_sdk
from fastapi import FastAPI, Header, Request, Response

from .settings import settings

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("ai-pr-reviewer")

# Validate before importing `review`, which builds the model client at import.
for _w in settings.check():
    log.warning(_w)

from . import gh, repo, review  # noqa: E402  (after settings.check on purpose)

if settings.sentry_dsn:
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.environment,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        send_default_pii=False,
    )

app = FastAPI(title="ai-pr-reviewer")

REVIEW_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}

_SEV_ES = {"critical": "CRÍTICA", "high": "ALTA", "medium": "MEDIA", "low": "BAJA"}
_SEV_ORDER = ["critical", "high", "medium", "low"]


@app.get("/")
def health() -> dict:
    return {"ok": True, "service": "ai-pr-reviewer"}


def _spawn(
    installation_id: int,
    repo_full: str,
    pr_number: int,
    *,
    forced: bool = False,
    head_sha: str | None = None,
) -> None:
    # A dedicated OS thread, not anyio's threadpool: a review blocks for minutes
    # (debounce + model calls) and would starve the pool.
    threading.Thread(
        target=_run,
        args=(installation_id, repo_full, pr_number, forced, head_sha),
        daemon=True,
    ).start()


@app.post("/webhook")
async def webhook(
    request: Request,
    x_github_event: str = Header(default=""),
    x_hub_signature_256: str | None = Header(default=None),
) -> Response:
    body = await request.body()
    if not gh.verify_signature(body, x_hub_signature_256):
        return Response("bad signature", status_code=401)

    payload = await request.json()
    action = payload.get("action")

    allowed = settings.allowed_org_set
    if allowed:
        owner = (payload.get("repository", {}).get("owner", {}).get("login") or "").lower()
        if owner not in allowed:
            log.info("ignoring event from unlisted org %r", owner)
            return Response(status_code=204)

    if x_github_event == "pull_request" and action in REVIEW_ACTIONS:
        pr = payload["pull_request"]
        if not pr.get("draft"):
            _spawn(
                payload["installation"]["id"],
                payload["repository"]["full_name"],
                pr["number"],
                head_sha=pr.get("head", {}).get("sha"),
            )
    elif x_github_event == "issue_comment" and action == "created":
        issue = payload.get("issue", {})
        comment = payload.get("comment", {}).get("body") or ""
        if issue.get("pull_request") and settings.review_command in comment:
            _spawn(
                payload["installation"]["id"],
                payload["repository"]["full_name"],
                issue["number"],
                forced=True,
            )

    return Response(status_code=202)


def _collect_files(pr) -> tuple[list[dict], list[str]]:
    """The files to review, and a note for each one the model won't see whole."""
    files: list[dict] = []
    skipped: list[str] = []
    room = settings.max_total_patch_chars
    for f in pr.get_files():
        # The leading "/" lets "**/x" match at the root too.
        if any(fnmatch(f.filename, p) or fnmatch("/" + f.filename, p) for p in settings.exclude_list):
            continue
        patch = getattr(f, "patch", None)
        if not patch and not getattr(f, "changes", 0):
            continue  # binary, or renamed as is
        limit = min(settings.max_patch_chars, room)
        if len(files) >= settings.max_files or limit <= 0:
            skipped.append(f"- `{f.filename}`: no entró, el PR es muy grande")
            continue
        if not patch:
            skipped.append(f"- `{f.filename}`: GitHub no entregó el diff")
        elif len(patch) > limit:
            # Cut at a line end: half a line would read as a bug.
            patch = patch[:limit].rpartition("\n")[0]
            skipped.append(f"- `{f.filename}`: diff cortado, se vio la primera parte")
        room -= len(patch or "")
        files.append({"filename": f.filename, "status": f.status, "patch": patch})
    return files, skipped


def _run(
    installation_id: int,
    repo_full: str,
    pr_number: int,
    forced: bool = False,
    head_sha: str | None = None,
) -> None:
    pr = None
    try:
        # Debounce a burst of pushes: wait, then bail if a newer push landed —
        # the event for that push will do the review instead.
        if not forced and head_sha and settings.debounce_seconds > 0:
            time.sleep(settings.debounce_seconds)

        client = gh.client_for_installation(installation_id)
        pr = client.get_repo(repo_full).get_pull(pr_number)
        me = gh.app_bot_login()

        if not forced and head_sha and pr.head.sha != head_sha:
            log.info(
                "skipping %s#%s: head moved %s -> %s",
                repo_full, pr_number, head_sha[:7], pr.head.sha[:7],
            )
            return
        fetched_sha = pr.head.sha

        # Iteration cap. Automatic re-reviews stop after N; a `/genai-review`
        # comment (forced) always runs. Say so on the PR once, or the new commits
        # would look reviewed; a forced review re-arms the notice.
        if not forced:
            mine = [r for r in pr.get_reviews() if r.user and r.user.login == me]
            if len(mine) >= settings.max_auto_reviews:
                if not mine or not (mine[-1].body or "").startswith(_CAP_TITLE):
                    _post_cap_notice(pr)
                log.info(
                    "skipping %s#%s: auto-review cap %d reached",
                    repo_full, pr_number, settings.max_auto_reviews,
                )
                return

        files, skipped = _collect_files(pr)
        if not files:
            log.info("no reviewable files for %s#%s", repo_full, pr_number)
            return

        repository = pr.base.repo
        prior = gh.prior_findings(client, repo_full, pr_number, me)
        snapshot = repo.load(repository, fetched_sha)
        result = review.run_review(
            settings.prompt, settings.model, settings.effort, files, prior,
            snapshot=snapshot,
            rules=gh.repo_rules(repository, pr.base.ref, settings.max_rules_chars),
            skipped=skipped,
        )
        if snapshot is None:
            skipped.insert(0, "- No se pudo leer el repositorio: solo se revisó el diff")
        result.findings.sort(key=lambda f: _SEV_ORDER.index(f.severity.value))
        if (extra := len(result.findings) - settings.max_findings) > 0:
            skipped.append(f"- {extra} hallazgos de menor severidad no se publicaron")

        valid = {f["filename"]: gh.commentable_lines(f["patch"]) for f in files}
        inline: list[dict] = []
        spilled: list[str] = []
        for fnd in result.findings[: settings.max_findings]:
            block = f"**[{_SEV_ES[fnd.severity.value]}] {fnd.title}**\n\n{fnd.detail}"
            if fnd.suggestion:
                block += f"\n\n**Sugerencia:**\n\n{fnd.suggestion}"
            # Never a ```suggestion block: GitHub's "Commit suggestion" button would
            # replace the line with it, and it is often prose or a partial snippet.
            block = block.replace("```suggestion", "```")
            if fnd.line in valid.get(fnd.path, set()):
                inline.append(
                    {"path": fnd.path, "line": fnd.line, "side": "RIGHT", "body": block}
                )
            else:
                spilled.append(f"- `{fnd.path}:{fnd.line}` — {block}")

        # The model can take a while (it looks things up in the repo). If new commits landed
        # on the PR meanwhile, our line numbers no longer match GitHub's current
        # diff and create_review would 422 on the *whole* batch — bail instead of
        # losing every finding. The next push (or /genai-review) reviews fresh.
        pr.update()
        if pr.head.sha != fetched_sha:
            log.info(
                "skipping %s#%s: head moved %s -> %s mid-review, diff is stale",
                repo_full, pr_number, fetched_sha[:7], pr.head.sha[:7],
            )
            return

        pr.create_review(
            body=_summary_md(result, prior, spilled, skipped),
            event="COMMENT",
            comments=inline,
        )
        log.info(
            "reviewed %s#%s: %d inline, %d spilled, %d prior, %d not fully seen",
            repo_full, pr_number, len(inline), len(spilled), len(prior), len(skipped),
        )
    except Exception as exc:  # noqa: BLE001 - background task, log and move on
        reason = review.failure_reason(exc)
        if reason and pr is not None:
            _post_failure(pr, reason)
        # 429 from the model is expected backpressure, not a bug: don't page.
        if isinstance(exc, anthropic.RateLimitError):
            log.warning("review rate-limited for %s#%s: %s", repo_full, pr_number, exc)
            return
        log.exception("review failed for %s#%s", repo_full, pr_number)
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("repo", repo_full)
            scope.set_context("pr", {"number": pr_number})
            sentry_sdk.capture_exception()


_CAP_TITLE = "## ⏸️ Los últimos commits no se revisaron"


def _post_cap_notice(pr) -> None:
    # A review and not an issue comment, for the reason given in _post_failure.
    pr.create_review(
        body=(
            f"{_CAP_TITLE}\n\nEste PR llegó al límite de {settings.max_auto_reviews} revisiones "
            "automáticas. **Lo que se suba después de la última revisión no se revisa solo.**\n\n"
            f"_Para revisarlo antes del merge: comenta `{settings.review_command}` en el PR._"
        ),
        event="COMMENT",
    )


def _post_failure(pr, reason: str) -> None:
    # A review, not an issue comment: the text names the review command, and an
    # issue comment containing it would re-trigger the webhook in a loop. It also
    # counts toward max_auto_reviews, which bounds the notices per PR.
    try:
        pr.create_review(
            body=(
                f"## ⚠️ No se pudo revisar este PR\n\nMotivo: {reason}. "
                "**Este PR no fue revisado.**\n\n"
                f"_Para reintentar: comenta `{settings.review_command}` en el PR._"
            ),
            event="COMMENT",
        )
    except Exception:  # noqa: BLE001 - the original error still gets reported
        log.exception("could not post the failure notice")


def _summary_md(
    result: review.ReviewOutput, prior: list[dict], spilled: list[str], skipped: list[str]
) -> str:
    by_sev: dict[str, int] = {}
    for f in result.findings:
        by_sev[f.severity.value] = by_sev.get(f.severity.value, 0) + 1

    status = {p.id: p for p in result.prior}
    fixed, justified, pending, decide = 0, [], [], []
    for p in prior:
        st = status.get(p["id"])
        if st and st.status == "fixed":
            fixed += 1
            continue
        title = p["finding"].split("\n", 1)[0].replace("**", "")
        row = f"- `{p['path']}` — {title}: {st.note if st else 'no se pudo verificar'}"
        ok = st is not None and st.status == "justified"
        if any(f"[{_SEV_ES[s]}]" in title for s in ("critical", "high")):
            decide.append(row + (" _(la explicación del hilo coincide con el código)_" if ok else ""))
        elif ok:
            justified.append(row)
        else:
            pending.append(row)

    out = [f"## 🤖 Revisión automática — {settings.model}", ""]
    if by_sev:
        out.append(
            " · ".join(
                f"**{_SEV_ES[s]}**: {by_sev[s]}" for s in _SEV_ORDER if by_sev.get(s)
            )
        )
    elif decide or pending:
        out.append(f"Sin hallazgos nuevos. Anteriores sin resolver: {len(decide) + len(pending)}.")
    elif skipped:
        out.append("Sin hallazgos en lo que se revisó, pero la revisión no fue completa.")
    else:
        out.append("Sin hallazgos que bloqueen el merge.")
    if result.overall:
        out += ["", result.overall]

    if skipped:
        out += ["", "### ⚠️ Lo que no se revisó completo", *skipped[:30]]
        if len(skipped) > 30:
            out.append(f"- … y {len(skipped) - 30} más")
    if decide:
        out += [
            "",
            "### 🛑 Necesita la decisión de una persona",
            "Hallazgos críticos o altos que siguen sin corregirse en el código:",
            *decide,
        ]
    if pending:
        out += ["", "### Hallazgos previos sin resolver", *pending]
    if justified:
        out += ["", "### Hallazgos previos descartados con razón", *justified]
    if fixed:
        out += ["", f"✅ Hallazgos previos corregidos: {fixed}."]

    if spilled:
        out += ["", "### Hallazgos fuera de las líneas modificadas", *spilled]

    out += [
        "",
        "---",
        f"_Volver a correr la revisión: comenta `{settings.review_command}` en el PR._",
    ]
    return "\n".join(out)
