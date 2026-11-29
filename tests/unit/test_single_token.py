"""EFG gateway design: one normal token, signed orders, activation on the first signed order.

TOKEN_MODE "single": enroll stores the activation secret as pending; the next signed
order request carries it in X-Activation. Also the profile_id resolution order (override,
balance endpoint, buying power, cache). respx mocks the server.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import conftest as conf
import httpx
import pytest
import respx
import structlog
import structlog.testing

from unit.test_device import (
    ACTIVATION,
    API,
    CHALLENGE,
    DEVICE_ID,
    EFG_ALREADY_ACTIVE_ANSWER,
    EFG_ALREADY_ANSWER,
    EFG_SUCCESS_ANSWER,
    ENROLL_URL,
    ENROLLMENT_ID,
    ENV,
    LOGIN_URL,
    NOW,
    SECRETS,
    STAGING_BAD_SIGNATURE,
    _efg_error,
    _entry,
    _error,
    _seed,
    _state_text,
)
from unit.test_order_signing import OK, PLACED, SIGNATURE_NAMES, STOCKS, SigningFake
from younit import _device, _state
from younit._device import SIGNED_LOGIN_PATH, SigningPolicy, needs_signing
from younit.client import Client
from younit.exceptions import (
    APIError,
    BadRequest,
    ConfigError,
    DeviceNotEnrolled,
    DeviceRejected,
    EnrollmentError,
    RateLimited,
    ServerError,
    SignerError,
    TradingAuthError,
)

NORMAL_TOKENS = ("normal-token-1", "normal-token-2")
BALANCE_URL = f"{API}/core-services/embedded-trading/balance/101"
BUYING_POWER_URL = f"{API}/api/v1/trading/buying-power/normal/101"
FUND_CANCEL_URL = f"{API}/api/v1/orders/fund/789/cancel"
ORDER_URL = f"{API}/api/v1/orders/normal"
ENROLLMENT_HEADERS = ("X-Enrollment-Id", "X-Activation")
# Standard base64 using every special character: + / and = padding.
SPECIAL_SECRET = "Ab+/cd+/Ef0="
ACTIVATION_FAILED_MESSAGE = "Activation failed. Please enroll this computer again."
WAF_PAGE = (
    "<html><head><title>Request Rejected</title></head><body>The requested URL was "
    "rejected. Your support ID is: 1234567890</body></html>"
)


def _token_answer(token: str) -> httpx.Response:
    return httpx.Response(
        200, json={"accessToken": token, "tokenType": "Bearer", "expiresIn": 86400}
    )


@pytest.fixture(autouse=True)
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "younit-state"
    path.mkdir()
    monkeypatch.setattr(_state, "state_dir", lambda: path)
    return path


@pytest.fixture
def signer() -> SigningFake:
    return SigningFake()


@pytest.fixture
def token_route(respx_mock: respx.MockRouter) -> respx.Route:
    return respx_mock.post(ENV.token_url).mock(
        side_effect=[_token_answer(t) for t in NORMAL_TOKENS]
    )


@pytest.fixture
def login_route(respx_mock: respx.MockRouter) -> respx.Route:
    """The contract signed login; EFG mode must never call it."""
    return respx_mock.post(LOGIN_URL).respond(500)


@pytest.fixture
def make_client(signer: SigningFake, respx_mock: respx.MockRouter, token_route: respx.Route) -> Any:
    clients: list[Client] = []
    respx_mock.get(f"{API}/api/stocks/market/1").respond(200, json=STOCKS)
    respx_mock.get(f"{API}/api/stocks/market/18").respond(200, json=[])

    def _make(
        profile_id: int | None = None,
        policy: SigningPolicy = SigningPolicy.ORDERS_ONLY,
        simulation: bool = False,
    ) -> Client:
        c = Client(
            trading_id=conf.FAKE_TRADING_ID,
            api_key=conf.FAKE_API_KEY,
            simulation=simulation,
            lazy_auth=True,
            lazy_symbols=True,
            profile_id=profile_id,
            _environment=ENV,
            _signer=signer,  # type: ignore[arg-type]
            _signing_policy=policy,
        )
        c._device._now = lambda: NOW
        clients.append(c)
        return c

    yield _make
    for c in clients:
        c.close()


@pytest.fixture
def enrolled(state_dir: Path) -> None:
    _seed(state_dir, device_id=DEVICE_ID, status="enrolled", attempts=[])


@pytest.fixture
def pending(state_dir: Path) -> None:
    _seed(
        state_dir,
        device_id=DEVICE_ID,
        status="pending_activation",
        enrolled_at=NOW.isoformat(),
        attempts=[],
        activation_secret=SPECIAL_SECRET,
    )


def _activations(signer: SigningFake) -> list[tuple[Any, ...]]:
    return [c for c in signer.calls if c[0] == "activate"]


def _assert_pending(state_dir: Path, secret: str = SPECIAL_SECRET) -> None:
    entry = _entry(state_dir)
    assert entry["status"] == "pending_activation"
    assert entry["activation_secret"] == secret


def _assert_active(state_dir: Path) -> None:
    entry = _entry(state_dir)
    assert entry["status"] == "enrolled"
    assert "activation_secret" not in entry


def _assert_cleared(state_dir: Path) -> None:
    entry = _entry(state_dir)
    assert "status" not in entry
    assert "activation_secret" not in entry


def _order_signs(signer: SigningFake) -> list[tuple[str, str, bytes]]:
    return [c for c in signer.sign_calls if c[1] != SIGNED_LOGIN_PATH]


def _assert_normal_token_and_signature(request: httpx.Request, token: str) -> None:
    assert request.headers["Authorization"] == f"Bearer {token}"
    for name in SIGNATURE_NAMES:
        assert name in request.headers
    assert "X-API-Key" not in request.headers


class TestModes:
    def test_default_is_the_efg_design(self) -> None:
        assert _device.TOKEN_MODE == "single"

    def test_unsupported_token_mode_is_rejected(
        self, make_client: Callable[..., Client], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_device, "TOKEN_MODE", "x")
        with pytest.raises(ConfigError, match="Unsupported device binding mode"):
            make_client()


class TestSingleToken:
    @pytest.fixture(autouse=True)
    def _mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_device, "TOKEN_MODE", "single")

    @pytest.mark.parametrize(
        "answer",
        [EFG_ALREADY_ANSWER, EFG_ALREADY_ACTIVE_ANSWER],
        ids=["already-enrolled", "staging-already-active"],
    )
    def test_already_enrolled_registers_and_posts_only(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        login_route: respx.Route,
        answer: dict[str, Any],
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=answer)
        client = make_client()

        assert client.enroll_device() == {"device_id": DEVICE_ID, "status": "enrolled"}

        assert enroll.call_count == 1
        assert signer.calls == [("status",), ("register", False)]
        assert signer.sign_calls == []
        assert login_route.call_count == 0
        assert client._trading._token is None
        _assert_active(state_dir)
        assert _entry(state_dir)["device_id"] == DEVICE_ID
        assert client._device.is_enrolled()

    def test_first_order_enrolls_then_carries_normal_token_and_signature(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        token_route: respx.Route,
        login_route: respx.Route,
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        order = respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)

        assert make_client().cancel_fund_order(789) is True

        sent = order.calls.last.request
        _assert_normal_token_and_signature(sent, NORMAL_TOKENS[0])
        assert sent.headers["X-Activation"] == ACTIVATION
        assert "X-Enrollment-Id" not in sent.headers
        assert _order_signs(signer) == [("POST", "/api/v1/orders/fund/789/cancel", b"{}")]
        assert _activations(signer) == [("activate", CHALLENGE)]
        assert enroll.call_count == 1
        assert login_route.call_count == 0
        assert token_route.call_count == 1
        _assert_active(state_dir)

    @pytest.mark.usefixtures("enrolled")
    @pytest.mark.parametrize(
        "expired",
        [
            httpx.Response(401),
            httpx.Response(401, json={"data": {}, "messages": ["token is expired"]}),
            _error(401, "token_expired"),
            _error(401, "invalid_token"),
        ],
        ids=["empty", "efg-message", "contract-token-expired", "contract-invalid-token"],
    )
    def test_token_expired_refreshes_and_resigns_once(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        respx_mock: respx.MockRouter,
        token_route: respx.Route,
        login_route: respx.Route,
        expired: httpx.Response,
    ) -> None:
        order = respx_mock.post(FUND_CANCEL_URL).mock(
            side_effect=[expired, httpx.Response(200, json=OK)]
        )

        assert make_client().cancel_fund_order(789) is True

        first, second = (call.request for call in order.calls)
        _assert_normal_token_and_signature(first, NORMAL_TOKENS[0])
        _assert_normal_token_and_signature(second, NORMAL_TOKENS[1])
        assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]
        assert len(_order_signs(signer)) == 2
        assert token_route.call_count == 2
        assert login_route.call_count == 0

    @pytest.mark.usefixtures("enrolled")
    def test_second_token_refusal_is_raised_not_looped(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        token_route: respx.Route,
    ) -> None:
        order = respx_mock.post(FUND_CANCEL_URL).respond(401)
        with pytest.raises(DeviceNotEnrolled) as caught:
            make_client().cancel_fund_order(789)
        assert caught.value.code == "order_refused"
        assert order.call_count == 2
        assert token_route.call_count == 2

    @pytest.mark.usefixtures("enrolled")
    @pytest.mark.parametrize(
        ("refusal", "code"),
        [
            (_efg_error(401, STAGING_BAD_SIGNATURE), "bad_signature"),
            (_error(401, "bad_signature"), "bad_signature"),
            (_error(401, "signature_required"), "signature_required"),
            (_error(401, "stale_timestamp"), "stale_timestamp"),
        ],
        ids=["efg-phrase", "contract-bad-signature", "signature-required", "stale-timestamp"],
    )
    def test_signature_refusal_is_not_retried(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        token_route: respx.Route,
        refusal: httpx.Response,
        code: str,
    ) -> None:
        order = respx_mock.post(FUND_CANCEL_URL).mock(return_value=refusal)
        with pytest.raises(TradingAuthError) as caught:
            make_client().cancel_fund_order(789)
        assert caught.value.code == code
        assert order.call_count == 1
        assert token_route.call_count == 1

    def test_read_only_calls_stay_unsigned(
        self, make_client: Callable[..., Client], signer: SigningFake, respx_mock: respx.MockRouter
    ) -> None:
        info = respx_mock.get(f"{API}/api/account-utils/GetAccountInfo").respond(
            200, json={"data": {}}
        )
        make_client().account_info()
        sent = info.calls.last.request
        assert sent.headers["Authorization"] == f"Bearer {NORMAL_TOKENS[0]}"
        assert not {n.lower() for n in SIGNATURE_NAMES} & set(sent.headers)
        assert signer.calls == []


class TestActivation:
    @pytest.fixture(autouse=True)
    def _mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_device, "TOKEN_MODE", "single")

    def test_activation_only_on_the_first_signed_request(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        login_route: respx.Route,
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        order = respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        client = make_client()

        assert client.enroll_device() == {"device_id": DEVICE_ID, "status": "pending_activation"}
        assert _activations(signer) == [("activate", CHALLENGE)]
        _assert_pending(state_dir, ACTIVATION)
        client.cancel_fund_order(789)
        client.cancel_fund_order(789)

        first, second = (call.request for call in order.calls)
        assert first.headers["X-Activation"] == ACTIVATION
        assert "X-Enrollment-Id" not in first.headers
        for name in ENROLLMENT_HEADERS:
            assert name not in second.headers
        _assert_normal_token_and_signature(first, NORMAL_TOKENS[0])
        _assert_normal_token_and_signature(second, NORMAL_TOKENS[0])
        assert _activations(signer) == [("activate", CHALLENGE)]
        assert enroll.call_count == 1
        assert login_route.call_count == 0
        _assert_active(state_dir)

    def test_enroll_on_first_order_sends_activation_on_that_order(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        order = respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        client = make_client()

        client.cancel_fund_order(789)
        client.cancel_fund_order(789)

        first, second = (call.request for call in order.calls)
        assert first.headers["X-Activation"] == ACTIVATION
        assert "X-Enrollment-Id" not in first.headers
        for name in ENROLLMENT_HEADERS:
            assert name not in second.headers

    @pytest.mark.parametrize(
        "answer",
        [EFG_ALREADY_ANSWER, EFG_ALREADY_ACTIVE_ANSWER],
        ids=["already-enrolled", "staging-already-active"],
    )
    def test_already_enrolled_sends_no_activation(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        respx_mock: respx.MockRouter,
        answer: dict[str, Any],
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=answer)
        order = respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        client = make_client()

        assert client.enroll_device() == {"device_id": DEVICE_ID, "status": "enrolled"}
        client.cancel_fund_order(789)

        assert not _activations(signer)
        for name in ENROLLMENT_HEADERS:
            assert name not in order.calls.last.request.headers

    @pytest.mark.parametrize(
        ("sys_platform", "tail"),
        [
            ("win32", "Windows will ask for administrator permission once."),
            ("linux", "this runs without an administrator prompt."),
            ("darwin", "this runs without an administrator prompt."),
        ],
    )
    def test_enrolling_on_first_order_logs_platform_text(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
        sys_platform: str,
        tail: str,
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        client = make_client()
        # Only the notice reads _device.sys at runtime; state paths keep the real platform.
        monkeypatch.setattr(_device, "sys", SimpleNamespace(platform=sys_platform))
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_device, "_log", structlog.get_logger("younit._device"))
            client.cancel_fund_order(789)
        notices = [e for e in logs if str(e["event"]).startswith("This computer is not enrolled")]
        assert [(e["event"], e["log_level"]) for e in notices] == [
            ("This computer is not enrolled for trading. Enrolling now; " + tail, "info")
        ]
        if sys_platform != "win32":
            assert "Windows" not in notices[0]["event"]

    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            (SPECIAL_SECRET, SPECIAL_SECRET),
            (SPECIAL_SECRET + "\n", SPECIAL_SECRET),
            (SPECIAL_SECRET + "\r\n", SPECIAL_SECRET),
            ("q83vEjRWeJq7zN7v+/8AAQ==\n", "q83vEjRWeJq7zN7v+/8AAQ=="),
            ("+/+/", "+/+/"),
        ],
        ids=["plain", "lf", "crlf", "double-padding", "no-padding"],
    )
    def test_value_is_byte_identical(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
        output: str,
        expected: str,
    ) -> None:
        monkeypatch.setattr(signer, "activate", lambda challenge: output)
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        order = respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        client = make_client()

        client.enroll_device()
        _assert_pending(state_dir, expected)
        client.cancel_fund_order(789)

        raw = order.calls.last.request.headers.raw
        assert [v for k, v in raw if k.lower() == b"x-activation"] == [expected.encode("ascii")]

    @pytest.mark.usefixtures("pending")
    def test_absent_on_read_requests_while_pending(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        state_dir: Path,
        respx_mock: respx.MockRouter,
    ) -> None:
        info = respx_mock.get(f"{API}/api/account-utils/GetAccountInfo").respond(
            200, json={"data": {}}
        )
        order_info = respx_mock.get(f"{API}/api/v1/orders/123/info").respond(200, json={})
        client = make_client()

        client.account_info()
        client._http.get(f"{API}/api/v1/orders/123/info")

        for sent in (info.calls.last.request, order_info.calls.last.request):
            assert "X-Activation" not in sent.headers
            assert not {n.lower() for n in SIGNATURE_NAMES} & set(sent.headers)
        assert signer.calls == []
        _assert_pending(state_dir)

    @pytest.mark.usefixtures("pending")
    @pytest.mark.parametrize(
        ("answer", "raised"),
        [
            (httpx.Response(200, json=OK), None),
            (httpx.Response(400, json={"data": None, "messages": ["Order not found"]}), BadRequest),
            (httpx.Response(422, json={"data": None, "messages": ["Invalid quantity"]}), APIError),
        ],
        ids=["2xx", "400-order-not-found", "422-validation"],
    )
    def test_cleared_after_success(
        self,
        make_client: Callable[..., Client],
        state_dir: Path,
        respx_mock: respx.MockRouter,
        answer: httpx.Response,
        raised: type[Exception] | None,
    ) -> None:
        order = respx_mock.post(FUND_CANCEL_URL).mock(
            side_effect=[answer, httpx.Response(200, json=OK)]
        )
        client = make_client()

        if raised is None:
            client.cancel_fund_order(789)
        else:
            with pytest.raises(raised):
                client.cancel_fund_order(789)
        _assert_active(state_dir)
        client.cancel_fund_order(789)

        first, second = (call.request for call in order.calls)
        assert first.headers["X-Activation"] == SPECIAL_SECRET
        assert "X-Activation" not in second.headers

    @pytest.mark.usefixtures("pending")
    @pytest.mark.parametrize("code", ["activation_failed", "enrollment_expired"])
    @pytest.mark.parametrize(
        "body",
        [
            lambda code: httpx.Response(400, json={"error": code, "message": "no"}),
            lambda code: httpx.Response(400, json={"data": {"error": code}, "messages": None}),
            lambda code: httpx.Response(
                400, json={"data": None, "messages": [f"Rejected: {code.upper()}"]}
            ),
            lambda code: httpx.Response(400, text=f"error={code}"),
        ],
        ids=["error-top", "error-in-data", "messages-text", "raw-text"],
    )
    def test_activation_failed_maps_to_error(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        code: str,
        body: Callable[[str], httpx.Response],
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        order = respx_mock.post(FUND_CANCEL_URL).mock(
            side_effect=[body(code), httpx.Response(200, json=OK)]
        )
        client = make_client()

        with pytest.raises(EnrollmentError) as caught:
            client.cancel_fund_order(789)
        assert caught.value.message == ACTIVATION_FAILED_MESSAGE
        assert caught.value.code == code
        _assert_cleared(state_dir)
        assert enroll.call_count == 0

        client.cancel_fund_order(789)
        assert enroll.call_count == 1
        assert _activations(signer) == [("activate", CHALLENGE)]
        assert order.calls.last.request.headers["X-Activation"] == ACTIVATION
        _assert_active(state_dir)

    def test_pending_secret_survives_restart(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        state_dir: Path,
        respx_mock: respx.MockRouter,
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        order = respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        before = make_client()
        before.enroll_device()
        before.close()

        after = make_client()
        assert after._device.is_enrolled()
        after.cancel_fund_order(789)

        assert order.calls.last.request.headers["X-Activation"] == ACTIVATION
        assert enroll.call_count == 1
        assert _activations(signer) == [("activate", CHALLENGE)]
        _assert_active(state_dir)

    @pytest.mark.usefixtures("pending")
    @pytest.mark.parametrize(
        ("refusal", "raised"),
        [
            (_error(401, "bad_signature"), TradingAuthError),
            (_efg_error(401, STAGING_BAD_SIGNATURE), TradingAuthError),
            (httpx.Response(403), DeviceNotEnrolled),
            (
                httpx.Response(403, json={"data": None, "messages": ["Forbidden"]}),
                DeviceNotEnrolled,
            ),
        ],
        ids=["401-contract", "401-efg", "403-empty", "403-efg"],
    )
    def test_401_403_keep_secret_and_resend(
        self,
        make_client: Callable[..., Client],
        state_dir: Path,
        respx_mock: respx.MockRouter,
        refusal: httpx.Response,
        raised: type[Exception],
    ) -> None:
        order = respx_mock.post(FUND_CANCEL_URL).mock(
            side_effect=[refusal, httpx.Response(200, json=OK)]
        )
        client = make_client()

        with pytest.raises(raised):
            client.cancel_fund_order(789)
        _assert_pending(state_dir)
        client.cancel_fund_order(789)

        first, second = (call.request for call in order.calls)
        assert first.headers["X-Activation"] == SPECIAL_SECRET
        assert second.headers["X-Activation"] == SPECIAL_SECRET
        _assert_active(state_dir)

    @pytest.mark.usefixtures("pending")
    @pytest.mark.parametrize(
        ("code", "raised"),
        [("device_revoked", DeviceRejected), ("device_not_enrolled", DeviceNotEnrolled)],
    )
    def test_unenroll_codes_clear_pending(
        self,
        make_client: Callable[..., Client],
        state_dir: Path,
        respx_mock: respx.MockRouter,
        code: str,
        raised: type[Exception],
    ) -> None:
        respx_mock.post(FUND_CANCEL_URL).mock(return_value=_error(403, code))
        with pytest.raises(raised):
            make_client().cancel_fund_order(789)
        _assert_cleared(state_dir)

    @pytest.mark.usefixtures("pending")
    @pytest.mark.parametrize(
        ("answer", "raised"),
        [
            (httpx.Response(500), ServerError),
            (httpx.Response(503, text="Service Unavailable"), ServerError),
            (httpx.Response(429, json={"data": None, "messages": ["Too many"]}), RateLimited),
            (httpx.Response(302), APIError),
            (httpx.Response(200, text=WAF_PAGE, headers={"content-type": "text/html"}), APIError),
        ],
        ids=["500", "503", "429", "302-no-location", "200-waf-block-page"],
    )
    def test_gateway_and_server_answers_keep_pending(
        self,
        make_client: Callable[..., Client],
        state_dir: Path,
        respx_mock: respx.MockRouter,
        answer: httpx.Response,
        raised: type[Exception],
    ) -> None:
        order = respx_mock.post(FUND_CANCEL_URL).mock(
            side_effect=[answer, httpx.Response(200, json=OK)]
        )
        client = make_client()

        with pytest.raises(raised):
            client.cancel_fund_order(789)
        _assert_pending(state_dir)
        client.cancel_fund_order(789)

        assert order.calls.last.request.headers["X-Activation"] == SPECIAL_SECRET
        _assert_active(state_dir)

    @pytest.mark.usefixtures("pending")
    def test_waf_block_page_raises_the_gateway_error(
        self, make_client: Callable[..., Client], state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(FUND_CANCEL_URL).respond(
            200, text=WAF_PAGE, headers={"content-type": "text/html; charset=utf-8"}
        )
        with pytest.raises(APIError, match=re.escape("gateway rejected the request")) as caught:
            make_client().cancel_fund_order(789)
        assert "support ID 1234567890" in caught.value.message
        _assert_pending(state_dir)

    @pytest.mark.usefixtures("pending")
    def test_network_error_keeps_secret(
        self, make_client: Callable[..., Client], state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        order = respx_mock.post(FUND_CANCEL_URL).mock(
            side_effect=[httpx.ConnectError("offline"), httpx.Response(200, json=OK)]
        )
        client = make_client()

        with pytest.raises(httpx.ConnectError):
            client.cancel_fund_order(789)
        assert not client._device.activation_lock.locked()
        _assert_pending(state_dir)
        client.cancel_fund_order(789)

        assert order.calls.last.request.headers["X-Activation"] == SPECIAL_SECRET
        _assert_active(state_dir)

    @pytest.mark.usefixtures("pending")
    def test_token_refresh_retry_resends_activation(
        self, make_client: Callable[..., Client], state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        order = respx_mock.post(FUND_CANCEL_URL).mock(
            side_effect=[httpx.Response(401), httpx.Response(200, json=OK)]
        )
        make_client().cancel_fund_order(789)

        first, second = (call.request for call in order.calls)
        assert first.headers["X-Activation"] == SPECIAL_SECRET
        assert second.headers["X-Activation"] == SPECIAL_SECRET
        _assert_normal_token_and_signature(second, NORMAL_TOKENS[1])
        _assert_active(state_dir)

    @pytest.mark.usefixtures("pending")
    def test_token_refresh_retry_then_activation_failed(
        self, make_client: Callable[..., Client], state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(FUND_CANCEL_URL).mock(
            side_effect=[httpx.Response(401), _error(400, "activation_failed")]
        )
        with pytest.raises(EnrollmentError, match=ACTIVATION_FAILED_MESSAGE):
            make_client().cancel_fund_order(789)
        _assert_cleared(state_dir)

    @pytest.mark.parametrize(
        "output",
        ["", "abc", "ab-_", "a b=", "ab\ncd==", "abcd\n\n", "abcd===", '"abcd"', 42],
    )
    def test_invalid_secret_from_signer_is_rejected(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
        output: object,
    ) -> None:
        monkeypatch.setattr(signer, "activate", lambda challenge: output)
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        client = make_client()

        with pytest.raises(SignerError) as caught:
            client.enroll_device()
        assert caught.value.code == "bad_output"
        assert caught.value.message == "The signer returned an invalid activation secret."
        _assert_cleared(state_dir)

    def test_enroll_device_reports_pending_and_status_hides_secret(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        client = make_client()

        assert client.enroll_device()["status"] == "pending_activation"
        status = client.device_status()
        assert status["status"] == "pending_activation"
        assert "activation_secret" not in status
        assert ACTIVATION not in json.dumps(status)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_device_json_is_user_only(
        self, make_client: Callable[..., Client], state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        make_client().enroll_device()
        assert (state_dir / "device.json").stat().st_mode & 0o777 == 0o600

    @pytest.mark.usefixtures("pending")
    def test_parallel_orders_while_pending_send_one_activation(
        self, make_client: Callable[..., Client], state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        in_flight = threading.Event()
        release = threading.Event()

        def answer(request: httpx.Request) -> httpx.Response:
            if "X-Activation" in request.headers:
                in_flight.set()
                assert release.wait(5)
            return httpx.Response(200, json=OK)

        order = respx_mock.post(FUND_CANCEL_URL).mock(side_effect=answer)
        client = make_client()
        errors: list[BaseException] = []

        def cancel() -> None:
            try:
                client.cancel_fund_order(789)
            except BaseException as exc:
                errors.append(exc)

        first = threading.Thread(target=cancel)
        first.start()
        assert in_flight.wait(5)
        others = [threading.Thread(target=cancel) for _ in range(3)]
        for thread in others:
            thread.start()
        release.set()
        for thread in (first, *others):
            thread.join(5)

        assert errors == []
        carried = [c for c in order.calls if "X-Activation" in c.request.headers]
        assert len(order.calls) == 4
        assert len(carried) == 1
        _assert_active(state_dir)

    @pytest.mark.usefixtures("pending")
    def test_activation_failed_after_another_activation_keeps_enrollment(
        self, make_client: Callable[..., Client], state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        def answer(request: httpx.Request) -> httpx.Response:
            # Another process activated this device while the request was in flight.
            _seed(state_dir, device_id=DEVICE_ID, status="enrolled", attempts=[])
            return _error(400, "activation_failed")

        respx_mock.post(FUND_CANCEL_URL).mock(side_effect=answer)
        with pytest.raises(BadRequest) as caught:
            make_client().cancel_fund_order(789)
        assert not isinstance(caught.value, EnrollmentError)
        _assert_active(state_dir)

    def test_secret_never_logged_and_kept_only_while_pending(
        self,
        make_client: Callable[..., Client],
        state_dir: Path,
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        respx_mock.post(FUND_CANCEL_URL).mock(
            side_effect=[_error(401, "bad_signature"), httpx.Response(200, json=OK)]
        )
        client = make_client()
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_device, "_log", structlog.get_logger("younit._device"))
            client.enroll_device()
            assert ACTIVATION in _state_text(state_dir)
            with pytest.raises(TradingAuthError) as caught:
                client.cancel_fund_order(789)
            client.cancel_fund_order(789)
        captured = capsys.readouterr()
        device_json = _state_text(state_dir)
        text = json.dumps(logs, default=str) + captured.out + captured.err + str(caught.value)
        for secret in (*SECRETS, *NORMAL_TOKENS):
            assert secret not in text
            assert secret not in device_json
        assert ENROLLMENT_ID not in device_json
        assert set(json.loads(device_json)[conf.FAKE_TRADING_ID]) == {
            "attempts",
            "device_id",
            "enrolled_at",
            "status",
        }


class TestStateSaves:
    @pytest.fixture(autouse=True)
    def _mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_device, "TOKEN_MODE", "single")
        monkeypatch.setattr(_device, "_RETRY_REPLACE", True)
        monkeypatch.setattr(_device, "_sleep", lambda seconds: None)

    @pytest.fixture
    def replace(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
        """os.replace fails with a sharing violation while "failures" > 0 (-1: always)."""
        control = {"failures": 0, "calls": 0}
        real = os.replace

        def fake(source: str, target: Path) -> None:
            control["calls"] += 1
            if control["failures"]:
                if control["failures"] > 0:
                    control["failures"] -= 1
                raise PermissionError(13, "The process cannot access the file")
            real(source, target)

        monkeypatch.setattr(_device, "_os_replace", fake)
        return control

    def test_sharing_violation_is_retried(
        self,
        make_client: Callable[..., Client],
        state_dir: Path,
        respx_mock: respx.MockRouter,
        replace: dict[str, int],
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        client = make_client()
        replace["failures"] = 2

        client.enroll_device()

        assert replace["failures"] == 0
        _assert_pending(state_dir, ACTIVATION)

    def test_save_before_a_request_raises_after_the_retries(
        self,
        make_client: Callable[..., Client],
        state_dir: Path,
        respx_mock: respx.MockRouter,
        replace: dict[str, int],
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        client = make_client()
        replace["failures"] = -1

        with pytest.raises(PermissionError):
            client.enroll_device()

        assert replace["calls"] == 10
        assert enroll.call_count == 0
        assert not list(state_dir.glob(".device-*"))

    @pytest.mark.usefixtures("pending")
    def test_failed_save_after_activation_never_fails_the_order(
        self,
        make_client: Callable[..., Client],
        state_dir: Path,
        respx_mock: respx.MockRouter,
        replace: dict[str, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        order = respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        client = make_client()
        replace["failures"] = -1

        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_device, "_log", structlog.get_logger("younit._device"))
            assert client.cancel_fund_order(789) is True
            assert client._device.is_active()
            assert client._device.pending_activation() is None
            _assert_pending(state_dir)
            assert client.cancel_fund_order(789) is True

        first, second = (call.request for call in order.calls)
        assert first.headers["X-Activation"] == SPECIAL_SECRET
        assert "X-Activation" not in second.headers
        warnings = [e["event"] for e in logs if e["log_level"] == "warning"]
        assert warnings == [
            "Could not save device state (file in use). It will be saved on the next request."
        ]
        assert SPECIAL_SECRET not in json.dumps(logs, default=str)

        replace["failures"] = 0
        assert client.cancel_fund_order(789) is True
        _assert_active(state_dir)
        assert client._device._unsaved is None


@pytest.mark.usefixtures("enrolled")
class TestProfileId:
    @pytest.fixture(autouse=True)
    def _mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_device, "TOKEN_MODE", "single")

    @pytest.fixture
    def lookups(self, respx_mock: respx.MockRouter) -> dict[str, respx.Route]:
        return {
            "balance": respx_mock.get(BALANCE_URL).respond(
                200, json={"data": {"ProfileID": 4242}, "messages": None}
            ),
            "buying_power": respx_mock.get(BUYING_POWER_URL).respond(
                200, json={"data": {"profileID": 5151, "rawValue": 1000.0}}
            ),
        }

    @pytest.mark.parametrize("simulation", [False, True], ids=["real", "simulation"])
    def test_override_wins_without_any_http_call(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
        simulation: bool,
    ) -> None:
        client = make_client(profile_id=777, simulation=simulation)
        assert client.profile_id == 777
        assert not respx_mock.calls

        cancel = respx_mock.post(f"{API}/api/v1/orders/normal/123/cancel").respond(200, json=OK)
        client.cancel_order(123)
        assert json.loads(cancel.calls.last.request.content) == {"profileId": 777}
        assert lookups["balance"].call_count == 0
        assert lookups["buying_power"].call_count == 0

    def test_override_is_not_replaced_by_buying_power(
        self, make_client: Callable[..., Client], lookups: dict[str, respx.Route]
    ) -> None:
        client = make_client(profile_id=777)
        client.buying_power("COMI")
        assert client.profile_id == 777

    @pytest.mark.parametrize("bad", [0, -1, True, "42", 4.2])
    def test_invalid_override_is_rejected(
        self, make_client: Callable[..., Client], bad: object
    ) -> None:
        with pytest.raises(ConfigError, match="profile_id must be a positive integer"):
            make_client(profile_id=bad)

    def test_real_mode_uses_buying_power_and_never_calls_balance(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
    ) -> None:
        order = respx_mock.post(ORDER_URL).respond(200, json=PLACED)

        make_client().buy("COMI", 1, confirm=False)

        assert json.loads(order.calls.last.request.content)["profileID"] == 5151
        assert lookups["buying_power"].call_count == 1
        assert lookups["balance"].call_count == 0

    @pytest.mark.parametrize(
        "buying_power",
        [
            httpx.Response(500, json={"data": {}, "messages": ["boom"]}),
            httpx.Response(200, json={"data": {"rawValue": 1000.0}}),
            httpx.ConnectError("down"),
        ],
        ids=["500", "no-profile-id", "network-error"],
    )
    def test_real_mode_falls_back_to_balance_when_buying_power_fails(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
        buying_power: httpx.Response | Exception,
    ) -> None:
        lookups["buying_power"].mock(side_effect=[buying_power])
        order = respx_mock.post(ORDER_URL).respond(200, json=PLACED)

        make_client().buy("COMI", 1, confirm=False)

        assert json.loads(order.calls.last.request.content)["profileID"] == 4242
        assert lookups["buying_power"].call_count == 1
        assert lookups["balance"].call_count == 1

    def test_simulation_uses_balance_first_with_the_normal_token_unsigned(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
    ) -> None:
        order = respx_mock.post(ORDER_URL).respond(200, json=PLACED)

        assert make_client(simulation=True).buy("COMI", 1, confirm=False).order_id == 1001

        assert json.loads(order.calls.last.request.content)["profileID"] == 4242
        balance = lookups["balance"].calls.last.request
        assert balance.url.params["marketId"] == "1"
        assert balance.headers["Authorization"] == f"Bearer {NORMAL_TOKENS[0]}"
        assert not {n.lower() for n in SIGNATURE_NAMES} & set(balance.headers)
        assert lookups["buying_power"].call_count == 0

    @pytest.mark.parametrize("key", ["ProfileID", "profileId", "profileid", "PROFILEID"])
    def test_balance_key_any_case(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter, key: str
    ) -> None:
        respx_mock.get(BALANCE_URL).respond(200, json={"data": {key: 4242}})
        assert make_client(simulation=True).profile_id == 4242

    @pytest.mark.parametrize(
        "balance",
        [
            httpx.Response(404),
            httpx.Response(500, json={"data": {}, "messages": ["boom"]}),
            httpx.Response(200, json={"data": {}, "messages": None}),
            httpx.Response(200, json={"data": {"ProfileID": None}}),
            httpx.Response(200, text="not json"),
            httpx.ConnectError("down"),
        ],
        ids=["404", "500", "no-profile-id", "null-profile-id", "not-json", "network-error"],
    )
    def test_simulation_falls_back_to_buying_power_when_balance_fails(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
        balance: httpx.Response | Exception,
    ) -> None:
        lookups["balance"].mock(side_effect=[balance])
        order = respx_mock.post(ORDER_URL).respond(200, json=PLACED)

        make_client(simulation=True).buy("COMI", 1, confirm=False)

        assert json.loads(order.calls.last.request.content)["profileID"] == 5151
        assert lookups["balance"].call_count == 1
        assert lookups["buying_power"].call_count == 1

    @pytest.mark.parametrize(
        ("balance", "expected"),
        [
            (
                httpx.Response(400, text="ServiceChannel is in the Faulted state. " + "x" * 300),
                ("ServiceChannel is in the Faulted state. " + "x" * 300)[:200],
            ),
            (httpx.Response(400, json={"data": None, "messages": ["bad stock"]}), "bad stock"),
        ],
        ids=["plain-text-body", "json-messages"],
    )
    def test_balance_400_warning_has_status_and_server_message(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
        monkeypatch: pytest.MonkeyPatch,
        balance: httpx.Response,
        expected: str,
    ) -> None:
        lookups["balance"].mock(side_effect=[balance])
        respx_mock.post(ORDER_URL).respond(200, json=PLACED)
        client = make_client(simulation=True)

        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr("younit.client._log", structlog.get_logger("younit.client"))
            client.buy("COMI", 1, confirm=False)

        [warning] = [e for e in logs if e["event"] == "profile_id_balance_failed"]
        assert warning["error"] == "BadRequest"
        assert warning["status"] == 400
        assert warning["message"] == expected
        assert NORMAL_TOKENS[0] not in str(warning)
        assert lookups["buying_power"].call_count == 1

    @pytest.mark.parametrize("simulation", [False, True], ids=["real", "simulation"])
    def test_buying_power_error_surfaces_on_buy_when_both_lookups_fail(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
        simulation: bool,
    ) -> None:
        lookups["balance"].respond(404)
        lookups["buying_power"].respond(500)
        order = respx_mock.post(ORDER_URL).respond(200, json=PLACED)
        with pytest.raises(ServerError):
            make_client(simulation=simulation).buy("COMI", 1, confirm=False)
        assert order.call_count == 0
        assert lookups["balance"].call_count == 1
        assert lookups["buying_power"].call_count == 1

    @pytest.mark.parametrize(
        ("simulation", "used", "unused", "expected"),
        [(False, "buying_power", "balance", 5151), (True, "balance", "buying_power", 4242)],
        ids=["real", "simulation"],
    )
    def test_cache_is_used_on_the_second_order(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
        simulation: bool,
        used: str,
        unused: str,
        expected: int,
    ) -> None:
        order = respx_mock.post(ORDER_URL).respond(200, json=PLACED)
        cancel = respx_mock.post(f"{API}/api/v1/orders/normal/123/cancel").respond(200, json=OK)
        client = make_client(simulation=simulation)

        client.buy("COMI", 1, confirm=False)
        client.sell("COMI", 1, confirm=False)
        client.cancel_order(123)

        assert lookups[used].call_count == 1
        assert lookups[unused].call_count == 0
        assert [json.loads(c.request.content)["profileID"] for c in order.calls] == [
            expected,
            expected,
        ]
        assert json.loads(cancel.calls.last.request.content) == {"profileId": expected}

    def test_balance_is_never_signed_even_under_all_policy(self) -> None:
        path = "/core-services/embedded-trading/balance/101"
        assert needs_signing("GET", path, SigningPolicy.ALL) is False
        assert needs_signing("GET", path, SigningPolicy.ORDERS_ONLY) is False
