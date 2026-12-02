"""Shared test fixtures and configuration for the younit test suite.

Unit tests in tests/unit/ use respx to mock all HTTP traffic.
No real API calls are made in unit tests.
"""

from __future__ import annotations

import pathlib

import httpx
import pytest
import respx

from younit.config import _TOKEN_URL, Settings
from younit.http import shared_ssl_context

# ---------------------------------------------------------------------------
# Constants / canned response data
# ---------------------------------------------------------------------------

FAKE_CLIENT_TOKEN = "fake-client-jwt-token"
FAKE_API_KEY = "test-api-key"
FAKE_TRADING_ID = "test-trading-id"
FAKE_BASE_URL = "https://api.efg-one.test"
TOKEN_URL = _TOKEN_URL

CLIENT_TOKEN_RESPONSE = {
    "accessToken": FAKE_CLIENT_TOKEN,
    "tokenType": "Bearer",
    "expiresIn": 86400,
}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_working_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
    """Run every test from an empty directory so a developer's real .env is never read."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _no_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip the sleep between retries. The number of retries is unchanged."""
    monkeypatch.setattr("younit.http._RETRY_BACKOFF_BASE", 0)


@pytest.fixture
def settings() -> Settings:
    """Minimal Settings instance for testing."""
    return Settings(
        trading_id=FAKE_TRADING_ID,
        api_key=FAKE_API_KEY,
    )


@pytest.fixture
def mock_http() -> httpx.Client:
    """A real httpx.Client instance for use in mocked tests."""
    return httpx.Client(verify=shared_ssl_context())


@pytest.fixture
def auth_routes(respx_mock: respx.MockRouter) -> respx.MockRouter:
    """Pre-configure auth endpoints on the respx mock router."""
    respx_mock.post(TOKEN_URL).mock(return_value=httpx.Response(200, json=CLIENT_TOKEN_RESPONSE))
    return respx_mock
