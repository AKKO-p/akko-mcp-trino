"""akko_mcp_trino.bounded_http against real sockets: an identity provider that sends one byte
from time to time, or without end, costs the deadline, whatever it was sending."""

import contextlib
import datetime
import ipaddress
import re
import socket
import ssl
import threading
import time
import urllib.error

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from akko_mcp_trino import bounded_http
from akko_mcp_trino.bounded_http import AnswerTooLarge, Deadline, post_form, read_json

HEADERS = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"


@contextlib.contextmanager
def serving(answer, tls=None):
    """The port of a server that hands each connection to ``answer(connection, request)``."""
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def one(connection):
        with contextlib.suppress(OSError):
            if tls is not None:
                connection = tls.wrap_socket(connection, server_side=True)
            request = connection.recv(65536)
            length = re.search(rb"content-length: (\d+)", request, re.IGNORECASE)
            while length and len(request.partition(b"\r\n\r\n")[2]) < int(length[1]):
                request += connection.recv(65536)  # the body may come after the headers
            answer(connection, request, stop)
        connection.close()

    def accept():
        with contextlib.suppress(OSError):
            while True:
                threading.Thread(target=one, args=(listener.accept()[0],), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        listener.close()


def drip(connection, stop):
    """One space every 20 ms, until the other side leaves."""
    while not stop.wait(0.02):
        connection.sendall(b" ")


def slow_body(connection, _request, stop):
    connection.sendall(HEADERS + b"\r\n{}")
    drip(connection, stop)


def slow_headers(connection, _request, stop):
    connection.sendall(HEADERS + b"X-Slow: ")
    drip(connection, stop)


def said(status, body, headers=b""):
    def answer(connection, _request, _stop):
        connection.sendall(
            b"HTTP/1.1 %s\r\nContent-Length: %d\r\n%s\r\n%s" % (status, len(body), headers, body)
        )

    return answer


def _post(url, verify=True, timeout=5.0):
    return post_form(url, data={"a": "b"}, auth=("c", "s"), verify=verify, timeout=timeout)


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    """A server's TLS context for 127.0.0.1, and the file of its certificate."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "idp.test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    folder = tmp_path_factory.mktemp("tls")
    (folder / "cert.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (folder / "key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "cert.pem", folder / "key.pem")
    return context, str(folder / "cert.pem")


@pytest.mark.parametrize("slow", [slow_body, slow_headers])
@pytest.mark.parametrize("over_tls", [False, True])
def test_an_answer_sent_byte_by_byte_ends_at_the_deadline(monkeypatch, certificate, slow, over_tls):
    """The timeout of the HTTP clients is for each read: both waited without end. The thread
    that reads ends too: nothing is left behind."""
    context, path = certificate
    monkeypatch.setenv("SSL_CERT_FILE", path)
    scheme = "https" if over_tls else "http"
    with serving(slow, context if over_tls else None) as port:
        url = f"{scheme}://127.0.0.1:{port}/x"
        for exchange in (lambda: read_json(url, 0.3), lambda: _post(url, path, 0.3)):
            begin = time.monotonic()
            with pytest.raises(TimeoutError, match="no complete answer within 0.3 s"):
                exchange()
            assert time.monotonic() - begin < 2


def test_an_answer_past_the_size_is_not_read_further(monkeypatch):
    monkeypatch.setattr(bounded_http, "MAX_ANSWER_BYTES", 1000)

    def endless(connection, _request, stop):
        connection.sendall(HEADERS + b"\r\n")
        while not stop.is_set():
            connection.sendall(b" " * 1000)

    with serving(endless) as port:
        url = f"http://127.0.0.1:{port}/x"
        for exchange in (lambda: read_json(url, 5), lambda: _post(url)):
            with pytest.raises(AnswerTooLarge, match="larger than 1000 bytes"):
                exchange()


def test_a_document_is_read_over_https_with_the_system_authorities(monkeypatch, certificate):
    context, path = certificate
    with serving(said(b"200 OK", b'{"keys": []}'), context) as port:
        url = f"https://127.0.0.1:{port}/x"
        with pytest.raises(urllib.error.URLError):
            read_json(url, 5)
        monkeypatch.setenv("SSL_CERT_FILE", path)
        assert read_json(url, 5) == {"keys": []}


def test_an_error_or_a_redirect_is_not_a_document():
    for status, headers in (
        (b"500 Oops", b""),
        (b"302 Found", b"Location: http://127.0.0.1:1/elsewhere\r\n"),
    ):
        with serving(said(status, b"{}", headers)) as port:
            with pytest.raises(urllib.error.HTTPError) as refused:
                read_json(f"http://127.0.0.1:{port}/x", 5)
            assert refused.value.code == int(status[:3])


def test_a_form_is_posted_with_basic_authentication_and_any_status_is_returned():
    seen = []

    def answer(connection, request, stop):
        seen.append(request)
        said(b"400 Bad Request", b'{"error": "invalid_grant"}')(connection, request, stop)

    with serving(answer) as port:
        response = _post(f"http://127.0.0.1:{port}/token", timeout=None)
    assert (response.status_code, response.json()) == (400, {"error": "invalid_grant"})
    assert seen[0].startswith(b"POST /token HTTP/1.1\r\n") and seen[0].endswith(b"\r\n\r\na=b")
    assert httpx.BasicAuth("c", "s")._auth_header.encode() in seen[0]


def test_a_socket_opened_past_the_deadline_is_shut_down_at_once():
    """A connection that took the whole time, or a socket its TLS wrapper replaced."""
    ours, theirs = socket.socketpair()
    with theirs:
        with pytest.raises(TimeoutError):
            with Deadline(60) as deadline:
                deadline.cut()
                deadline.watch(ours)
                theirs.settimeout(5)
                assert theirs.recv(1) == b""
                ours.close()
                deadline.cut()  # already closed: nothing to do, no error
