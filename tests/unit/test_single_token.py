"""EFG gateway design: one normal token, signed orders, enrollment without a signed login.

TOKEN_MODE "single" with ACTIVATION "off" or "first_signed_request", and the profile_id
resolution order (override, balance endpoint, buying power, cache). respx mocks the server.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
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
    ConfigError,
    DeviceNotEnrolled,
    ServerError,
    TradingAuthError,
)

NORMAL_TOKENS = ("normal-token-1", "normal-token-2")
BALANCE_URL = f"{API}/core-services/embedded-trading/balance/101"
BUYING_POWER_URL = f"{API}/api/v1/trading/buying-power/normal/101"
FUND_CANCEL_URL = f"{API}/api/v1/orders/fund/789/cancel"
ORDER_URL = f"{API}/api/v1/orders/normal"
ENROLLMENT_HEADERS = ("X-Enrollment-Id", "X-Activation")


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

    def _make(
        profile_id: int | None = None, policy: SigningPolicy = SigningPolicy.ORDERS_ONLY
    ) -> Client:
        c = Client(
            trading_id=conf.FAKE_TRADING_ID,
            api_key=conf.FAKE_API_KEY,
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


def _order_signs(signer: SigningFake) -> list[tuple[str, str, bytes]]:
    return [c for c in signer.sign_calls if c[1] != SIGNED_LOGIN_PATH]


def _assert_normal_token_and_signature(request: httpx.Request, token: str) -> None:
    assert request.headers["Authorization"] == f"Bearer {token}"
    for name in SIGNATURE_NAMES:
        assert name in request.headers
    assert "X-API-Key" not in request.headers


class TestModes:
    def test_defaults_are_the_efg_design(self) -> None:
        assert (_device.TOKEN_MODE, _device.ACTIVATION) == ("single", "off")

    @pytest.mark.parametrize(
        ("token_mode", "activation"),
        [
            ("single", "login"),
            ("trading", "off"),
            ("trading", "first_signed_request"),
            ("x", "off"),
        ],
    )
    def test_unsupported_combination_is_rejected(
        self,
        make_client: Callable[..., Client],
        monkeypatch: pytest.MonkeyPatch,
        token_mode: str,
        activation: str,
    ) -> None:
        monkeypatch.setattr(_device, "TOKEN_MODE", token_mode)
        monkeypatch.setattr(_device, "ACTIVATION", activation)
        with pytest.raises(ConfigError, match="Unsupported device binding mode"):
            make_client()


class TestSingleTokenActivationOff:
    @pytest.fixture(autouse=True)
    def _mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_device, "TOKEN_MODE", "single")
        monkeypatch.setattr(_device, "ACTIVATION", "off")

    @pytest.mark.parametrize(
        "answer",
        [EFG_SUCCESS_ANSWER, EFG_ALREADY_ANSWER, EFG_ALREADY_ACTIVE_ANSWER],
        ids=["success", "already-enrolled", "staging-already-active"],
    )
    def test_enroll_registers_and_posts_only(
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
        assert client._device._pending_activation is None
        entry = _entry(state_dir)
        assert entry["status"] == "enrolled"
        assert entry["device_id"] == DEVICE_ID
        assert client._device.is_enrolled()

    def test_enrolling_on_first_order_logs_without_administrator_text(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_ALREADY_ACTIVE_ANSWER)
        respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        client = make_client()
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_device, "_log", structlog.get_logger("younit._device"))
            client.cancel_fund_order(789)
        notices = [e for e in logs if str(e["event"]).startswith("This computer is not enrolled")]
        assert [(e["event"], e["log_level"]) for e in notices] == [
            ("This computer is not enrolled for trading. Enrolling now.", "info")
        ]
        assert not [e for e in logs if "administrator" in str(e["event"])]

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
        for name in ENROLLMENT_HEADERS:
            assert name not in sent.headers
        assert _order_signs(signer) == [("POST", "/api/v1/orders/fund/789/cancel", b"{}")]
        assert not [c for c in signer.calls if c[0] == "activate"]
        assert enroll.call_count == 1
        assert login_route.call_count == 0
        assert token_route.call_count == 1
        assert _entry(state_dir)["status"] == "enrolled"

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


class TestSingleTokenFirstSignedRequest:
    @pytest.fixture(autouse=True)
    def _mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_device, "TOKEN_MODE", "single")
        monkeypatch.setattr(_device, "ACTIVATION", "first_signed_request")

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

        client.enroll_device()
        assert [c for c in signer.calls if c[0] == "activate"] == [("activate", CHALLENGE)]
        client.cancel_fund_order(789)
        client.cancel_fund_order(789)

        first, second = (call.request for call in order.calls)
        assert first.headers["X-Enrollment-Id"] == ENROLLMENT_ID
        assert first.headers["X-Activation"] == ACTIVATION
        for name in ENROLLMENT_HEADERS:
            assert name not in second.headers
        _assert_normal_token_and_signature(first, NORMAL_TOKENS[0])
        _assert_normal_token_and_signature(second, NORMAL_TOKENS[0])
        assert [c for c in signer.calls if c[0] == "activate"] == [("activate", CHALLENGE)]
        assert enroll.call_count == 1
        assert login_route.call_count == 0
        assert _entry(state_dir)["status"] == "enrolled"

    def test_enroll_on_first_order_sends_activation_on_that_order(
        self,
        make_client: Callable[..., Client],
        signer: SigningFake,
        respx_mock: respx.MockRouter,
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        order = respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        client = make_client()

        client.cancel_fund_order(789)
        client.cancel_fund_order(789)

        first, second = (call.request for call in order.calls)
        assert first.headers["X-Enrollment-Id"] == ENROLLMENT_ID
        assert first.headers["X-Activation"] == ACTIVATION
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

        assert not [c for c in signer.calls if c[0] == "activate"]
        for name in ENROLLMENT_HEADERS:
            assert name not in order.calls.last.request.headers

    def test_enrolling_on_first_order_logs_administrator_text(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        client = make_client()
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_device, "_log", structlog.get_logger("younit._device"))
            client.cancel_fund_order(789)
        notices = [e for e in logs if str(e["event"]).startswith("This computer is not enrolled")]
        assert [(e["event"], e["log_level"]) for e in notices] == [
            (
                "This computer is not enrolled for trading. Enrolling now; "
                "Windows will ask for administrator permission once.",
                "info",
            )
        ]

    def test_secrets_never_in_device_json_or_logs(
        self,
        make_client: Callable[..., Client],
        state_dir: Path,
        respx_mock: respx.MockRouter,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        respx_mock.post(ENROLL_URL).respond(200, json=EFG_SUCCESS_ANSWER)
        respx_mock.post(FUND_CANCEL_URL).respond(200, json=OK)
        client = make_client()
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_device, "_log", structlog.get_logger("younit._device"))
            client.enroll_device()
            client.cancel_fund_order(789)
        captured = capsys.readouterr()
        device_json = _state_text(state_dir)
        text = json.dumps(logs, default=str) + captured.out + captured.err + device_json
        for secret in (*SECRETS, *NORMAL_TOKENS):
            assert secret not in text
        assert ENROLLMENT_ID not in device_json
        assert set(json.loads(device_json)[conf.FAKE_TRADING_ID]) == {
            "attempts",
            "device_id",
            "enrolled_at",
            "status",
        }


@pytest.mark.usefixtures("enrolled")
class TestProfileId:
    @pytest.fixture(autouse=True)
    def _mode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(_device, "TOKEN_MODE", "single")
        monkeypatch.setattr(_device, "ACTIVATION", "off")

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

    def test_override_wins_without_any_http_call(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
    ) -> None:
        client = make_client(profile_id=777)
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

    def test_balance_is_used_next_with_the_normal_token_unsigned(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
    ) -> None:
        order = respx_mock.post(ORDER_URL).respond(200, json=PLACED)

        assert make_client().buy("COMI", 1, confirm=False).order_id == 1001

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
        assert make_client().profile_id == 4242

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
    def test_falls_back_to_buying_power_when_balance_fails(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
        balance: httpx.Response | Exception,
    ) -> None:
        lookups["balance"].mock(side_effect=[balance])
        order = respx_mock.post(ORDER_URL).respond(200, json=PLACED)

        make_client().buy("COMI", 1, confirm=False)

        assert json.loads(order.calls.last.request.content)["profileID"] == 5151
        assert lookups["buying_power"].call_count == 1

    def test_buying_power_error_still_surfaces_on_buy(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
    ) -> None:
        lookups["balance"].respond(404)
        lookups["buying_power"].respond(500)
        order = respx_mock.post(ORDER_URL).respond(200, json=PLACED)
        with pytest.raises(ServerError):
            make_client().buy("COMI", 1, confirm=False)
        assert order.call_count == 0

    def test_cache_is_used_on_the_second_order(
        self,
        make_client: Callable[..., Client],
        respx_mock: respx.MockRouter,
        lookups: dict[str, respx.Route],
    ) -> None:
        order = respx_mock.post(ORDER_URL).respond(200, json=PLACED)
        cancel = respx_mock.post(f"{API}/api/v1/orders/normal/123/cancel").respond(200, json=OK)
        client = make_client()

        client.buy("COMI", 1, confirm=False)
        client.sell("COMI", 1, confirm=False)
        client.cancel_order(123)

        assert lookups["balance"].call_count == 1
        assert lookups["buying_power"].call_count == 0
        assert [json.loads(c.request.content)["profileID"] for c in order.calls] == [4242, 4242]
        assert json.loads(cancel.calls.last.request.content) == {"profileId": 4242}

    def test_balance_is_never_signed_even_under_all_policy(self) -> None:
        path = "/core-services/embedded-trading/balance/101"
        assert needs_signing("GET", path, SigningPolicy.ALL) is False
        assert needs_signing("GET", path, SigningPolicy.ORDERS_ONLY) is False
