"""The settings the Okta and Entra ID page gives start the server and verify such tokens.

The bash blocks of docs/en and docs/fr/identity-providers.md are read as they are: ``--check``
accepts them, a token shaped as the provider's documentation says names its user, its client
and its scopes, and the tokens the page says are refused are refused.
"""

from __future__ import annotations

import pathlib
import re
import string
import time

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from akko_mcp_trino.__main__ import check_config
from akko_mcp_trino.auth import build_auth
from akko_mcp_trino.config import Config
from akko_mcp_trino.token_exchange import TokenExchange

ROOT = pathlib.Path(__file__).resolve().parents[1]
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
TENANT, API = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
PAGES = pytest.mark.parametrize("language", ["en", "fr"])


def _page(language: str) -> str:
    return (ROOT / "docs" / language / "identity-providers.md").read_text(encoding="utf-8")


def _config(monkeypatch, language: str, block: int, **extra: str) -> Config:
    """The configuration of the page's bash block, as a shell would export it."""
    script = re.findall(r"^```bash\n(.*?)^```", _page(language), re.M | re.S)[block]
    shell: dict[str, str] = {}
    for line in filter(None, script.splitlines()):
        name, value = line.removeprefix("export ").split("=", 1)
        shell[name] = string.Template(value).substitute(shell)
        if line.startswith("export "):
            monkeypatch.setenv(name, shell[name])
    for name, value in {"TRINO_HOST": "trino", "TRINO_HTTP_SCHEME": "https", **extra}.items():
        monkeypatch.setenv(name, value)
    return Config.from_env()


def _verify(config: Config, **claims):
    provider = build_auth(config)
    signing_key = type("K", (), {"key": KEY.public_key()})()
    provider._client = type("J", (), {"get_signing_key_from_jwt": lambda *_: signing_key})()
    token = pyjwt.encode({"exp": int(time.time()) + 600, **claims}, KEY, algorithm="RS256")
    return provider.verify({"authorization": f"Bearer {token}"})


OKTA = {
    "iss": "https://example.okta.com/oauth2/aus1mcp",
    "aud": "https://mcp.example.com/mcp",
    "sub": "00u1",
    "uid": "00u1",
    "cid": "0oa2host",
    "scp": ["trino.read"],
    "trino_user": "alice@example.com",
}
ENTRA = {
    "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
    "aud": API,
    "sub": "pairwise",
    "oid": "33333333-3333-3333-3333-333333333333",
    "azp": "host-app",
    "scp": "trino.read",
    "ver": "2.0",
    "preferred_username": "alice@example.com",
}


@PAGES
def test_the_okta_settings_verify_an_okta_token_and_exchange_it_for_trino(
    monkeypatch, capsys, language
):
    config = _config(monkeypatch, language, 0, TRINO_TOKEN_EXCHANGE_CLIENT_SECRET="s")
    assert check_config(config) == 0, capsys.readouterr()
    who = _verify(config, **OKTA)
    assert (who.subject, who.client_id, who.scopes) == (
        "alice@example.com",
        "0oa2host",
        ("trino.read",),
    )
    for wrong in ({"iss": "https://example.okta.com"}, {"aud": "trino"}, {"trino_user": None}):
        assert _verify(config, **{**OKTA, **wrong}) is None

    sent = {}

    def post(url, **kwargs):
        sent.update(url=url, **kwargs)
        answer = {"access_token": "for-trino", "expires_in": 300}
        return type("R", (), {"status_code": 200, "json": lambda _: answer})()

    assert TokenExchange(config, post=post).token_for("callers") == "for-trino"
    assert sent["url"] == "https://example.okta.com/oauth2/aus2trino/v1/token"
    assert (sent["data"]["audience"], sent["data"]["scope"]) == ("trino", "trino.read")


@PAGES
def test_the_entra_settings_verify_a_v2_token_and_refuse_the_others(
    monkeypatch, capsys, tmp_path, language
):
    files = {}
    for name in ("TRINO_CLIENT_CERT", "TRINO_CLIENT_KEY"):
        (tmp_path / name).write_text("x", encoding="utf-8")
        files[name] = str(tmp_path / name)
    config = _config(monkeypatch, language, 1, **files)
    assert config.trino_identity_mode == "impersonation"
    assert check_config(config) == 0, capsys.readouterr()
    who = _verify(config, **ENTRA)
    assert (who.subject, who.client_id, who.scopes) == (
        "alice@example.com",
        "host-app",
        ("trino.read",),
    )
    for wrong in (
        {"iss": f"https://sts.windows.net/{TENANT}/", "aud": f"api://{API}"},  # a v1.0 token
        {"iss": "https://login.microsoftonline.com/another-tenant/v2.0"},
        {"aud": "00000003-0000-0000-c000-000000000000"},  # a token for Microsoft Graph
        {"preferred_username": None},  # an application without a user, or no profile scope
    ):
        assert _verify(config, **{**ENTRA, **wrong}) is None


@PAGES
def test_trino_verifies_the_tokens_the_server_obtains(monkeypatch, language):
    """Trino's properties name the issuer, the audience and the claim of the second token."""
    config = _config(monkeypatch, language, 0)
    block = re.search(r"^```properties\n(.*?)^```", _page(language), re.M | re.S)
    trino = dict(line.split("=", 1) for line in block.group(1).splitlines())
    jwt = "http-server.authentication.jwt."
    issuer = trino[jwt + "required-issuer"]
    assert config.token_exchange_url == f"{issuer}/v1/token"
    assert trino[jwt + "key-file"] == f"{issuer}/v1/keys"
    assert trino[jwt + "required-audience"] == config.token_exchange_audience
    assert trino[jwt + "principal-field"] == config.jwt_user_claim
