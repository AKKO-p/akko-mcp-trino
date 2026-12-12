"""The exchanges with Trino stay bounded when Trino, or a proxy before it, misbehaves: a real
HTTP server plays it, and the real Trino client reads it."""

import datetime as dt
import gzip
import json
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from akko_mcp_trino import trino_client as tc
from akko_mcp_trino import trino_session as ts
from akko_mcp_trino.errors import explain_error
from akko_mcp_trino.tools import bound_result
from akko_mcp_trino.trino_client import TrinoClient, data_rows, shortened
from tests.tool_doubles import core_config

VARCHAR = {
    "name": "a",
    "type": "varchar",
    "typeSignature": {"rawType": "varchar", "arguments": [{"kind": "LONG", "value": 10}]},
}


def column(name, raw, *arguments):
    signature = {"rawType": raw, "arguments": list(arguments)}
    return {"name": name, "type": raw, "typeSignature": signature}


class Coordinator:
    """What the fake Trino answers: ``pages`` after the POST, one per GET (the last one again
    when ``loop``), each a dict of the page's keys or a function of the handler."""

    def __init__(self, pages, *, loop=False, delete=204):
        self.pages, self.loop, self.delete = pages, loop, delete
        self.gets, self.deletes, self.posts = [], [], 0
        self.next_scheme = "http"


@contextmanager
def serving(coordinator):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def page(self, keys, at=None):
            page = {"id": "q_1", "infoUri": "http://x", "stats": {"state": "RUNNING"}, **keys}
            if at is not None:
                host = f"127.0.0.1:{self.server.server_port}"
                page["nextUri"] = f"{coordinator.next_scheme}://{host}/v1/statement/{at}"
            self.answer(json.dumps(page).encode())

        def answer(self, body, status=200, headers=()):
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            coordinator.posts += 1
            self.page({"stats": {"state": "QUEUED"}}, 0)

        def do_GET(self):
            coordinator.gets.append((time.monotonic(), self.path, dict(self.headers)))
            at = int(self.path.split("?")[0].rsplit("/", 1)[1])
            page = coordinator.pages[min(at, len(coordinator.pages) - 1)]
            if callable(page):
                return page(self)
            last = at + 1 >= len(coordinator.pages) and not coordinator.loop
            self.page(page, None if last else at + 1)

        def do_DELETE(self):
            coordinator.deletes.append(time.monotonic())
            delete = coordinator.delete
            status = delete(len(coordinator.deletes)) if callable(delete) else delete
            self.answer(b"", status)

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            pass  # the client hung up, as it should

    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()


def asked(
    coordinator, sql="SELECT 1", *, data=True, cells=4000, size=1 << 20, until=None, **settings
):
    """The answer of `TrinoClient.query` read from ``coordinator``, or the error it raised;
    with the seconds it took."""
    settings = {
        "trino_host": "127.0.0.1",
        "trino_http_scheme": "http",
        "query_timeout_seconds": 1.0,
        "call_timeout_seconds": 0.0,
        "trino_cancel_timeout": 0.3,
        **settings,
    }
    with serving(coordinator) as port:
        client = TrinoClient(replace(core_config(), trino_port=port, **settings))
        started = time.monotonic()
        try:
            if data:
                with data_rows(cells, size):
                    out = client.query(sql)
            else:
                out = client.query(sql)
        except Exception as exc:  # noqa: BLE001 - read by the test
            out = exc
        took = time.monotonic() - started
        while until is not None and not until() and time.monotonic() < started + 10:
            time.sleep(0.02)
        return out, took


def test_a_cancel_that_fails_frees_the_caller_and_is_sent_again(monkeypatch):
    """Trino, or a proxy, refuses the DELETE: the call ends at its budget all the same, no
    further page is asked for, and the cancel is sent again until it passes."""
    monkeypatch.setattr(tc._cancelled_in_trino, "__defaults__", ((0.05, 0.05, 0.05),))
    queued = Coordinator([{}], loop=True, delete=lambda n: 503 if n < 3 else 204)
    out, took = asked(queued, until=lambda: len(queued.deletes) >= 3)
    assert isinstance(out, TimeoutError) and took < 1.6
    assert len(queued.deletes) == 3
    assert queued.gets[-1][0] <= queued.deletes[0], "nothing is read once the budget is spent"


def test_a_cancel_never_confirmed_is_given_up_and_said(caplog):
    class _Cursor:
        query_id, cancels = "q_1", 0

        def cancel(self):
            self.cancels += 1
            raise ts.CancelFailed("HTTP 405")

    cursor = _Cursor()
    tc._cancelled_in_trino(cursor, (0.0, 0.0))
    assert cursor.cancels == 3 and "did not confirm the cancel of query q_1" in caplog.text


def test_a_query_that_ended_needs_no_cancel():
    class _Ended:
        query_id = "q_1"

        def cancel(self):
            raise RuntimeError("the query is gone")

    tc._cancelled_in_trino(_Ended())


def test_a_silent_delete_does_not_hold_the_answer():
    def silent(_):
        time.sleep(2)
        return 204

    many = Coordinator([{"columns": [VARCHAR], "data": [["x"]] * 200}], loop=True, delete=silent)
    out, took = asked(many, max_rows=10)
    assert out["row_count"] == 10 and out["truncated"] is True and took < 1.5


@pytest.mark.parametrize("asked_for", ["3600", "Wed, 21 Oct 2099 07:28:00 GMT", "soon"])
def test_a_retry_after_longer_than_the_query_is_not_waited_for(asked_for):
    busy = Coordinator([lambda h: h.answer(b"", 429, [("Retry-After", asked_for)])])
    out, took = asked(busy, query_timeout_seconds=20.0)
    assert took < 3 and explain_error(out)["kind"] == "unavailable"


def test_a_short_retry_after_is_waited_for():
    answers = iter([429])

    def page(handler):
        if next(answers, None):
            handler.answer(b"", 429, [("Retry-After", "1")])
        else:
            handler.page({"columns": [VARCHAR], "data": [["ok"]]})

    out, took = asked(Coordinator([page]), query_timeout_seconds=10.0, trino_request_timeout=2.0)
    assert out["rows"] == [["ok"]] and took >= 1


def test_without_a_budget_the_longest_retry_after_is_bounded():
    session = ts.TrinoSession()
    response = requests.Response()
    for value, kept in (("10", True), ("11", False)):
        response.headers["Retry-After"] = value
        session._bound_retry_after(response)
        assert ("Retry-After" in response.headers) is kept


def test_an_answer_byte_by_byte_ends_with_the_budget():
    def trickle(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        for _ in range(100):
            handler.wfile.write(b" ")
            handler.wfile.flush()
            time.sleep(0.05)

    out, took = asked(Coordinator([trickle]))
    assert isinstance(out, TimeoutError) and took < 1.6


def test_a_trino_that_stops_answering_ends_with_the_budget():
    out, took = asked(Coordinator([lambda h: time.sleep(5)]), query_timeout_seconds=0.6)
    assert isinstance(out, TimeoutError) and took < 1.5


def test_an_answer_cut_in_its_middle_is_not_a_result():
    def half(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        handler.wfile.write(b'{"id": "q_1"')
        handler.close_connection = True

    out, _ = asked(Coordinator([half]), query_timeout_seconds=5.0)
    assert explain_error(out)["kind"] == "unavailable"


@pytest.mark.parametrize(
    "body", [b"<html>Sign in</html>", b'{"error": null}', b"[1]", b"x" * 70_000, b'{"id": "q_1'],
    ids=["html", "no-id", "list", "long", "cut"],
)  # fmt: skip
def test_what_is_not_trino_is_unavailable_and_never_the_statements_fault(body):
    out, _ = asked(Coordinator([lambda h: h.answer(body)]), query_timeout_seconds=5.0)
    assert explain_error(out)["kind"] == "unavailable" and "not Trino" in str(out)


def test_an_empty_answer_is_asked_for_again():
    answers = iter([1])

    def page(handler):
        if next(answers, None):
            handler.answer(b"")
        else:
            handler.page({"columns": [VARCHAR], "data": [["ok"]]})

    out, _ = asked(Coordinator([page]), query_timeout_seconds=10.0, trino_request_timeout=2.0)
    assert out["rows"] == [["ok"]]


def test_a_query_trino_still_runs_is_cancelled_when_its_reading_fails():
    broken = Coordinator([{}, lambda h: h.answer(b"no", 401)], loop=True)
    out, _ = asked(broken, query_timeout_seconds=5.0)
    assert len(broken.deletes) == 1
    assert explain_error(out)["kind"] == "unavailable"
    assert explain_error(tc.trino.exceptions.OperationalError("error 401"))["kind"] == "unavailable"


@pytest.mark.parametrize("value", ['"\\ud800"', "[" * 3000 + "]" * 3000], ids=["text", "nested"])
def test_a_value_that_cannot_be_read_says_what_to_do(value):
    def page(handler):
        keys = {"id": "q_1", "infoUri": "x", "stats": {}, "columns": [VARCHAR], "data": [["V"]]}
        handler.answer(json.dumps(keys).replace('"V"', value).encode())

    out, _ = asked(Coordinator([page]))
    assert explain_error(out)["kind"] == "invalid_argument" and "leave its column out" in str(out)


def test_the_trino_client_reads_with_the_standard_library_never_orjson():
    assert tc.trino.client.json is tc._TrinoJson
    page = {"columns": [VARCHAR], "data": [[{"😀 key": 1.5, "nextUri": "x"}]]}
    out, _ = asked(Coordinator([page]))
    assert out["rows"] == [[{"😀 key": 1.5, "nextUri": "x"}]], "a valid pair of halves is read"
    with pytest.raises(json.JSONDecodeError, match="nested too deeply"):
        tc._TrinoJson.loads("[" * 100_000 + "]" * 100_000)


def test_every_answer_of_trino_goes_through_the_standard_reader(monkeypatch):
    """If the Trino client ever read its answers another way, orjson could come back unseen."""
    read = []

    def loads(text):
        read.append(text)
        return json.loads(text)

    monkeypatch.setattr(tc._TrinoJson, "loads", staticmethod(loads))
    out, _ = asked(Coordinator([{"columns": [VARCHAR], "data": [["x"]]}]))
    assert out["rows"] == [["x"]]
    assert len(read) >= 2, "the first answer and the page were both read by the standard reader"


def test_an_error_of_trino_sends_no_cancel():
    error = {"errorName": "SYNTAX_ERROR", "errorType": "USER_ERROR", "message": "no"}
    failed = Coordinator([{"error": error}])
    out, _ = asked(failed)
    assert explain_error(out)["kind"] == "syntax" and failed.deletes == []


@pytest.mark.parametrize("state", ["FAILED", "CANCELED"])
def test_a_query_trino_ended_without_a_reason_is_no_empty_result(state):
    ended = Coordinator([{"stats": {"state": state}, "columns": [VARCHAR], "data": [["x"]]}])
    out, _ = asked(ended)
    assert isinstance(out, OSError) and state in str(out)


def test_credentials_never_follow_a_next_page_in_clear():
    session = ts.TrinoSession("https")
    for method in ("GET", "POST", "DELETE", "HEAD"):
        with pytest.raises(ts.ClearTextRefused, match="process-forwarded"):
            session.request(method, "http://trino/v1/statement/1")
    assert explain_error(ts.ClearTextRefused("x"))["kind"] == "unavailable"


def test_a_page_past_the_bound_is_refused_compressed_or_not():
    def big(handler):
        body = gzip.compress(b'{"id": "' + b" " * (3 << 20) + b'"}')
        handler.answer(body, headers=[("Content-Encoding", "gzip")])

    out, _ = asked(Coordinator([big]), trino_max_page_bytes=2 << 20, query_timeout_seconds=10.0)
    assert isinstance(out, ts.PageTooLarge) and "TRINO_MAX_PAGE_BYTES" in str(out)
    assert explain_error(out)["kind"] == "invalid_argument"


def test_large_pages_are_read_by_two_queries_at_once_and_their_places_come_back(monkeypatch):
    monkeypatch.setattr(ts, "BIG_PAGE_BYTES", 1000)
    places = threading.BoundedSemaphore(1)
    monkeypatch.setattr(ts, "_big", places)
    page = {"columns": [VARCHAR], "data": [["x" * 100_000]]}
    assert places.acquire()
    out, _ = asked(Coordinator([page, page]), query_timeout_seconds=0.6)
    assert isinstance(out, TimeoutError), "no place came free within the budget"
    places.release()
    out, _ = asked(Coordinator([page, page]), query_timeout_seconds=10.0)
    assert out["row_count"] == 2
    assert places.acquire(blocking=False), "the place was given back"


def test_trino_is_asked_for_small_pages_by_the_direct_protocol():
    seen = Coordinator([{"columns": [VARCHAR], "data": [["x"]]}])
    asked(seen)
    _, path, headers = seen.gets[0]
    assert path.endswith("?targetResultSize=1MB")
    assert "X-Trino-Query-Data-Encoding" not in headers
    assert ts.TrinoSession().request  # a session without a budget nor https has no bound to check


def test_a_body_an_authentication_already_read_is_kept():
    with serving(Coordinator([{}])) as port:
        session = ts.TrinoSession()
        session.hooks["response"].append(lambda r, **kw: r.content and None)
        assert session.get(f"http://127.0.0.1:{port}/v1/statement/0").json()["id"] == "q_1"


def test_reading_stops_once_the_answer_is_full():
    """A hundred rows of 1 MB for an answer of 100 kB: a few pages are read, and the answer is
    what it would be had they all been."""
    row = ["é" * 500_000]
    wide = Coordinator([{"columns": [VARCHAR], "data": [row]}], loop=True)
    out, _ = asked(wide, size=100_000, max_rows=1000, query_timeout_seconds=20.0)
    assert out["truncated"] is True and len(wide.gets) < 200
    text, done = bound_result(out, 4000, 100_000)
    whole, expected = bound_result({**out, "rows": [row] * 120}, 4000, 100_000)
    assert done == expected == {"rows": 4, "reason": "bytes"} and text == whole


def test_data_keeps_what_pythons_types_lose():
    columns = [
        column("t", "timestamp", {"kind": "LONG", "value": 9}),
        column("d", "date"),
        column("x", "double"),
        column("b", "varbinary"),
    ]
    data = [
        ["2024-12-31 23:59:59.999999999", "+10000-01-01", "NaN", "AP8="],
        ["2024-01-01 00:00:00.000", "-0044-03-15", 1.5, None],
    ]
    out, _ = asked(Coordinator([{"columns": columns, "data": data}]))
    assert json.loads(json.dumps(out["rows"], allow_nan=False)) == [
        ["2024-12-31T23:59:59.999999999", "+10000-01-01", "NaN", "00ff"],
        ["2024-01-01T00:00:00", "-0044-03-15", 1.5, None],
    ]


def test_a_statement_the_server_builds_keeps_pythons_values():
    page = {"columns": [column("d", "date")], "data": [["2024-01-01"]]}
    out, _ = asked(Coordinator([page]), data=False)
    assert out["rows"] == [[dt.date(2024, 1, 1)]]


@pytest.mark.parametrize(
    "value",
    [
        list(range(5000)),
        [["ab"] * 10] * 500,
        {f"k{i}": [i, "x" * 30] for i in range(400)},
        {"a": {"b": ["y" * 9000]}, "c": 1},
        ["z" * 9000, 2],
        [None, True, 1.5, 12345678901234567890, "é"] * 300,
    ],
)
@pytest.mark.parametrize("clean", [False, True])
def test_a_shortened_value_gives_the_same_cell(value, clean):
    """What is left out of a nested value is past what the answer shows."""
    limit = 200
    kept, _ = shortened(value, 4 * limit + 2)
    assert len(json.dumps(kept)) < len(json.dumps(value))
    answers = [
        bound_result(
            {"columns": ["v"], "rows": [[v]], "row_count": 1, "truncated": False},
            limit,
            1 << 20,
            clean_cells=clean,
        )
        for v in (value, kept)
    ]
    assert answers[0] == answers[1]


@pytest.mark.parametrize("value", [[1, [2, {"a": "b"}]], {"k": None}, "text", 3, 2.5, None, [], {}])
def test_a_short_value_is_kept_as_it_is(value):
    assert shortened(value, 100)[0] is value


def test_a_query_answered_is_proof_enough_for_the_probe():
    """A server in use sends Trino no probe: its queries prove that Trino answers."""
    import asyncio

    from akko_mcp_trino.health import READY, ReadinessProbe

    class _Trino:
        answered_at, pings = None, 0

        def ping(self, timeout):
            self.pings += 1

    now, client = [100.0], _Trino()
    probe = ReadinessProbe(client, 1, 5, clock=lambda: now[0], keep_seconds=60)
    client.answered_at = 90.0
    assert asyncio.run(probe.check())[0] == READY and client.pings == 0
    now[0] = 151.0
    asyncio.run(probe.check())
    assert client.pings == 1, "the last answer is older than a minute"


def test_a_long_error_is_cut_and_says_so():
    said = explain_error(OSError("x" * 20_000_000))
    assert len(said["error"]) < 8100 and said["error"].endswith("(message cut)")


def test_the_new_settings_are_checked():
    wrong = core_config(trino_max_page_bytes=1000, trino_cancel_timeout=0)
    said = " ".join(wrong.problems())
    assert "TRINO_MAX_PAGE_BYTES" in said and "TRINO_CANCEL_TIMEOUT_SECONDS" in said
