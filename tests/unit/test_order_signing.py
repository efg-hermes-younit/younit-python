"""Phase 1 order signing: the six order endpoints carry the trading token and a signature.

respx mocks the server; the signer is the in-process fake from test_device.py.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import conftest as conf
import httpx
import pytest
import respx
import structlog
import structlog.testing

from unit.test_device import (
    ACCESS_TOKEN,
    API,
    CHALLENGE_ANSWER,
    EFG_TOKEN_ANSWER,
    ENROLL_URL,
    ENV,
    LOGIN_URL,
    NOW,
    SECRETS,
    SERVER_NOT_ENROLLED_MESSAGE,
    STAGING_BAD_SIGNATURE,
    STAGING_DEVICE_ENROLLED,
    TOKEN_ANSWER,
    FakeSigner,
    _efg_error,
    _entry,
    _error,
    _seed,
)
from younit import _device, _state
from younit import http as http_module
from younit._device import ORDER_ROUTES, SigningPolicy, needs_signing
from younit.client import Client
from younit.exceptions import BadRequest, DeviceNotEnrolled, DeviceRejected, TradingAuthError
from younit.http import BearerTokenAuth, execute_with_retry

READ_ONLY_AUTH = f"Bearer {conf.FAKE_CLIENT_TOKEN}"
TRADING_AUTH = f"Bearer {ACCESS_TOKEN}"
SIGNATURE_NAMES = ("X-Device-Id", "X-Timestamp", "X-Request-ID", "X-Content-SHA256", "X-Signature")
STOCKS = [{"stockId": 101, "symbol": "COMI", "reuterCode": "COMI.CA", "marketId": 1}]
OK = {"data": True, "messages": []}
PLACED = {"data": {"result": True, "orderId": 1001}, "messages": [""], "status": 1}


class SigningFake(FakeSigner):
    """FakeSigner with a new request ID per signature and the real body hash."""

    def sign_request(self, method: str, target: str, body: bytes) -> dict[str, str]:
        headers = super().sign_request(method, target, body)
        digest = hashlib.sha256(body).digest()
        headers["X-Content-SHA256"] = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        headers["X-Request-ID"] = f"00000000-0000-4000-8000-{len(self.sign_calls):012d}"
        return headers


@pytest.fixture(autouse=True)
def contract_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover contract 0.1.0: trading token from the signed login."""
    monkeypatch.setattr(_device, "TOKEN_MODE", "trading")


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
def make_client(signer: SigningFake, respx_mock: respx.MockRouter) -> Any:
    clients: list[Client] = []
    respx_mock.post(ENV.token_url).respond(200, json=conf.CLIENT_TOKEN_RESPONSE)
    respx_mock.get(f"{API}/api/stocks/market/1").respond(200, json=STOCKS)
    respx_mock.get(f"{API}/api/stocks/market/18").respond(200, json=[])

    def _make(policy: SigningPolicy = SigningPolicy.ORDERS_ONLY) -> Client:
        c = Client(
            trading_id=conf.FAKE_TRADING_ID,
            api_key=conf.FAKE_API_KEY,
            lazy_auth=True,
            lazy_symbols=True,
            _environment=ENV,
            _signer=signer,  # type: ignore[arg-type]
            _signing_policy=policy,
        )
        c._device._now = lambda: NOW
        c._cached_profile_id = 4242
        clients.append(c)
        return c

    yield _make
    for c in clients:
        c.close()


@pytest.fixture
def enrolled(state_dir: Path) -> None:
    _seed(state_dir, device_id="fake-device", status="enrolled", attempts=[])


def _buying_power(respx_mock: respx.MockRouter) -> respx.Route:
    return respx_mock.get(f"{API}/api/v1/trading/buying-power/normal/101").respond(
        200, json={"data": {"profileID": 4242, "rawValue": 1000.0}, "messages": []}
    )


def _quote(respx_mock: respx.MockRouter) -> respx.Route:
    return respx_mock.get(f"{API}/api/stocks/stock-trading-info/1/101").respond(
        200, json={"data": {"securityID": 101, "minPrice": 0, "maxPrice": 0}}
    )


def _assert_signed(request: httpx.Request, signer: SigningFake) -> None:
    assert request.headers["Authorization"] == TRADING_AUTH
    for name in SIGNATURE_NAMES:
        assert name in request.headers
    assert (request.method, request.url.raw_path.decode(), request.content) in signer.sign_calls


def _assert_read_only(request: httpx.Request) -> None:
    assert request.headers["Authorization"] == READ_ONLY_AUTH
    for name in (*SIGNATURE_NAMES, "X-API-Key"):
        assert name not in request.headers


ORDER_CASES: list[tuple[str, str, str, Callable[[Client], Any], bool]] = [
    (
        "POST",
        "/api/v1/orders/normal",
        "buy_limit",
        lambda c: c.buy("COMI", 1, 65.0, confirm=False),
        True,
    ),
    ("POST", "/api/v1/orders/normal", "sell", lambda c: c.sell("COMI", 1, confirm=False), False),
    (
        "PATCH",
        "/api/v1/orders/normal/456",
        "amend_order",
        lambda c: c.amend_order(456, price=20.0),
        False,
    ),
    (
        "POST",
        "/api/v1/orders/normal/123/cancel",
        "cancel_order",
        lambda c: c.cancel_order(123),
        False,
    ),
    ("POST", "/api/v1/orders/fund", "buy_fund", lambda c: c.buy_fund(42, 10, 100.5), False),
    (
        "PATCH",
        "/api/v1/orders/fund/789",
        "amend_fund_order",
        lambda c: c.amend_fund_order(789, qty=15, price=22.5),
        False,
    ),
    (
        "POST",
        "/api/v1/orders/fund/789/cancel",
        "cancel_fund_order",
        lambda c: c.cancel_fund_order(789),
        False,
    ),
]


class TestPolicy:
    def test_order_routes_are_exactly_the_six(self) -> None:
        assert {(m, p) for m, p in ORDER_ROUTES} == {
            ("POST", "/api/v1/orders/normal"),
            ("PATCH", "/api/v1/orders/normal/{orderId}"),
            ("POST", "/api/v1/orders/normal/{orderId}/cancel"),
            ("POST", "/api/v1/orders/fund"),
            ("PATCH", "/api/v1/orders/fund/{orderId}"),
            ("POST", "/api/v1/orders/fund/{orderId}/cancel"),
        }

    @pytest.mark.parametrize(
        ("method", "path", "expected"),
        [
            ("POST", "/api/v1/orders/normal", True),
            ("PATCH", "/api/v1/orders/fund/7", True),
            ("POST", "/api/v1/orders/fund/7/cancel", True),
            ("GET", "/api/v1/orders/7/info", False),
            ("PATCH", "/api/v1/orders/normal/7/extra", False),
            ("POST", "/api/v1/orders/normal/7", False),
            ("POST", "/core-services/Orders", False),
            ("GET", "/api/v1/trading/buying-power/normal/101", False),
        ],
    )
    def test_orders_only(self, method: str, path: str, expected: bool) -> None:
        assert needs_signing(method, path, SigningPolicy.ORDERS_ONLY) is expected

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("/api/account-utils/GetAccountInfo", True),
            ("/api/public-keys/token", False),
            (_device.ENROLL_PATH, False),
            (_device.SIGNED_LOGIN_PATH, False),
        ],
    )
    def test_all(self, path: str, expected: bool) -> None:
        assert needs_signing("POST", path, SigningPolicy.ALL) is expected


@pytest.mark.usefixtures("enrolled")
class TestOrderRequestsAreSigned:
    @pytest.mark.parametrize(("method", "path", "name", "call", "uses_quote"), ORDER_CASES)
    def test_order_call(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        respx_mock: respx.MockRouter,
        method: str,
        path: str,
        name: str,
        call: Callable[[Client], Any],
        uses_quote: bool,
    ) -> None:
        bp = _buying_power(respx_mock)
        quote = _quote(respx_mock)
        login = respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        answer = PLACED if path in ("/api/v1/orders/normal", "/api/v1/orders/fund") else OK
        order = respx_mock.request(method, f"{API}{path}").respond(200, json=answer)

        call(make_client())

        sent = order.calls.last.request
        _assert_signed(sent, signer)
        order_signs = [c for c in signer.sign_calls if c[1] != _device.SIGNED_LOGIN_PATH]
        assert order_signs == [(method, path, sent.content)]
        assert login.call_count == 1
        if name in ("buy_limit", "sell"):
            assert bp.call_count == 0  # profile_id comes from the session cache
        if uses_quote:
            _assert_read_only(quote.calls.last.request)
        if name == "cancel_fund_order":
            assert sent.content == b"{}"

    def test_all_policy_signs_data_calls_with_query(
        self, make_client: Callable[..., Client], signer: SigningFake, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        route = respx_mock.get(f"{API}/api/portfolio/GetPortfolioSummary").respond(
            200, json={"data": {"totalCash": 1.0}}
        )
        make_client(SigningPolicy.ALL).portfolio()
        sent = route.calls.last.request
        _assert_signed(sent, signer)
        assert ("GET", "/api/portfolio/GetPortfolioSummary?marketId=1", b"") in signer.sign_calls


class TestEnrollOnFirstOrder:
    def test_enrolls_once_then_signs(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        state_dir: Path,
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        order = respx_mock.post(f"{API}/api/v1/orders/fund/789/cancel").respond(200, json=OK)
        client = make_client()
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_device, "_log", structlog.get_logger("younit._device"))
            client.cancel_fund_order(789)
            client.cancel_fund_order(789)
        assert enroll.call_count == 1
        assert [c for c in signer.calls if c[0] == "activate"] == [
            ("activate", CHALLENGE_ANSWER["challenge"])
        ]
        assert order.call_count == 2
        _assert_signed(order.calls.last.request, signer)
        assert _entry(state_dir)["status"] == "enrolled"
        notices = [e for e in logs if e["event"] == _device._ENROLLING_NOW_MESSAGE]
        assert len(notices) == 1
        assert notices[0]["log_level"] == "info"


@pytest.mark.usefixtures("enrolled")
class TestTokenRefresh:
    def test_token_expired_refreshes_and_resends_once(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter
    ) -> None:
        login = respx_mock.post(LOGIN_URL).mock(
            side_effect=[
                httpx.Response(200, json=TOKEN_ANSWER),
                httpx.Response(200, json={**TOKEN_ANSWER, "access_token": "fresh-trading-token"}),
            ]
        )
        order = respx_mock.patch(f"{API}/api/v1/orders/normal/456").mock(
            side_effect=[_error(401, "token_expired"), httpx.Response(200, json=OK)]
        )
        assert make_client().amend_order(456, price=20.0) is True
        first, second = (call.request for call in order.calls)
        assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]
        assert second.headers["Authorization"] == "Bearer fresh-trading-token"
        assert login.call_count == 2

    @pytest.mark.parametrize("code", ["token_expired", "invalid_token"])
    def test_second_refusal_is_raised_not_looped(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter, code: str
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        order = respx_mock.patch(f"{API}/api/v1/orders/normal/456").mock(
            return_value=_error(401, code, "expired again")
        )
        with pytest.raises(TradingAuthError) as caught:
            make_client().amend_order(456, price=20.0)
        assert caught.value.code == code
        assert caught.value.message == "expired again"
        assert order.call_count == 2


@pytest.mark.usefixtures("enrolled")
class TestRetries:
    def test_network_retry_is_signed_again(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # No order route is retryable (all are POST/PATCH), so use a signed GET under ALL.
        monkeypatch.setattr(http_module, "_RETRY_BACKOFF_BASE", 0)
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        path = "/api/account-utils/GetAccountInfo"
        route = respx_mock.get(f"{API}{path}").mock(
            side_effect=[httpx.ConnectError("boom"), httpx.Response(200, json={"data": {}})]
        )
        client = make_client(SigningPolicy.ALL)
        execute_with_retry(
            client._http,
            "GET",
            f"{API}{path}",
            path,
            token_getter=lambda: "read-only",
            default_headers={},
        )
        assert route.call_count == 2
        first, second = (call.request for call in route.calls)
        assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]
        assert second.headers["Authorization"] == TRADING_AUTH
        assert len([c for c in signer.sign_calls if c[1] == path]) == 2

    @pytest.mark.parametrize(("method", "template"), ORDER_ROUTES)
    def test_order_routes_are_never_retried(self, method: str, template: str) -> None:
        path = template.replace("{orderId}", "7")
        assert not http_module._should_retry(method, path, 0, httpx.ConnectError("x"), None)

    def test_place_order_is_not_retried_on_network_error(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        path = "/api/v1/orders/normal"
        route = respx_mock.post(f"{API}{path}").mock(side_effect=httpx.ConnectError("boom"))
        client = make_client()
        with pytest.raises(httpx.ConnectError):
            execute_with_retry(
                client._http,
                "POST",
                f"{API}{path}",
                path,
                token_getter=lambda: "read-only",
                default_headers={},
                content=b"{}",
            )
        assert route.call_count == 1


@pytest.mark.usefixtures("enrolled")
class TestOrderErrors:
    @pytest.mark.parametrize("status", [401, 403])
    def test_refusal_without_contract_json_is_the_placeholder(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter, status: int
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        respx_mock.post(f"{API}/api/v1/orders/normal/123/cancel").respond(status, text="denied")
        with pytest.raises(DeviceNotEnrolled) as caught:
            make_client().cancel_order(123)
        assert caught.value.message == (
            "The server refused this order: this computer must be enrolled to trade. "
            "Call client.enroll_device()."
        )
        assert caught.value.status_code == status
        assert caught.value.response_body == "denied"

    @pytest.mark.parametrize(
        ("status", "code", "error"),
        [
            (401, "bad_signature", TradingAuthError),
            (401, "stale_timestamp", TradingAuthError),
            (409, "replayed_request", TradingAuthError),
            (403, "device_other_client", DeviceRejected),
        ],
    )
    def test_contract_json_maps(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        status: int,
        code: str,
        error: type[Exception],
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        respx_mock.post(f"{API}/api/v1/orders/normal/123/cancel").mock(
            return_value=_error(status, code)
        )
        with pytest.raises(error) as caught:
            make_client().cancel_order(123)
        assert caught.value.code == code  # type: ignore[attr-defined]
        assert "server says no" in caught.value.message  # type: ignore[attr-defined]

    def test_device_revoked_removes_enrolled_status(
        self, make_client: Callable[..., Client], state_dir: Path, respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        respx_mock.post(f"{API}/api/v1/orders/fund/789/cancel").mock(
            return_value=_error(403, "device_revoked")
        )
        client = make_client()
        with pytest.raises(DeviceRejected):
            client.cancel_fund_order(789)
        assert "status" not in _entry(state_dir)

    def test_device_not_enrolled_on_place_order_then_enrolls_again(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        state_dir: Path,
        respx_mock: respx.MockRouter,
    ) -> None:
        _buying_power(respx_mock)
        login = respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        enroll = respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        order = respx_mock.post(f"{API}/api/v1/orders/normal").mock(
            side_effect=[_error(403, "device_not_enrolled"), httpx.Response(200, json=PLACED)]
        )
        client = make_client()

        with pytest.raises(DeviceNotEnrolled) as caught:
            client.buy("COMI", 1, confirm=False)
        assert caught.value.message == SERVER_NOT_ENROLLED_MESSAGE
        assert caught.value.code == "device_not_enrolled"
        assert caught.value.status_code == 403
        assert "server says no" in caught.value.response_body
        assert order.call_count == 1
        assert "status" not in _entry(state_dir)
        assert enroll.call_count == 0

        assert client.buy("COMI", 1, confirm=False).order_id == 1001
        assert enroll.call_count == 1
        assert order.call_count == 2
        assert login.call_count == 2
        assert _entry(state_dir)["status"] == "enrolled"
        enroll_at = next(i for i, c in enumerate(respx_mock.calls) if c.request.url == ENROLL_URL)
        resent_at = max(
            i
            for i, c in enumerate(respx_mock.calls)
            if c.request.url == f"{API}/api/v1/orders/normal"
        )
        assert enroll_at < resent_at
        _assert_signed(order.calls.last.request, signer)

    def test_html_gateway_page_keeps_api_error(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        respx_mock.post(f"{API}/api/v1/orders/fund/789/cancel").respond(
            200, text="<html>Request Rejected</html>", headers={"content-type": "text/html"}
        )
        with pytest.raises(Exception, match="gateway rejected") as caught:
            make_client().cancel_fund_order(789)
        assert type(caught.value).__name__ == "APIError"


@pytest.mark.usefixtures("enrolled")
class TestOrderErrorsEfgStyle:
    """EFG style order refusals: {"data": {}, "messages": [...]}."""

    @pytest.mark.parametrize("style", ["contract", "efg"])
    def test_bad_signature(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter, style: str
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=EFG_TOKEN_ANSWER)
        answer = (
            _error(401, "bad_signature", STAGING_BAD_SIGNATURE)
            if style == "contract"
            else httpx.Response(401, json={"data": {}, "messages": [STAGING_BAD_SIGNATURE]})
        )
        order = respx_mock.post(f"{API}/api/v1/orders/normal/123/cancel").mock(return_value=answer)
        with pytest.raises(TradingAuthError) as caught:
            make_client().cancel_order(123)
        assert caught.value.code == "bad_signature"
        assert caught.value.message == STAGING_BAD_SIGNATURE
        assert order.call_count == 1

    @pytest.mark.parametrize("status", [401, 403])
    def test_unknown_message_keeps_placeholder_with_server_text(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter, status: int
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        respx_mock.post(f"{API}/api/v1/orders/fund/789/cancel").mock(
            return_value=_efg_error(status, "profile is suspended")
        )
        with pytest.raises(DeviceNotEnrolled) as caught:
            make_client().cancel_fund_order(789)
        assert caught.value.code == "order_refused"
        assert caught.value.message == (
            "The server refused this order: this computer must be enrolled to trade. "
            "Call client.enroll_device(). Server message: profile is suspended"
        )
        assert caught.value.status_code == status

    def test_efg_answer_without_messages_keeps_the_plain_placeholder(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        respx_mock.post(f"{API}/api/v1/orders/normal/123/cancel").respond(
            403, json={"data": {}, "messages": None}
        )
        with pytest.raises(DeviceNotEnrolled) as caught:
            make_client().cancel_order(123)
        assert caught.value.message == (
            "The server refused this order: this computer must be enrolled to trade. "
            "Call client.enroll_device()."
        )

    def test_unknown_message_on_other_status_keeps_http_mapping(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        respx_mock.post(f"{API}/api/v1/orders/normal/123/cancel").mock(
            return_value=_efg_error(400, "order not found")
        )
        with pytest.raises(BadRequest) as caught:
            make_client().cancel_order(123)
        assert "order not found" in caught.value.message

    def test_device_already_enrolled_phrase_maps_on_orders(
        self, make_client: Callable[..., Client], respx_mock: respx.MockRouter
    ) -> None:
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        respx_mock.post(f"{API}/api/v1/orders/normal/123/cancel").mock(
            return_value=_efg_error(400, STAGING_DEVICE_ENROLLED)
        )
        with pytest.raises(DeviceRejected) as caught:
            make_client().cancel_order(123)
        assert caught.value.code == "chip_other_client"


class TestReadOnlyUnchanged:
    def test_no_signer_no_state_and_identical_requests(
        self, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        signer_factory = MagicMock(side_effect=AssertionError("Signer must not be created"))
        monkeypatch.setattr("younit.client.Signer", signer_factory)
        monkeypatch.setattr(_state, "state_dir", MagicMock(side_effect=AssertionError("no state")))
        respx_mock.post(ENV.token_url).respond(200, json=conf.CLIENT_TOKEN_RESPONSE)
        info = respx_mock.get(f"{API}/api/account-utils/GetAccountInfo").respond(
            200, json={"data": {}}
        )
        history = respx_mock.get(f"{API}/api/v1/orders/7/info").respond(200, json={"data": None})

        def _requests(old_auth: bool) -> list[tuple[str, str, bytes, dict[str, str]]]:
            c = Client(
                trading_id=conf.FAKE_TRADING_ID,
                api_key=conf.FAKE_API_KEY,
                lazy_auth=True,
                lazy_symbols=True,
                _environment=ENV,
            )
            if old_auth:
                c._http.auth = BearerTokenAuth(c._authorization, c._refresh_authorization)
            try:
                c.account_info()
                c.get_order(7)
            finally:
                c.close()
            sent = [info.calls.last.request, history.calls.last.request]
            return [(r.method, str(r.url), r.content, dict(r.headers)) for r in sent]

        new = _requests(old_auth=False)
        old = _requests(old_auth=True)
        assert new == old
        for _method, _url, _content, headers in new:
            assert headers["authorization"] == READ_ONLY_AUTH
            assert not {n.lower() for n in SIGNATURE_NAMES} & set(headers)
        signer_factory.assert_not_called()


class TestLogging:
    def test_no_secrets_in_logs(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=CHALLENGE_ANSWER)
        respx_mock.post(LOGIN_URL).respond(200, json=TOKEN_ANSWER)
        respx_mock.patch(f"{API}/api/v1/orders/normal/456").mock(
            side_effect=[_error(401, "token_expired"), httpx.Response(200, json=OK)]
        )
        client = make_client()
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_device, "_log", structlog.get_logger("younit._device"))
            client.amend_order(456, price=20.0)
        captured = capsys.readouterr()
        text = json.dumps(logs, default=str) + captured.out + captured.err
        for secret in SECRETS:
            assert secret not in text
