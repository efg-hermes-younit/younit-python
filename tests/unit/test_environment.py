"""Internal Environment: one code-only switch for the API, token and streaming URLs."""

from __future__ import annotations

import json
import logging
import ssl
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import conftest as conf
import httpx
import pytest
import respx
import structlog

from younit import config
from younit._environment import PRODUCTION, Environment
from younit.client import Client
from younit.config import Settings
from younit.exceptions import ConfigError

STAGING = Environment(
    "staging",
    "https://api.staging.test/",
    "https://auth.staging.test/api/public-keys/token",
    "https://stream.staging.test/",
)


def _client(**kwargs: Any) -> Client:
    return Client(
        trading_id=conf.FAKE_TRADING_ID,
        api_key=conf.FAKE_API_KEY,
        lazy_auth=True,
        lazy_symbols=True,
        **kwargs,
    )


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    structlog.reset_defaults()


class _FakeLSClient:
    def __init__(self, url: str, adapter: str) -> None:
        self.url = url
        self.connectionDetails = MagicMock()
        self._listeners: list[Any] = []

    def addListener(self, listener: Any) -> None:  # noqa: N802
        self._listeners.append(listener)

    def connect(self) -> None:
        for listener in self._listeners:
            listener.onStatusChange("CONNECTED:WS-STREAMING")

    def disconnect(self) -> None:
        pass


class TestProductionDefault:
    def test_production_uses_the_config_constants(self) -> None:
        assert PRODUCTION.api_base_url == config._BASE_URL
        assert PRODUCTION.token_url == config._TOKEN_URL
        assert PRODUCTION.streaming_url == config._STREAMING_URL

    def test_default_client_uses_production_for_all_urls(self) -> None:
        client = _client()
        try:
            assert client._environment == PRODUCTION
            assert client._base_url == config._BASE_URL
            assert client._auth._token_url == config._TOKEN_URL
            assert client.streaming._streaming_url == config._STREAMING_URL
        finally:
            client.close()

    def test_base_url_override_keeps_token_and_streaming_on_production(self) -> None:
        client = _client(_base_url_override=conf.FAKE_BASE_URL)
        try:
            assert client._base_url == conf.FAKE_BASE_URL
            assert client._auth._token_url == config._TOKEN_URL
            assert client.streaming._streaming_url == config._STREAMING_URL
        finally:
            client.close()

    @pytest.mark.parametrize("name", ["EFG_ENVIRONMENT", "EFG_BASE_URL", "EFG_API_BASE_URL"])
    def test_environment_variables_do_not_select_an_environment(
        self, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        monkeypatch.setenv(name, "https://api.staging.test")
        monkeypatch.setenv("EFG_TOKEN_URL", "https://auth.staging.test/token")
        monkeypatch.setenv("EFG_STREAMING_URL", "https://stream.staging.test/")
        client = _client()
        try:
            assert client._environment == PRODUCTION
            assert client._base_url == config._BASE_URL
            assert client._auth._token_url == config._TOKEN_URL
            assert client.streaming._streaming_url == config._STREAMING_URL
        finally:
            client.close()
        assert not {"environment", "base_url", "token_url"} & set(Settings.model_fields)


class TestValidation:
    @pytest.mark.parametrize(
        "url",
        [
            "https://api.staging.test",
            "http://localhost:8080",
            "http://127.0.0.1:8080",
            "https://localhost",
        ],
    )
    def test_accepted_urls(self, url: str) -> None:
        env = Environment("x", url, url + "/token", url + "/")
        assert env.api_base_url == url

    @pytest.mark.parametrize("field", ["api_base_url", "token_url", "streaming_url"])
    @pytest.mark.parametrize("url", ["http://api.staging.test", "ftp://localhost", "localhost"])
    def test_rejected_urls(self, field: str, url: str) -> None:
        urls = {
            "api_base_url": "https://api.staging.test",
            "token_url": "https://api.staging.test/token",
            "streaming_url": "https://stream.staging.test/",
            field: url,
        }
        with pytest.raises(ConfigError, match=field):
            Environment("bad", **urls)

    def test_trailing_slash_is_stripped_from_api_base_url(self) -> None:
        assert STAGING.api_base_url == "https://api.staging.test"
        assert STAGING.streaming_url == "https://stream.staging.test/"

    def test_environment_is_frozen(self) -> None:
        with pytest.raises(AttributeError):
            STAGING.api_base_url = "https://other.test"  # type: ignore[misc]


class TestClientWithEnvironment:
    def test_rejects_both_environment_and_base_url_override(self) -> None:
        with pytest.raises(ConfigError, match="not both"):
            _client(_environment=STAGING, _base_url_override=conf.FAKE_BASE_URL)

    def test_token_and_api_calls_go_to_the_environment(self, respx_mock: respx.MockRouter) -> None:
        token = respx_mock.post(STAGING.token_url).respond(200, json=conf.CLIENT_TOKEN_RESPONSE)
        order = respx_mock.get(f"{STAGING.api_base_url}/api/v1/orders/7/info").respond(
            200, json={"data": None}
        )
        client = _client(_environment=STAGING)
        try:
            client.get_order(7)
        finally:
            client.close()
        assert token.call_count == 1
        assert order.call_count == 1
        hosts = {call.request.url.host for call in respx_mock.calls}
        assert hosts == {"auth.staging.test", "api.staging.test"}

    def test_streaming_connects_to_the_environment(self, respx_mock: respx.MockRouter) -> None:
        respx_mock.post(STAGING.token_url).respond(200, json=conf.CLIENT_TOKEN_RESPONSE)
        fake_module = MagicMock(LightstreamerClient=_FakeLSClient)
        client = _client(_environment=STAGING)
        try:
            with patch.dict(
                "sys.modules", {"lightstreamer": MagicMock(), "lightstreamer.client": fake_module}
            ):
                client.streaming.connect()
            assert client.streaming._ls_client.url == STAGING.streaming_url
        finally:
            client.close()


class TestLogging:
    @staticmethod
    def _warnings(err: str) -> list[dict[str, Any]]:
        events = [json.loads(line) for line in err.splitlines() if line.startswith("{")]
        return [e for e in events if e.get("event") == "non_production_environment"]

    def test_warns_once_for_non_production(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("EFG_LOG_LEVEL", "INFO")
        _client(_environment=STAGING).close()
        warnings = self._warnings(capsys.readouterr().err)
        assert len(warnings) == 1
        assert warnings[0]["level"] == "warning"
        assert warnings[0]["name"] == "staging"
        assert warnings[0]["api_url"] == STAGING.api_base_url
        assert warnings[0]["token_url"] == STAGING.token_url
        assert warnings[0]["streaming_url"] == STAGING.streaming_url
        assert "***REDACTED***" not in warnings[0].values()

    def test_no_warning_for_production(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setenv("EFG_LOG_LEVEL", "INFO")
        _client().close()
        _client(_environment=PRODUCTION).close()
        assert self._warnings(capsys.readouterr().err) == []


class TestTls:
    """Pinning was removed 2026-09-13; every client uses standard verification."""

    @staticmethod
    def _ssl_context(client: Client) -> ssl.SSLContext:
        transport = client._http._transport
        assert isinstance(transport, httpx.HTTPTransport)
        return transport._pool._ssl_context  # type: ignore[no-any-return]

    @pytest.mark.parametrize("environment", [None, STAGING])
    def test_certificates_and_hostnames_are_verified(self, environment: Environment | None) -> None:
        client = _client(_environment=environment)
        try:
            context = self._ssl_context(client)
            assert context.verify_mode == ssl.CERT_REQUIRED
            assert context.check_hostname is True
        finally:
            client.close()
