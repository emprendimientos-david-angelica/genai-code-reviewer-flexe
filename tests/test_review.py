"""Model call shape + failure handling. Run: python -m tests.test_review

Drives the real Anthropic SDK against a local stub server, so it covers the
request we send and the parsing of what comes back. No credentials, no network.
"""
import io
import json
import os
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

os.environ.setdefault("GITHUB_APP_ID", "1")
os.environ.setdefault("GITHUB_APP_PRIVATE_KEY", "dummy")
os.environ.setdefault("GITHUB_WEBHOOK_SECRET", "x" * 20)
os.environ.setdefault("ANTHROPIC_API_KEY", "dummy")
os.environ["DEBOUNCE_SECONDS"] = "0"

import anthropic  # noqa: E402

from app import gh, main, repo, review  # noqa: E402

LOAD, PRIOR, RULES = repo.load, gh.prior_findings, gh.repo_rules  # the job tests replace these
FILES = [{"filename": "a.py", "status": "modified", "patch": "@@ -1 +1,2 @@\n x\n+y"}]
OK = {
    "findings": [
        {"path": "a.py", "line": 2, "severity": "high", "title": "t", "detail": "d", "suggestion": None}
    ],
    "overall": "bien",
}
stub = {"status": 200, "text": "", "stop": "end_turn", "error": "", "cut": False, "requests": [], "tool": None}


def tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in {"src/a.py": b"def pay():\n    pass\n", "logo.png": b"\0\1"}.items():
            info = tarfile.TarInfo(f"o-r-abc/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/tar" else 403)
        self.end_headers()
        if self.path == "/tar":
            self.wfile.write(tarball())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        stub["requests"].append(body)
        self.send_response(stub["status"])
        if stub["status"] != 200:
            self.send_header("content-type", "application/json")
            self.end_headers()
            err = {"type": "invalid_request_error", "message": stub["error"]}
            self.wfile.write(json.dumps({"type": "error", "error": err}).encode())
            return
        self.send_header("content-type", "text/event-stream")
        if stub["cut"]:  # promise more bytes than we send, then hang up
            self.send_header("content-length", "99999")
        self.end_headers()
        usage = {"input_tokens": 1, "output_tokens": 1}
        text, stop = stub["text"], stub["stop"]
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": text}
        if stub["tool"] and len(stub["requests"]) <= stub["tool"][2]:
            name, args, _ = stub["tool"]
            stop = "tool_use"
            block = {"type": "tool_use", "id": f"toolu_{len(stub['requests'])}", "name": name, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(args)}
        events = [
            {"type": "message_start", "message": {
                "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
                "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": usage},
            {"type": "message_stop"},
        ]
        for e in events[:3] if stub["cut"] else events:
            self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())

    def log_message(self, *a):
        pass


server = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
review._CLIENT = anthropic.Anthropic(
    api_key="dummy", base_url=f"http://127.0.0.1:{server.server_port}", max_retries=0
)


def answer(text="", stop="end_turn", status=200, error="", cut=False, tool=None):
    stub.update(status=status, text=text, stop=stop, error=error, cut=cut, requests=[], tool=tool)


def run():
    return review.run_review("PROMPT", "claude-opus-5-6", "medium", FILES)


class FakePR:
    """Just enough of PyGithub's PullRequest for main._run."""

    head = type("H", (), {"sha": "abc"})()
    base = type("B", (), {"repo": None, "ref": "main"})()

    def __init__(self, reviews=()):
        self.posted = []
        self.reviews = [
            type("Rev", (), {"user": type("U", (), {"login": "bot"})(), "body": b})() for b in reviews
        ]

    def get_reviews(self):
        return self.reviews

    def get_files(self):
        return [type("F", (), {**f, "changes": 1})() for f in FILES]

    def update(self):
        pass

    def create_review(self, **kw):
        self.posted.append(kw)


def old(title, id=0, replies=()):
    return {"id": id, "path": "a.py", "finding": title, "thread": "closed", "replies": list(replies)}


SNAP = repo.Snapshot({"src/a.py": "def pay():\n    pass"})


def run_webhook_job(prior=(), snapshot=SNAP, reviews=(), forced=False) -> list[dict]:
    pr = FakePR(reviews)
    fake = type("R", (), {"get_pull": lambda self, n: pr})()
    main.gh.client_for_installation = lambda i: type("C", (), {"get_repo": lambda self, n: fake})()
    main.gh.prior_findings = lambda *a: list(prior)
    main.gh.repo_rules = lambda *a: "REGLA-DEL-REPO"
    main.repo.load = lambda *a: snapshot
    main.gh.app_bot_login = lambda: "bot"
    main._run(1, "o/r", 1, forced=forced, head_sha="abc")
    return pr.posted


def test_request_and_parse():
    answer(json.dumps(OK))
    out = run()
    assert out.findings[0].severity is review.Severity.high and out.overall == "bien"
    req = stub["requests"][0]
    assert req["model"] == "claude-opus-5-6" and req["system"] == "PROMPT"
    assert req["output_config"]["effort"] == "medium"
    assert req["output_config"]["format"]["type"] == "json_schema"
    assert "temperature" not in req and "+y" in req["messages"][0]["content"]


def test_unusable_output_raises():
    cut = json.dumps(OK)[:40]
    for text, stop in [(cut, "max_tokens"), ("", "refusal"), (cut, "schema_enforcement_failed")]:
        answer(text, stop)
        try:
            run()
        except review.ReviewError:
            continue
        raise AssertionError(f"{stop} should raise, not look like a clean review")


def test_connection_cut_mid_stream():
    answer(json.dumps(OK), cut=True)
    (posted,) = run_webhook_job()
    assert "no fue revisado" in posted["body"]


def test_job_posts_findings_inline():
    answer(json.dumps(OK))
    (posted,) = run_webhook_job()
    assert posted["comments"][0]["line"] == 2 and "ALTA" in posted["body"]


def test_model_can_search_the_repo():
    answer(json.dumps(OK), tool=("search", {"text": "PAY"}, 1))
    (posted,) = run_webhook_job()
    first, second = stub["requests"]
    assert {t["name"] for t in first["tools"]} == {"read_file", "search", "list_files"}
    assert "REGLA-DEL-REPO" in first["messages"][0]["content"] and "thread" not in first
    assert "src/a.py:1: def pay():" in json.dumps(second["messages"][-1]) and posted["comments"]


def test_lookups_are_bounded():
    answer(json.dumps(OK), tool=("list_files", {"path_glob": "*"}, 999))
    (posted,) = run_webhook_job()
    assert len(stub["requests"]) <= main.settings.max_tool_calls + 3
    assert "budget used up" in json.dumps(stub["requests"][-1]["messages"][-1])
    assert "no fue revisado" in posted["body"]


def test_tools_stay_inside_the_snapshot():
    read, search, _ = repo.tools(repo.Snapshot(SNAP.files, complete=False), 10)
    assert "1: def pay" in read.call({"path": "/src/a.py"})
    assert "No such text file" in read.call({"path": "../../etc/passwd"})
    assert "does not prove it is missing" in search.call({"text": "nada"})


def test_snapshot_load():
    base = f"http://127.0.0.1:{server.server_port}"
    fake = lambda path: type("R", (), {"get_archive_link": lambda self, f, ref: base + path})()  # noqa: E731
    assert LOAD(fake("/tar"), "abc").files == {"src/a.py": "def pay():\n    pass\n"}
    assert LOAD(fake("/denied"), "abc") is None


def test_diff_only_review_says_so():
    answer(json.dumps({"findings": [], "overall": ""}))
    (posted,) = run_webhook_job(snapshot=None)
    assert "Sin hallazgos que bloqueen" not in posted["body"]
    assert "solo se revisó el diff" in posted["body"] and not stub["requests"][0].get("tools")


def test_unseen_files_are_reported():
    def f(name, patch, changes=1):
        return type("F", (), {"filename": name, "status": "modified", "patch": patch, "changes": changes})()

    big = "@@ -1 +1 @@\n" + "+x\n" * 20000
    pr = type("P", (), {"get_files": lambda self: [
        f("yarn.lock", "+x"), f("web/package-lock.json", "+x"), f("logo.png", None, 0),
        f("big.py", big), f("huge.py", None), *(f(f"{i}.py", "+x") for i in range(120))]})()
    files, skipped = main._collect_files(pr)
    names = [x["filename"] for x in files]
    assert len(files) == main.settings.max_files and names[:3] == ["big.py", "huge.py", "0.py"]
    assert len(files[0]["patch"]) <= main.settings.max_patch_chars and files[0]["patch"].endswith("+x")
    assert len(skipped) == 2 + 22 and "cortado" in skipped[0] and "no entregó" in skipped[1]


def test_rereview_sends_threads_and_sorts_answers():
    prior = [
        old("**[ALTA] a**", 0, ["No aplica"]), old("**[MEDIA] b**", 1, ["ya existe"]),
        old("**[MEDIA] c**", 2), old("**[BAJA] d**", 3), old("**[CRÍTICA] e**", 4),
    ]
    st = [(0, "justified"), (1, "justified"), (2, "open"), (3, "fixed")]  # 4: no answer
    out = {"findings": [], "overall": "", "prior": [{"id": i, "status": s, "note": f"n{i}"} for i, s in st]}
    answer(json.dumps(out))
    (posted,) = run_webhook_job(prior)
    sent, body = stub["requests"][0]["messages"][0]["content"], posted["body"]
    assert "No aplica" in sent and "only NEW ones" in sent
    decide = body.split("decisión de una persona")[1].split("###")[0]
    assert "[ALTA] a" in decide and "[CRÍTICA] e" in decide and "no se pudo verificar" in decide
    assert "[MEDIA] b" in body.split("descartados con razón")[1]
    assert "corregidos: 1" in body and "Anteriores sin resolver: 3" in body


def test_clean_review_is_reported_as_clean():
    assert "Sin hallazgos que bloqueen" in main._summary_md(review.ReviewOutput(), [], [], [])


def test_threads_and_rules_from_github():
    def node(login, *replies):
        bodies = [(login, "**[ALTA] x**"), *(("dev", r) for r in replies)]
        return {"path": "a.py", "isResolved": True, "comments": {"nodes": [
            {"author": {"login": u}, "body": b} for u, b in bodies]}}

    nodes = [node("dev"), node("bot", "no aplica")]
    data = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": nodes}}}}}
    req = type("Q", (), {"graphql_query": lambda self, q, v: ({}, data)})()
    (one,) = PRIOR(type("C", (), {"requester": req})(), "o/r", 1, "bot[bot]")
    assert one["id"] == 0 and one["replies"] == ["no aplica"] and one["thread"] == "closed"

    def get(self, name, ref):
        assert ref == "main"
        if name == "CLAUDE.md":
            raise gh.GithubException(404, {}, {})
        return type("F", (), {"decoded_content": b"no uses float"})()

    assert RULES(type("R", (), {"get_contents": get})(), "main", 99) == "## REVIEW.md\nno uses float"


def test_suggestions_are_never_committable():
    for text in ("Mueve la validación al servicio.", "Usa:\n```py\ny = 1\n```", "```suggestion\ny = 1\n```"):
        out = json.loads(json.dumps(OK))
        out["findings"][0]["suggestion"] = text
        answer(json.dumps(out))
        (posted,) = run_webhook_job()
        body = posted["comments"][0]["body"]
        assert "```suggestion" not in body and text.split("\n")[-2 if "\n" in text else 0] in body


def test_review_cap_is_announced_once():
    answer(json.dumps(OK))
    (notice,) = run_webhook_job(reviews=["r"] * 3)
    assert "no se revisaron" in notice["body"] and "/genai-review" in notice["body"]
    seen = ["r"] * 3 + [notice["body"]]
    assert run_webhook_job(reviews=seen) == []  # already said
    assert stub["requests"] == []  # and neither run called the model
    (posted,) = run_webhook_job(reviews=seen, forced=True)
    assert "ALTA" in posted["body"]
    assert len(run_webhook_job(reviews=[*seen, posted["body"]])) == 1  # stale again


def test_job_reports_failure_on_pr():
    cases = [
        (400, "Your credit balance is too low to access the Anthropic API.", "créditos"),
        (401, "invalid x-api-key", "credencial"),
        (429, "rate limited", "límite"),
    ]
    for status, error, expected in cases:
        answer(status=status, error=error)
        (posted,) = run_webhook_job()
        assert expected in posted["body"] and "no fue revisado" in posted["body"]
        assert error not in posted["body"]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("all review checks passed")
