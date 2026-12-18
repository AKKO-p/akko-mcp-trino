"""A session opened under one credential never serves another: a gateway session cookie
lives on after its password or token is changed or revoked, so the client drops it the
moment the credential it was opened with is no longer the one in use."""

import asyncio
import base64
import os
import time
from collections.abc import Callable

import httpx
from akko_mcp_trino.context import TableRef
from atlas_replay import ATLAS, FakeAtlas, transport
from fake_spnego import install

from akko_mcp_trino_atlas import AtlasProvider
from akko_mcp_trino_atlas.client import client_options
from akko_mcp_trino_atlas.settings import read_settings

CLUSTERS = '{"lake": "primary"}'
GATEWAY_COOKIE = "GATEWAYSESSION"


class Gateway:
    """A gateway in front of Atlas: a request with one of its session cookies passes,
    whatever its credentials say, as long as the session lives; a request without one opens
    a new session. Each request is noted with the cookie and the credentials it carried."""

    def __init__(self) -> None:
        self.atlas = FakeAtlas("atlas-2.4")
        self.sessions = 0
        self.seen: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        cookie = request.headers.get("cookie", "")
        self.seen.append((cookie, request.headers.get("authorization", "")))
        response = self.atlas(request)
        if GATEWAY_COOKIE not in cookie:
            self.sessions += 1
            response.headers["set-cookie"] = f"{GATEWAY_COOKIE}=g{self.sessions}; Path=/; Secure"
        return response


def basic(password: str) -> str:
    return "Basic " + base64.b64encode(f"reader:{password}".encode()).decode()


def rewrite(path, text: str) -> None:
    """Write the file again, its time moved on so that its stamp changes for sure."""
    path.write_text(text, encoding="utf-8")
    later = time.time_ns() + 1_000_000_000
    os.utime(path, ns=(later, later))


def run(p: AtlasProvider, *between: Callable[[], None]) -> None:
    """One call, then each action of ``between`` followed by one call."""
    ref = TableRef("lake", "ledger", "invoices")

    async def calls() -> None:
        try:
            await p.describe([ref], deadline=time.monotonic() + 5)
            for action in between:
                action()
                await p.describe([ref], deadline=time.monotonic() + 5)
        finally:
            await p.aclose()

    asyncio.run(calls())


def provider(gateway: Gateway, **env: str) -> AtlasProvider:
    settings = read_settings(
        {"ATLAS_URL": ATLAS, "ATLAS_CLUSTERS": CLUSTERS, "ATLAS_TABLE_TYPES": "hive_table", **env}
    )
    return AtlasProvider(settings, transport=transport(gateway))


def test_a_new_password_in_the_file_drops_the_session_opened_with_the_old_one(tmp_path):
    secret = tmp_path / "password"
    secret.write_text("old-password\n", encoding="utf-8")
    gateway = Gateway()
    p = provider(gateway, ATLAS_USER="reader", ATLAS_PASSWORD_FILE=str(secret))

    run(p, lambda: None, lambda: rewrite(secret, "new-password-2\n"), lambda: None)

    assert gateway.seen == [
        ("", basic("old-password")),
        (f"{GATEWAY_COOKIE}=g1", basic("old-password")),
        # The password changed: the old session is not sent, the new password is.
        ("", basic("new-password-2")),
        (f"{GATEWAY_COOKIE}=g2", basic("new-password-2")),
    ]


def test_a_new_knox_token_in_the_file_drops_the_session_opened_with_the_old_one(tmp_path):
    token = tmp_path / "token"
    token.write_text("token-1\n", encoding="utf-8")
    gateway = Gateway()
    p = provider(gateway, ATLAS_KNOX_TOKEN_FILE=str(token))

    run(p, lambda: None, lambda: rewrite(token, "token-22\n"), lambda: None)

    assert gateway.seen == [
        ("", "Bearer token-1"),
        (f"{GATEWAY_COOKIE}=g1", "Bearer token-1"),
        ("", "Bearer token-22"),
        (f"{GATEWAY_COOKIE}=g2", "Bearer token-22"),
    ]


def test_a_reset_drops_the_session(tmp_path):
    # The server calls reset() on SIGHUP: the account may have been changed in the
    # directory, its file unchanged.
    gateway = Gateway()
    p = provider(gateway, ATLAS_USER="reader", ATLAS_PASSWORD="same-password")

    run(p, lambda: None, p.reset, lambda: None)

    assert [cookie for cookie, _ in gateway.seen] == [
        "",
        f"{GATEWAY_COOKIE}=g1",
        "",
        f"{GATEWAY_COOKIE}=g2",
    ]
    assert {auth for _, auth in gateway.seen} == {basic("same-password")}


def test_a_file_written_again_with_the_same_secret_keeps_the_session(tmp_path):
    secret = tmp_path / "password"
    secret.write_text("same-password\n", encoding="utf-8")
    gateway = Gateway()
    p = provider(gateway, ATLAS_USER="reader", ATLAS_PASSWORD_FILE=str(secret))
    before = p.credentials_stamp()

    run(p, lambda: rewrite(secret, "same-password\n"))

    assert p.credentials_stamp() != before  # the file was read again
    assert gateway.seen == [
        ("", basic("same-password")),
        (f"{GATEWAY_COOKIE}=g1", basic("same-password")),
    ]
    assert gateway.sessions == 1


def test_a_session_answered_after_the_change_is_not_kept(tmp_path):
    # The password changes while a request sent with the old one is under way: the cookie
    # its answer sets belongs to the old password and is never sent.
    secret = tmp_path / "password"
    secret.write_text("old-password\n", encoding="utf-8")
    gateway = Gateway()

    def rotating(request: httpx.Request) -> httpx.Response:
        if not gateway.seen:
            rewrite(secret, "new-password-2\n")
        return gateway(request)

    settings = read_settings(
        {
            "ATLAS_URL": ATLAS,
            "ATLAS_CLUSTERS": CLUSTERS,
            "ATLAS_TABLE_TYPES": "hive_table",
            "ATLAS_USER": "reader",
            "ATLAS_PASSWORD_FILE": str(secret),
        }
    )
    run(AtlasProvider(settings, transport=transport(rotating)), lambda: None, lambda: None)

    assert gateway.seen == [
        ("", basic("old-password")),
        ("", basic("new-password-2")),
        (f"{GATEWAY_COOKIE}=g2", basic("new-password-2")),
    ]


def test_a_reset_during_a_request_does_not_keep_its_session():
    gateway = Gateway()
    holder: list[AtlasProvider] = []

    def resetting(request: httpx.Request) -> httpx.Response:
        if not gateway.seen:
            holder[0].reset()
        return gateway(request)

    settings = read_settings(
        {
            "ATLAS_URL": ATLAS,
            "ATLAS_CLUSTERS": CLUSTERS,
            "ATLAS_TABLE_TYPES": "hive_table",
            "ATLAS_USER": "reader",
            "ATLAS_PASSWORD": "same-password",
        }
    )
    holder.append(AtlasProvider(settings, transport=transport(resetting)))
    run(holder[0], lambda: None, lambda: None)

    assert [cookie for cookie, _ in gateway.seen] == ["", "", f"{GATEWAY_COOKIE}=g2"]


def test_a_new_keytab_drops_the_session_opened_with_the_old_one(tmp_path, monkeypatch):
    fake = install(monkeypatch)
    keytab = tmp_path / "reader.keytab"
    keytab.write_bytes(b"keytab-1")
    gateway = Gateway()
    p = provider(gateway, ATLAS_AUTH="kerberos", ATLAS_PRINCIPAL="r", ATLAS_KEYTAB=str(keytab))

    def new_keytab() -> None:
        keytab.write_bytes(b"keytab-22")
        later = time.time_ns() + 1_000_000_000
        os.utime(keytab, ns=(later, later))

    run(p, lambda: None, new_keytab, lambda: None)

    assert [cookie for cookie, _ in gateway.seen] == [
        "",
        f"{GATEWAY_COOKIE}=g1",
        "",
        f"{GATEWAY_COOKIE}=g2",
    ]
    assert fake.contexts == []  # the fake Atlas never asks to negotiate


def test_the_http_client_keeps_no_cookie_of_its_own():
    # Only the jar of the credential in use holds a session; the client's own keeps nothing.
    settings = read_settings(
        {"ATLAS_URL": ATLAS, "ATLAS_CLUSTERS": CLUSTERS, "ATLAS_USER": "r", "ATLAS_PASSWORD": "p"}
    )
    client = httpx.Client(cookies=client_options(settings)["cookies"])
    client.cookies.set(GATEWAY_COOKIE, "g1", domain="atlas-a")
    assert not client.cookies
    client.close()
