"""Read-only view of the repository at the PR's head, and the tools over it.

Held in memory: nothing from the PR is written to disk or executed, and a path
the model asks for can only ever match a key of the dict.
"""
from __future__ import annotations

import logging
import tarfile
from fnmatch import fnmatch

import requests
from anthropic import beta_tool

log = logging.getLogger("ai-pr-reviewer.repo")

_MAX_FILE = 300_000
_MAX_TOTAL = 25_000_000  # the service runs with 512 MiB and reviews overlap
_MAX_LINES = 500
_MAX_HITS = 60


class Snapshot:
    def __init__(self, files: dict[str, str], complete: bool = True):
        self.files = files
        self.complete = complete


def load(gh_repo, sha: str) -> Snapshot | None:
    """None if the archive can't be read: the review goes on with the diff alone."""
    files: dict[str, str] = {}
    total, complete = 0, True
    try:
        url = gh_repo.get_archive_link("tarball", sha)
        with requests.get(url, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            with tarfile.open(fileobj=resp.raw, mode="r|gz") as tar:
                for m in tar:
                    if not m.isfile():
                        continue
                    path = m.name.partition("/")[2]  # drop the "<owner>-<repo>-<sha>/" root
                    if m.size > _MAX_FILE or total + m.size > _MAX_TOTAL:
                        complete = False
                        continue
                    raw = tar.extractfile(m).read()
                    if b"\0" in raw[:8000]:
                        continue
                    files[path] = raw.decode("utf-8", "replace")
                    total += m.size
    except Exception as exc:  # noqa: BLE001
        # Type only: the message can carry the archive URL, which has a token in it.
        log.warning("repo snapshot failed: %s", type(exc).__name__)
        return None
    return Snapshot(files, complete)


def tools(snap: Snapshot, max_calls: int) -> list:
    calls = 0

    def spent() -> str | None:
        nonlocal calls
        calls += 1
        if calls > max_calls:
            return "Lookup budget used up. Do not call more tools: return the review now."
        return None

    gap = "" if snap.complete else (
        "\n(some large files are not in this snapshot: not finding something here "
        "does not prove it is missing)"
    )

    @beta_tool
    def read_file(path: str, start_line: int = 1) -> str:
        """Read a file of the repository as it is in this PR, with line numbers.

        Args:
            path: Path from the repository root.
            start_line: First line to return. At most 500 lines come back per call.
        """
        if msg := spent():
            return msg
        text = snap.files.get(path.strip().lstrip("/"))
        if text is None:
            return f"No such text file: {path}{gap}"
        lines = text.splitlines()
        start = max(start_line, 1)
        out = "\n".join(
            f"{n}: {line[:500]}"
            for n, line in enumerate(lines[start - 1 : start - 1 + _MAX_LINES], start)
        )
        end = min(start - 1 + _MAX_LINES, len(lines))
        return f"{path} lines {start}-{end} of {len(lines)}\n{out}"

    @beta_tool
    def search(text: str, path_glob: str = "*") -> str:
        """Find literal text (case-insensitive, not a regex) across the repository.

        Args:
            text: Text to look for, such as a function, table or setting name.
            path_glob: Optional glob on the full path, e.g. "*.java" or "src/*Service*".
        """
        if msg := spent():
            return msg
        needle = text.lower()
        if not needle.strip():
            return "Give some text to look for."
        hits: list[str] = []
        for path, body in snap.files.items():
            if not fnmatch(path, path_glob) or needle not in body.lower():
                continue
            for n, line in enumerate(body.splitlines(), 1):
                if needle in line.lower():
                    hits.append(f"{path}:{n}: {line.strip()[:200]}")
                    if len(hits) == _MAX_HITS:
                        return "\n".join(hits) + "\n(more matches not shown: narrow the search)"
        return ("\n".join(hits) or "No matches.") + gap

    @beta_tool
    def list_files(path_glob: str) -> str:
        """List repository paths that match a glob.

        Args:
            path_glob: Glob on the full path, e.g. "*migration*" or "src/api/*".
        """
        if msg := spent():
            return msg
        found = sorted(p for p in snap.files if fnmatch(p, path_glob))
        more = f"\n({len(found) - 200} more)" if len(found) > 200 else ""
        return ("\n".join(found[:200]) or "No matches.") + more + gap

    return [read_file, search, list_files]
