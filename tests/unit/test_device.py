"""Device enrollment and the signed trading login (contract v0.1.0).

The server is mocked with respx and the signer with an in-process fake object.
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import conftest as conf
import httpx
import pytest
import respx
import structlog
import structlog.testing

from younit import _device, _state
from younit._device import ENROLL_PATH, SIGNED_LOGIN_PATH
from younit._environment import Environment
from younit.client import Client
from younit.exceptions import (
    APIError,
    BadRequest,
    DeviceBindingError,
    DeviceNotEnrolled,
    DeviceRejected,
    ElevationDeclined,
    EnrollmentError,
    EnrollmentExpired,
    EnrollmentRateLimited,
    Forbidden,
    InvalidCredentials,
    NoSecurityChip,
    ServerError,
    TradingAuthError,
    Unauthorized,
)

API = "https://api.binding.test"
ENV = Environment(
    "binding-test", API, "https://auth.binding.test/token", "https://stream.binding.test/"
)
ENROLL_URL = f"{API}{ENROLL_PATH}"
LOGIN_URL = f"{API}{SIGNED_LOGIN_PATH}"

DEVICE_ID = "dGhpcy1pcy1hLWZha2UtZGV2aWNlLWlkLTQzLWNoYXJz"
ENROLLMENT_ID = "fake-enrollment-id-7f3a"
CHALLENGE = base64.b64encode(b'{"credential":"AA==","secret":"AA=="}').decode()
ACTIVATION = base64.b64encode(b"fake-32-byte-activation-secret!!").decode()
ACCESS_TOKEN = "fake-trading-access-token-9c1d"
NOW = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)

KEY = {
    "created": True,
    "public_jwk": {"kty": "EC", "crv": "P-256", "x": "fake-x", "y": "fake-y"},
    "thumbprint": DEVICE_ID,
    "device_name": "FAKE-PC",
    "platform": "windows/amd64",
    "backend": "fake",
    "attestation": {"format": "tpm", "ek_public": "AAAA", "ak": {}, "key_certification": {}},
}
EMPTY_BODY_HASH = base64.urlsafe_b64encode(hashlib.sha256(b"{}").digest()).rstrip(b"=").decode()
SIGNATURE_HEADERS = {
    "X-Device-Id": DEVICE_ID,
    "X-Timestamp": "1793000000",
    "X-Request-ID": "3f2b6c1e-8a4d-4f0b-9c7e-1d2a3b4c5d6e",
    "X-Content-SHA256": EMPTY_BODY_HASH,
    "X-Signature": "fake-signature-value",
}
TOKEN_ANSWER = {"access_token": ACCESS_TOKEN, "token_type": "Bearer", "expires_in": 300}
CHALLENGE_ANSWER = {
    "status": "challenge",
    "enrollment_id": ENROLLMENT_ID,
    "device_id": DEVICE_ID,
    "challenge": CHALLENGE,
}
ALREADY_ANSWER = {"status": "already_enrolled", "device_id": DEVICE_ID}
# EFG response style, as answered by staging (contract 0.1.0 in EFG's envelope).
EFG_CHALLENGE_ANSWER = {
    "data": {
        "status": "pending",
        "enrollmentId": ENROLLMENT_ID,
        "deviceId": DEVICE_ID,
        "challenge": CHALLENGE,
    },
    "messages": None,
}
EFG_ALREADY_ANSWER = {"data": {"status": "enrolled", "deviceId": DEVICE_ID}, "messages": None}
EFG_SUCCESS_ANSWER = {
    "data": {
        "status": "success",
        "enrollmentId": ENROLLMENT_ID,
        "deviceId": DEVICE_ID,
        "challenge": CHALLENGE,
    },
    "messages": None,
}
# Staging, device already active for the same client: empty challenge, still an enrollmentId.
EFG_ALREADY_ACTIVE_ANSWER = {
    "data": {
        "status": "success",
        "challenge": "",
        "enrollmentId": "3f2b6c1e-8a4d-4f0b-9c7e-1d2a3b4c5d6e",
        "deviceId": DEVICE_ID,
    },
    "messages": None,
}
EFG_TOKEN_ANSWER = {
    "data": {"accessToken": ACCESS_TOKEN, "tokenType": "Bearer", "expiresIn": 300},
    "messages": None,
}
STAGING_DEVICE_ENROLLED = "the device is already enrolled"
STAGING_USER_HAS_DEVICE = "the user already has a device binded"
STAGING_BAD_SIGNATURE = "the request signature could not be verified"
SECRETS = (conf.FAKE_API_KEY, ACTIVATION, ACCESS_TOKEN, "fake-signature-value", CHALLENGE)
SERVER_NOT_ENROLLED_MESSAGE = (
    "The server does not recognise this computer as enrolled. "
    "Call client.enroll_device() to enroll it again."
)


class FakeSigner:
    def __init__(self, chip: str = "present", key: str = "absent") -> None:
        self.chip = chip
        self.key = key
        self.calls: list[tuple[Any, ...]] = []
        self.sign_calls: list[tuple[str, str, bytes]] = []
        self.activate_error: Exception | None = None

    def status(self) -> dict[str, Any]:
        self.calls.append(("status",))
        return {"chip": self.chip, "key": self.key, "backend": "fake"}

    def register(self, new: bool = False) -> dict[str, Any]:
        self.calls.append(("register", new))
        self.key = "present"
        return dict(KEY)

    def activate(self, challenge: str) -> str:
        self.calls.append(("activate", challenge))
        if self.activate_error is not None:
            raise self.activate_error
        return ACTIVATION

    def sign_request(self, method: str, target: str, body: bytes) -> dict[str, str]:
        self.sign_calls.append((method, target, body))
        return dict(SIGNATURE_HEADERS)


@pytest.fixture(autouse=True)
def contract_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover contract 0.1.0: trading token from the signed login."""
    monkeypatch.setattr(_device, "TOKEN_MODE", "trading")
    monkeypatch.setattr(_device, "ACTIVATION", "login")


@pytest.fixture(autouse=True)
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "younit-state"
    path.mkdir()
    monkeypatch.setattr(_state, "state_dir", lambda: path)
    return path


@pytest.fixture
def signer() -> FakeSigner:
    return FakeSigner()


@pytest.fixture
def client(signer: FakeSigner) -> Any:
    c = Client(
        trading_id=conf.FAKE_TRADING_ID,
        api_key=conf.FAKE_API_KEY,
        lazy_auth=True,
        lazy_symbols=True,
        _environment=ENV,
        _signer=signer,  # type: ignore[arg-type]
    )
    c._device._now = lambda: NOW
    yield c
    c.close()


def _state_text(state_dir: Path) -> str:
    path = state_dir / "device.json"
    return path.read_text("utf-8") if path.exists() else ""


def _entry(state_dir: Path) -> dict[str, Any]:
    text = _state_text(state_dir)
    return json.loads(text).get(conf.FAKE_TRADING_ID, {}) if text else {}


def _seed(state_dir: Path, **entry: Any) -> None:
    (state_dir / "device.json").write_text(json.dumps({conf.FAKE_TRADING_ID: entry}), "utf-8")


def _error(status: int, code: str, message: str = "server says no") -> httpx.Response:
    return httpx.Response(status, json={"error": code, "message": message})


def _efg_error(status: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"data": {}, "messages": [message]})


class TestFirstEnrollment:
    def test_full_flow_matches_the_contract(
        self, client: Client, signer: FakeSigner, state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        login = respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)

        assert client.enroll_device() == {"device_id": DEVICE_ID, "status": "enrolled"}

        sent = enroll.calls.last.request
        assert json.loads(sent.content) == {
            "public_jwk": KEY["public_jwk"],
            "device_name": "FAKE-PC",
            "platform": "windows/amd64",
            "attestation": KEY["attestation"],
        }
        assert sent.headers["X-API-Key"] == conf.FAKE_API_KEY
        assert sent.headers["Content-Type"] == "application/json"
        assert "Authorization" not in sent.headers
        assert sent.headers["X-Server-Select"] == "real"

        first_login = login.calls.last.request
        assert first_login.content == b"{}"
        assert first_login.headers["Content-Type"] == "application/json"
        assert first_login.headers["X-API-Key"] == conf.FAKE_API_KEY
        for name, value in SIGNATURE_HEADERS.items():
            assert first_login.headers[name] == value
        assert first_login.headers["X-Enrollment-Id"] == ENROLLMENT_ID
        assert first_login.headers["X-Activation"] == ACTIVATION
        assert "Authorization" not in first_login.headers

        assert signer.calls == [("status",), ("register", False), ("activate", CHALLENGE)]
        assert signer.sign_calls == [("POST", SIGNED_LOGIN_PATH, b"{}")]

        entry = _entry(state_dir)
        assert entry["status"] == "enrolled"
        assert entry["device_id"] == DEVICE_ID
        assert entry["enrolled_at"] == NOW.isoformat()
        assert entry["attempts"] == [NOW.isoformat()]
        assert set(entry) == {"device_id", "status", "enrolled_at", "attempts"}

        assert client._trading.get_token() == ACCESS_TOKEN
        assert login.call_count == 1

    def test_secrets_never_written_to_device_json(
        self, client: Client, state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        client.enroll_device()
        text = _state_text(state_dir)
        for secret in (*SECRETS, ENROLLMENT_ID):
            assert secret not in text
        assert not list(state_dir.glob(".device-*"))

    @pytest.mark.parametrize("key", ["absent", "present"])
    def test_register_runs_once_and_never_with_new(
        self, client: Client, signer: FakeSigner, key: str, respx_mock: respx.MockRouter
    ) -> None:
        signer.key = key
        respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        client.enroll_device()
        assert [c for c in signer.calls if c[0] == "register"] == [("register", False)]

    @pytest.mark.parametrize(("chip", "error"), [("not_found", NoSecurityChip)])
    def test_missing_chip_stops_before_the_server(
        self, client: Client, signer: FakeSigner, chip: str, error: type[Exception]
    ) -> None:
        signer.chip = chip
        with pytest.raises(error):
            client.enroll_device()
        assert signer.calls == [("status",)]


class TestAlreadyEnrolled:
    def test_logs_in_without_enrollment_headers(
        self, client: Client, signer: FakeSigner, state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=ALREADY_ANSWER)
        login = respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)

        assert client.enroll_device() == {"device_id": DEVICE_ID, "status": "enrolled"}

        sent = login.calls.last.request
        assert "X-Enrollment-Id" not in sent.headers
        assert "X-Activation" not in sent.headers
        assert sent.content == b"{}"
        assert not [c for c in signer.calls if c[0] == "activate"]
        entry = _entry(state_dir)
        assert entry["status"] == "enrolled"
        assert entry["attempts"] == []  # contract rule 7: does not count


class TestEnrollmentExpired:
    def test_restarts_once_then_succeeds(
        self,
        client: Client,
        signer: FakeSigner,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        login = respx_mock.post(LOGIN_URL).mock(
            side_effect=[_error(400, "enrollment_expired"), httpx.Response(200, json=TOKEN_ANSWER)]
        )
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_device, "_log", structlog.get_logger("younit._device"))
            client.enroll_device()
        assert enroll.call_count == 2
        assert login.call_count == 2
        assert [c for c in signer.calls if c[0] == "activate"] == [("activate", CHALLENGE)] * 2
        assert any(
            e["event"] == "device_enrollment_expired_restarting" and e["log_level"] == "warning"
            for e in logs
        )
        assert _entry(state_dir)["status"] == "enrolled"

    def test_gives_up_after_one_restart(
        self, client: Client, state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        respx_mock.post(LOGIN_URL).mock(return_value=_error(400, "enrollment_expired", "late"))
        with pytest.raises(EnrollmentExpired) as caught:
            client.enroll_device()
        assert caught.value.code == "enrollment_expired"
        assert caught.value.message == "late"
        assert enroll.call_count == 2
        assert "status" not in _entry(state_dir)

    def test_no_restart_when_the_rate_limit_is_reached(
        self, client: Client, state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        _seed(state_dir, attempts=[(NOW - timedelta(minutes=m)).isoformat() for m in (10, 20)])
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        respx_mock.post(LOGIN_URL).mock(return_value=_error(400, "enrollment_expired"))
        with pytest.raises(EnrollmentExpired):
            client.enroll_device()
        assert enroll.call_count == 1


class TestRateLimit:
    def test_three_attempts_in_an_hour_block_before_the_server(
        self,
        client: Client,
        signer: FakeSigner,
        state_dir: Path,
        respx_mock: respx.MockRouter,
    ) -> None:
        _seed(state_dir, attempts=[(NOW - timedelta(minutes=m)).isoformat() for m in (10, 20, 30)])
        with pytest.raises(EnrollmentRateLimited) as caught:
            client.enroll_device()
        assert not respx_mock.calls
        assert caught.value.code == "too_many_enrollments"
        assert caught.value.retry_after == pytest.approx(30 * 60)
        assert not [c for c in signer.calls if c[0] == "activate"]

    def test_attempts_older_than_an_hour_do_not_count(
        self, client: Client, state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        _seed(state_dir, attempts=[(NOW - timedelta(minutes=m)).isoformat() for m in (61, 70, 90)])
        respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        client.enroll_device()
        assert _entry(state_dir)["attempts"] == [NOW.isoformat()]

    def test_server_429_maps(self, client: Client, respx_mock: respx.MockRouter) -> None:
        respx_mock.post(ENROLL_URL).mock(return_value=_error(429, "too_many_enrollments", "wait"))
        with pytest.raises(EnrollmentRateLimited) as caught:
            client.enroll_device()
        assert caught.value.code == "too_many_enrollments"
        assert caught.value.message == "wait"


ENROLL_ERRORS = [
    (400, "attestation_rejected", EnrollmentError),
    (409, "client_has_device", DeviceRejected),
    (409, "chip_other_client", DeviceRejected),
    (401, "invalid_api_key", InvalidCredentials),
]
LOGIN_ERRORS = [
    (400, "activation_failed", EnrollmentError),
    (403, "device_other_client", DeviceRejected),
    (403, "device_revoked", DeviceRejected),
    (403, "device_not_enrolled", DeviceNotEnrolled),
    (401, "invalid_api_key", InvalidCredentials),
    (401, "signature_required", TradingAuthError),
    (401, "body_hash_mismatch", TradingAuthError),
    (401, "bad_signature", TradingAuthError),
    (401, "stale_timestamp", TradingAuthError),
    (409, "replayed_request", TradingAuthError),
    (401, "invalid_token", TradingAuthError),
    (401, "token_expired", TradingAuthError),
    (401, "token_device_mismatch", TradingAuthError),
    (401, "token_ip_mismatch", TradingAuthError),
]


class TestErrorMapping:
    @staticmethod
    def _check(caught: pytest.ExceptionInfo[Exception], code: str) -> None:
        exc = caught.value
        assert exc.code == code  # type: ignore[attr-defined]
        if isinstance(exc, DeviceNotEnrolled):
            assert exc.message == SERVER_NOT_ENROLLED_MESSAGE
            assert exc.status_code == 403
            assert "server says no" in exc.response_body
            return
        assert "server says no" in exc.message  # type: ignore[attr-defined]
        if isinstance(exc, DeviceRejected):
            assert "cannot be used" in exc.message
            assert "contact support" in exc.message
        if code == "stale_timestamp":
            assert "clock" in exc.message  # type: ignore[attr-defined]

    @pytest.mark.parametrize(("status", "code", "error"), ENROLL_ERRORS)
    def test_enroll_errors(
        self,
        client: Client,
        respx_mock: respx.MockRouter,
        status: int,
        code: str,
        error: type[Exception],
    ) -> None:
        respx_mock.post(ENROLL_URL).mock(return_value=_error(status, code))
        with pytest.raises(error) as caught:
            client.enroll_device()
        assert type(caught.value) is error
        self._check(caught, code)

    @pytest.mark.parametrize(("status", "code", "error"), LOGIN_ERRORS)
    def test_login_errors(
        self,
        client: Client,
        respx_mock: respx.MockRouter,
        status: int,
        code: str,
        error: type[Exception],
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        respx_mock.post(LOGIN_URL).mock(return_value=_error(status, code))
        with pytest.raises(error) as caught:
            client.enroll_device()
        assert type(caught.value) is error
        self._check(caught, code)

    def test_html_gateway_page_keeps_api_error(
        self, client: Client, respx_mock: respx.MockRouter
    ) -> None:
        html = "<html><title>Request Rejected</title>support ID is: 123</html>"
        respx_mock.post(ENROLL_URL).respond(200, text=html, headers={"content-type": "text/html"})
        with pytest.raises(APIError, match="gateway rejected"):
            client.enroll_device()

    def test_html_error_status_keeps_http_mapping(
        self, client: Client, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(403, text="<html></html>")
        with pytest.raises(Forbidden):
            client.enroll_device()

    def test_unknown_contract_code_falls_back_to_http_mapping(
        self, client: Client, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(ENROLL_URL).mock(return_value=_error(400, "bad_request"))
        with pytest.raises(APIError) as caught:
            client.enroll_device()
        assert not isinstance(caught.value, DeviceBindingError)


class TestResponseStyles:
    """Contract style and EFG style ({"data": {...}, "messages": [...]}) answers."""

    @pytest.mark.parametrize(
        ("enroll_answer", "token_answer"),
        [
            (CHALLENGE_ANSWER, TOKEN_ANSWER),
            (EFG_CHALLENGE_ANSWER, EFG_TOKEN_ANSWER),
            (
                {"data": {**CHALLENGE_ANSWER, "status": "Challenge"}},
                {"data": TOKEN_ANSWER},
            ),
            (
                {
                    "status": "PENDING",
                    "enrollmentId": ENROLLMENT_ID,
                    "deviceId": DEVICE_ID,
                    "challenge": CHALLENGE,
                },
                {"accessToken": ACCESS_TOKEN, "tokenType": "Bearer", "expiresIn": 300},
            ),
            (EFG_SUCCESS_ANSWER, EFG_TOKEN_ANSWER),
            (
                {
                    "data": {
                        "enrollmentId": ENROLLMENT_ID,
                        "deviceId": DEVICE_ID,
                        "challenge": CHALLENGE,
                    }
                },
                EFG_TOKEN_ANSWER,
            ),
            (
                {
                    "status": "already_enrolled",
                    "enrollment_id": ENROLLMENT_ID,
                    "device_id": DEVICE_ID,
                    "challenge": CHALLENGE,
                },
                TOKEN_ANSWER,
            ),
        ],
        ids=[
            "contract",
            "efg-staging-pending",
            "data-snake-case",
            "top-level-camel-case",
            "efg-staging-success",
            "efg-no-status",
            "challenge-fields-win-over-status",
        ],
    )
    def test_enroll_challenge(
        self,
        client: Client,
        signer: FakeSigner,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        enroll_answer: dict[str, Any],
        token_answer: dict[str, Any],
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=enroll_answer)
        login = respx_mock.post(LOGIN_URL).respond(200, json=token_answer)

        assert client.enroll_device() == {"device_id": DEVICE_ID, "status": "enrolled"}

        sent = login.calls.last.request
        assert sent.headers["X-Enrollment-Id"] == ENROLLMENT_ID
        assert sent.headers["X-Activation"] == ACTIVATION
        assert ("activate", CHALLENGE) in signer.calls
        entry = _entry(state_dir)
        assert entry["status"] == "enrolled"
        assert entry["device_id"] == DEVICE_ID
        assert client._trading.get_authorization() == f"Bearer {ACCESS_TOKEN}"

    @pytest.mark.parametrize(
        "enroll_answer",
        [
            ALREADY_ANSWER,
            EFG_ALREADY_ANSWER,
            {"data": {"status": "Already_Enrolled", "device_id": DEVICE_ID}},
            {"status": "ENROLLED", "deviceId": DEVICE_ID},
            EFG_ALREADY_ACTIVE_ANSWER,
            {"data": {"status": "Success", "deviceId": DEVICE_ID}, "messages": None},
            {
                "data": {"status": "success", "enrollmentId": ENROLLMENT_ID, "deviceId": DEVICE_ID},
                "messages": None,
            },
        ],
        ids=[
            "contract",
            "efg",
            "data-snake-case",
            "top-level-camel-case",
            "efg-staging-already-active",
            "success-without-challenge",
            "success-without-challenge-with-enrollment-id",
        ],
    )
    def test_enroll_already_enrolled(
        self,
        client: Client,
        signer: FakeSigner,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        enroll_answer: dict[str, Any],
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=enroll_answer)
        login = respx_mock.post(LOGIN_URL).respond(200, json=EFG_TOKEN_ANSWER)

        assert client.enroll_device() == {"device_id": DEVICE_ID, "status": "enrolled"}

        sent = login.calls.last.request
        assert "X-Enrollment-Id" not in sent.headers
        assert not [c for c in signer.calls if c[0] == "activate"]
        entry = _entry(state_dir)
        assert entry["status"] == "enrolled"
        assert entry["attempts"] == []

    @pytest.mark.parametrize(
        "token_answer",
        [
            TOKEN_ANSWER,
            EFG_TOKEN_ANSWER,
            {"data": TOKEN_ANSWER, "messages": []},
            {"accessToken": ACCESS_TOKEN, "tokenType": "Bearer", "expiresIn": 300},
        ],
        ids=["contract", "efg", "data-snake-case", "top-level-camel-case"],
    )
    def test_signed_login(
        self,
        client: Client,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        token_answer: dict[str, Any],
    ) -> None:
        _seed(state_dir, device_id=DEVICE_ID, status="enrolled", attempts=[])
        client._device._clock = lambda: 1000.0
        respx_mock.post(LOGIN_URL).respond(200, json=token_answer)

        token = client._device.login()

        assert token.access_token == ACCESS_TOKEN
        assert token.token_type == "Bearer"
        assert token.expires_in == 300
        assert token.expires_at == 1300.0

    @pytest.mark.parametrize(
        "token_answer",
        [
            {"data": {"accessToken": ACCESS_TOKEN, "tokenType": "Bearer"}},
            {"data": {}, "messages": None},
            {"data": {"accessToken": ACCESS_TOKEN, "tokenType": "Bearer", "expiresIn": "300"}},
        ],
        ids=["missing-expiry", "empty-data", "expiry-as-string"],
    )
    def test_signed_login_missing_fields(
        self,
        client: Client,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        token_answer: dict[str, Any],
    ) -> None:
        _seed(state_dir, device_id=DEVICE_ID, status="enrolled", attempts=[])
        respx_mock.post(LOGIN_URL).respond(200, json=token_answer)
        with pytest.raises(TradingAuthError) as caught:
            client._device.login()
        assert caught.value.code == "bad_response"

    @pytest.mark.parametrize(
        ("enroll_answer", "shown"),
        [
            ({"status": "waiting_for_review", "device_id": DEVICE_ID}, "'waiting_for_review'"),
            (
                {"data": {"status": "Rejected", "deviceId": DEVICE_ID}, "messages": None},
                "'Rejected'",
            ),
            ({"data": {"deviceId": DEVICE_ID}, "messages": None}, "None"),
            (
                {
                    "data": {
                        "status": "success",
                        "enrollmentId": ENROLLMENT_ID,
                        "challenge": CHALLENGE,
                    },
                    "messages": None,
                },
                "'success'",
            ),
            (
                {
                    "data": {"status": "success", "challenge": "", "enrollmentId": ENROLLMENT_ID},
                    "messages": None,
                },
                "'success'",
            ),
            (
                {"data": {"status": "success", "challenge": "", "deviceId": ""}, "messages": None},
                "'success'",
            ),
            ({"data": {"status": "enrolled"}, "messages": None}, "'enrolled'"),
            (
                {
                    "data": {"status": "pending", "challenge": "", "deviceId": DEVICE_ID},
                    "messages": None,
                },
                "'pending'",
            ),
        ],
        ids=[
            "contract",
            "efg",
            "efg-missing",
            "success-without-device-id",
            "success-empty-challenge-without-device-id",
            "success-empty-challenge-empty-device-id",
            "enrolled-without-device-id",
            "pending-empty-challenge",
        ],
    )
    def test_unknown_enroll_status_is_shown(
        self,
        client: Client,
        respx_mock: respx.MockRouter,
        enroll_answer: dict[str, Any],
        shown: str,
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=enroll_answer)
        with pytest.raises(EnrollmentError) as caught:
            client.enroll_device()
        assert type(caught.value) is EnrollmentError
        assert caught.value.code == "bad_response"
        assert f"status {shown}" in caught.value.message

    def test_efg_challenge_without_enrollment_id_is_incomplete(
        self, client: Client, respx_mock: respx.MockRouter
    ) -> None:
        answer = {"data": {"status": "pending", "deviceId": DEVICE_ID, "challenge": CHALLENGE}}
        respx_mock.post(ENROLL_URL).respond(200, json=answer)
        with pytest.raises(EnrollmentError, match="Incomplete enrollment answer"):
            client.enroll_device()

    @pytest.mark.parametrize("style", ["contract", "efg"])
    @pytest.mark.parametrize(
        ("status", "code", "phrase"),
        [
            (400, "chip_other_client", STAGING_DEVICE_ENROLLED),
            (400, "client_has_device", STAGING_USER_HAS_DEVICE),
        ],
    )
    def test_enroll_errors(
        self,
        client: Client,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        style: str,
        status: int,
        code: str,
        phrase: str,
    ) -> None:
        answer = _error(status, code, phrase) if style == "contract" else _efg_error(status, phrase)
        respx_mock.post(ENROLL_URL).mock(return_value=answer)
        with pytest.raises(DeviceRejected) as caught:
            client.enroll_device()
        assert caught.value.code == code
        assert "cannot be used" in caught.value.message
        assert phrase in caught.value.message
        assert "status" not in _entry(state_dir)

    def test_efg_phrases_match_case_insensitively(
        self, client: Client, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(ENROLL_URL).mock(
            return_value=_efg_error(400, "  The User Already Has A Device BINDED ")
        )
        with pytest.raises(DeviceRejected) as caught:
            client.enroll_device()
        assert caught.value.code == "client_has_device"

    def test_exact_staging_error_shapes(
        self, client: Client, state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).mock(
            side_effect=[
                httpx.Response(400, json={"data": {}, "messages": [STAGING_DEVICE_ENROLLED]}),
                httpx.Response(400, json={"data": {}, "messages": [STAGING_USER_HAS_DEVICE]}),
            ]
        )
        with pytest.raises(DeviceRejected) as first:
            client.enroll_device()
        with pytest.raises(DeviceRejected) as second:
            client.enroll_device()
        assert (first.value.code, second.value.code) == ("chip_other_client", "client_has_device")
        assert enroll.call_count == 2

        _seed(state_dir, device_id=DEVICE_ID, status="enrolled", attempts=[])
        respx_mock.post(LOGIN_URL).respond(
            401, json={"data": {}, "messages": [STAGING_BAD_SIGNATURE]}
        )
        with pytest.raises(TradingAuthError) as caught:
            client._trading.get_token()
        assert caught.value.code == "bad_signature"
        assert caught.value.message == STAGING_BAD_SIGNATURE

    @pytest.mark.parametrize("style", ["contract", "efg"])
    def test_login_bad_signature(
        self, client: Client, state_dir: Path, respx_mock: respx.MockRouter, style: str
    ) -> None:
        _seed(state_dir, device_id=DEVICE_ID, status="enrolled", attempts=[])
        answer = (
            _error(401, "bad_signature", STAGING_BAD_SIGNATURE)
            if style == "contract"
            else _efg_error(401, STAGING_BAD_SIGNATURE)
        )
        respx_mock.post(LOGIN_URL).mock(return_value=answer)
        with pytest.raises(TradingAuthError) as caught:
            client._trading.get_token()
        assert caught.value.code == "bad_signature"
        assert caught.value.message == STAGING_BAD_SIGNATURE
        assert _entry(state_dir)["status"] == "enrolled"

    @pytest.mark.parametrize(
        ("status", "error"), [(400, BadRequest), (401, Unauthorized), (500, ServerError)]
    )
    def test_unknown_efg_message_on_enroll_keeps_http_mapping(
        self,
        client: Client,
        respx_mock: respx.MockRouter,
        status: int,
        error: type[APIError],
    ) -> None:
        respx_mock.post(ENROLL_URL).mock(return_value=_efg_error(status, "something new happened"))
        with pytest.raises(error) as caught:
            client.enroll_device()
        assert type(caught.value) is error
        assert not isinstance(caught.value, DeviceBindingError)
        assert "something new happened" in caught.value.message

    def test_unknown_efg_message_on_login_keeps_http_mapping(
        self, client: Client, state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        _seed(state_dir, device_id=DEVICE_ID, status="enrolled", attempts=[])
        respx_mock.post(LOGIN_URL).mock(return_value=_efg_error(403, "account is locked"))
        with pytest.raises(Forbidden) as caught:
            client._trading.get_token()
        assert "account is locked" in caught.value.message
        assert _entry(state_dir)["status"] == "enrolled"


class TestElevationDeclined:
    def test_propagates_and_keeps_only_the_attempt(
        self, client: Client, signer: FakeSigner, state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        signer.activate_error = ElevationDeclined("declined", code="elevation_declined")
        respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        with pytest.raises(ElevationDeclined):
            client.enroll_device()
        assert _entry(state_dir) == {"attempts": [NOW.isoformat()]}


class TestTradingSession:
    def test_not_enrolled_raises_without_server_call(self, client: Client) -> None:
        with pytest.raises(DeviceNotEnrolled) as caught:
            client._trading.get_token()
        assert caught.value.message == (
            "This computer is not enrolled for trading. Call client.enroll_device() to enroll it."
        )

    def test_refreshes_only_when_under_30_seconds_left(
        self,
        client: Client,
        signer: FakeSigner,
        state_dir: Path,
        respx_mock: respx.MockRouter,
    ) -> None:
        _seed(state_dir, device_id=DEVICE_ID, status="enrolled")
        now = [1000.0]
        client._device._clock = lambda: now[0]
        login = respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)

        assert client._trading.get_token() == ACCESS_TOKEN
        assert login.call_count == 1
        now[0] = 1000.0 + 300 - 31
        client._trading.get_token()
        assert login.call_count == 1
        now[0] = 1000.0 + 300 - 29
        client._trading.get_token()
        assert login.call_count == 2

        sent = login.calls.last.request
        assert sent.content == b"{}"
        assert "X-Enrollment-Id" not in sent.headers
        assert signer.sign_calls == [("POST", SIGNED_LOGIN_PATH, b"{}")] * 2

    @pytest.mark.parametrize(
        ("code", "error"),
        [("device_revoked", DeviceRejected), ("device_not_enrolled", DeviceNotEnrolled)],
    )
    def test_refused_device_loses_its_enrolled_status(
        self,
        client: Client,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        code: str,
        error: type[Exception],
    ) -> None:
        _seed(state_dir, device_id=DEVICE_ID, status="enrolled", attempts=[])
        respx_mock.post(LOGIN_URL).mock(return_value=_error(403, code))
        with pytest.raises(error) as caught:
            client._trading.get_token()
        assert type(caught.value) is error
        entry = _entry(state_dir)
        assert "status" not in entry
        assert entry["device_id"] == DEVICE_ID
        with pytest.raises(DeviceNotEnrolled):
            client._trading.get_token()


class TestClientSurface:
    def test_read_only_usage_never_creates_a_signer(
        self, monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
    ) -> None:
        factory = MagicMock(side_effect=AssertionError("Signer must not be created"))
        monkeypatch.setattr("younit.client.Signer", factory)
        respx_mock.post(ENV.token_url).respond(200, json=conf.CLIENT_TOKEN_RESPONSE)
        respx_mock.get(f"{API}/api/account-utils/GetAccountInfo").respond(200, json={"data": {}})
        c = Client(
            trading_id=conf.FAKE_TRADING_ID,
            api_key=conf.FAKE_API_KEY,
            lazy_symbols=True,
            _environment=ENV,
        )
        try:
            c.account_info()
        finally:
            c.close()
        factory.assert_not_called()

    def test_device_status_merges_chip_and_key_without_server_call(
        self, client: Client, state_dir: Path
    ) -> None:
        _seed(state_dir, device_id=DEVICE_ID, status="enrolled", attempts=[])
        status = client.device_status()
        assert status["status"] == "enrolled"
        assert status["device_id"] == DEVICE_ID
        assert status["chip"] == "present"
        assert status["key"] == "absent"

    def test_device_status_when_not_enrolled(self, client: Client) -> None:
        assert client.device_status()["status"] == "not_enrolled"


class TestLogging:
    def test_secrets_never_logged(
        self,
        client: Client,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_device, "_log", structlog.get_logger("younit._device"))
            client.enroll_device()
            client._trading.get_token()
        captured = capsys.readouterr()
        text = repr(logs) + captured.out + captured.err + _state_text(state_dir)
        for secret in SECRETS:
            assert secret not in text
        assert any(e["event"] == "device_enrolled" for e in logs)
