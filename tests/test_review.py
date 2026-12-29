"""Model call shape + failure handling. Run: python -m tests.test_review

Drives the real Anthropic SDK against a local stub server, so it covers the
request we send and the parsing of what comes back. No credentials, no network.
"""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

os.environ.setdefault("GITHUB_APP_ID", "1")
os.environ.setdefault("GITHUB_APP_PRIVATE_KEY", "dummy")
os.environ.setdefault("GITHUB_WEBHOOK_SECRET", "x" * 20)
os.environ.setdefault("ANTHROPIC_API_KEY", "dummy")
os.environ["DEBOUNCE_SECONDS"] = "0"

import anthropic  # noqa: E402

from app import main, review  # noqa: E402

FILES = [{"filename": "a.py", "status": "modified", "patch": "@@ -1 +1,2 @@\n x\n+y"}]
OK = {
    "findings": [
        {"path": "a.py", "line": 2, "severity": "high", "title": "t", "detail": "d", "suggestion": None}
    ],
    "overall": "bien",
}
stub = {"status": 200, "text": "", "stop": "end_turn", "error": "", "cut": False, "requests": []}


class Handler(BaseHTTPRequestHandler):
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
        events = [
            {"type": "message_start", "message": {
                "id": "msg_1", "type": "message", "role": "assistant", "model": body["model"],
                "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": stub["text"]}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stub["stop"], "stop_sequence": None}, "usage": usage},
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


def answer(text="", stop="end_turn", status=200, error="", cut=False):
    stub.update(status=status, text=text, stop=stop, error=error, cut=cut, requests=[])


def run():
    return review.run_review("PROMPT", "claude-opus-5-6", "medium", FILES)


class FakePR:
    """Just enough of PyGithub's PullRequest for main._run."""

    head = type("H", (), {"sha": "abc"})()

    def __init__(self, comments=()):
        self.posted = []
        self.comments = list(comments)

    def get_reviews(self):
        return []

    def get_review_comments(self):
        return self.comments

    def get_files(self):
        return [type("F", (), f)() for f in FILES]

    def update(self):
        pass

    def create_review(self, **kw):
        self.posted.append(kw)


def bot_comment(body, reply_to=None):
    user = type("U", (), {"login": "bot"})()
    return type("C", (), {"path": "a.py", "body": body, "user": user, "in_reply_to_id": reply_to})()


def run_webhook_job(comments=()) -> list[dict]:
    pr = FakePR(comments)
    repo = type("R", (), {"get_pull": lambda self, n: pr})()
    main.gh.client_for_installation = lambda i: type("C", (), {"get_repo": lambda self, n: repo})()
    main.gh.app_bot_login = lambda: "bot"
    main._run(1, "o/r", 1, head_sha="abc")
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


def test_resolved_check_failure_is_not_fatal():
    answer(status=500, error="boom")
    assert review.check_resolved([{"path": "a.py", "title": "t"}], "claude-opus-5-6", FILES) == []


def test_connection_cut_mid_stream():
    answer(json.dumps(OK), cut=True)
    assert review.check_resolved([{"path": "a.py", "title": "t"}], "claude-opus-5-6", FILES) == []
    (posted,) = run_webhook_job()
    assert "no fue revisado" in posted["body"]


def test_job_posts_findings_inline():
    answer(json.dumps(OK))
    (posted,) = run_webhook_job()
    assert posted["comments"][0]["line"] == 2 and "ALTA" in posted["body"]


def test_rereview_sends_prior_findings():
    answer(json.dumps(OK))
    run_webhook_job([bot_comment("**[ALTA] viejo**"), bot_comment("respuesta", reply_to=1)])
    sent = stub["requests"][0]["messages"][0]["content"]
    assert "viejo" in sent and "NEW findings" in sent and "respuesta" not in sent


def test_no_new_findings_is_not_reported_as_clean():
    item = {"path": "a.py", "title": "viejo", "status": "open", "note": ""}
    body = main._summary_md(review.ReviewOutput(), [review.ResolvedStatus(**item)], [])
    assert "Anteriores sin resolver: 1" in body and "Sin hallazgos que bloqueen" not in body
    assert "Sin hallazgos que bloqueen" in main._summary_md(review.ReviewOutput(), [], [])


def test_suggestion_with_its_own_fence_is_not_nested():
    out = json.loads(json.dumps(OK))
    out["findings"][0]["suggestion"] = "Usa:\n```py\ny = 1\n```"
    answer(json.dumps(out))
    (posted,) = run_webhook_job()
    assert "```suggestion" not in posted["comments"][0]["body"]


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
