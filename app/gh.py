from __future__ import annotations

import hashlib
import hmac
import logging
import re

from github import Auth, Github, GithubException, GithubIntegration

from .settings import settings

log = logging.getLogger("ai-pr-reviewer.gh")

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_BOT_LOGIN: str | None = None


def verify_signature(body: bytes, sig_header: str | None) -> bool:
    if not sig_header or not sig_header.startswith("sha256="):
        return False
    digest = hmac.new(settings.github_webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={digest}", sig_header)


def _integration() -> GithubIntegration:
    return GithubIntegration(
        auth=Auth.AppAuth(int(settings.github_app_id), settings.private_key)
    )


def client_for_installation(installation_id: int) -> Github:
    return _integration().get_github_for_installation(installation_id)


def app_bot_login() -> str:
    """Login GitHub uses for this App's comments, e.g. 'genai-code-reviewer-flexe[bot]'."""
    global _BOT_LOGIN
    if _BOT_LOGIN is None:
        _BOT_LOGIN = f"{_integration().get_app().slug}[bot]"
    return _BOT_LOGIN


def commentable_lines(patch: str | None) -> set[int]:
    """New-file line numbers a PR review comment can attach to (added + context)."""
    lines: set[int] = set()
    if not patch:
        return lines
    new_no = 0
    for raw in patch.splitlines():
        m = _HUNK_RE.match(raw)
        if m:
            new_no = int(m.group(1))
            continue
        if raw.startswith("+"):
            lines.add(new_no)
            new_no += 1
        elif raw.startswith("-"):
            continue
        elif raw.startswith(" "):
            lines.add(new_no)
            new_no += 1
    return lines


_THREADS = """query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){
pullRequest(number:$n){reviewThreads(last:100){nodes{path isResolved
comments(first:20){nodes{author{login} body}}}}}}}"""


def prior_findings(client: Github, repo_full: str, number: int, me: str) -> list[dict]:
    """This App's earlier findings on the PR, each with the replies in its thread."""
    owner, name = repo_full.split("/")
    _, data = client.requester.graphql_query(_THREADS, {"o": owner, "r": name, "n": number})
    out = []
    for t in data["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]:
        comments = t["comments"]["nodes"]
        # GraphQL gives a bot's login without the "[bot]" suffix REST adds.
        if not comments or (comments[0]["author"] or {}).get("login") != me.removesuffix("[bot]"):
            continue
        out.append(
            {
                "id": len(out),
                "path": t["path"],
                "finding": comments[0]["body"][:1200],
                "thread": "closed" if t["isResolved"] else "open",
                "replies": [c["body"][:1200] for c in comments[1:]],
            }
        )
    return out


def repo_rules(repo, ref: str, limit: int) -> str:
    """REVIEW.md and CLAUDE.md from the base branch, so a PR can't rewrite its own rules."""
    out = []
    for name in ("REVIEW.md", "CLAUDE.md"):
        try:
            text = repo.get_contents(name, ref=ref).decoded_content.decode("utf-8", "replace")
        except GithubException as exc:
            if exc.status != 404:
                log.warning("could not read %s: HTTP %s", name, exc.status)
            continue
        out.append(f"## {name}\n{text}")
    return "\n\n".join(out)[:limit]


if __name__ == "__main__":
    sample = "@@ -1,3 +1,4 @@\n a\n-b\n+b2\n+b3\n c\n"
    # new file lines: 1=" a" ctx, 2="+b2", 3="+b3", 4=" c" ctx
    assert commentable_lines(sample) == {1, 2, 3, 4}, commentable_lines(sample)
    assert commentable_lines(None) == set()
    assert verify_signature(b"x", None) is False
    assert verify_signature(b"x", "sha256=deadbeef") is False
    print("gh self-check ok")
