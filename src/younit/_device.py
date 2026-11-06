"""Internal: device enrollment, the signed trading login and per-request signing.

Contract v0.1.0. Phase 1: only the six order endpoints are signed by default.
Server answers are read in the contract style and in EFG's response style
({"data": {...}, "messages": [...]}, camelCase fields).
TOKEN_MODE and ACTIVATION select EFG's gateway design (the default) or contract 0.1.0.
"""

from __future__ import annotations

import enum
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from younit import _state
from younit._signer import Signer
from younit.config import Settings
from younit.exceptions import (
    ConfigError,
    DeviceBindingError,
    DeviceNotEnrolled,
    DeviceRejected,
    EnrollmentError,
    EnrollmentExpired,
    EnrollmentRateLimited,
    InvalidCredentials,
    NoSecurityChip,
    SignerError,
    SignerPermissionError,
    TradingAuthError,
)
from younit.http import BearerTokenAuth, raise_for_status
from younit.logging import get_logger

_log = get_logger(__name__)

ENROLL_PATH = "/api/public-keys/devices/enroll"
# Contract proposal (CONTRACT.md section 4); to be confirmed with the server team.
SIGNED_LOGIN_PATH = "/v1/token"
READ_ONLY_LOGIN_PATH = "/api/public-keys/token"
BALANCE_PATH_PREFIX = "/core-services/embedded-trading/balance/"

# Code-only switches; never read from the environment or Settings.
# TOKEN_MODE "single" (EFG gateway, verified on staging 2026-11-06): signed requests carry
# the normal token from READ_ONLY_LOGIN_PATH; there is no signed login and no trading token.
# TOKEN_MODE "trading" (contract 0.1.0): signed requests carry a token from SIGNED_LOGIN_PATH.
TOKEN_MODE = "single"  # noqa: S105 - a mode name, not a secret
# ACTIVATION "off" (EFG): enroll registers and posts the key only; the server marks the device
# enrolled on its first verified signed request. "first_signed_request": the activation secret
# is sent once, on the first signed request. "login" (contract 0.1.0): sent on the signed login.
ACTIVATION = "off"
_SUPPORTED_MODES = frozenset(
    {("single", "off"), ("single", "first_signed_request"), ("trading", "login")}
)


class SigningPolicy(enum.Enum):
    """Which API requests carry the trading token and a chip signature."""

    ORDERS_ONLY = "orders_only"
    ALL = "all"


ORDER_ROUTES: tuple[tuple[str, str], ...] = (
    ("POST", "/api/v1/orders/normal"),
    ("PATCH", "/api/v1/orders/normal/{orderId}"),
    ("POST", "/api/v1/orders/normal/{orderId}/cancel"),
    ("POST", "/api/v1/orders/fund"),
    ("PATCH", "/api/v1/orders/fund/{orderId}"),
    ("POST", "/api/v1/orders/fund/{orderId}/cancel"),
)
_ORDER_ROUTE_PATTERNS = tuple(
    (method, re.compile(re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(template)) + r"\Z"))
    for method, template in ORDER_ROUTES
)
_NEVER_SIGNED_PATHS = frozenset({READ_ONLY_LOGIN_PATH, ENROLL_PATH, SIGNED_LOGIN_PATH})
_REFRESH_CODES = frozenset({"token_expired", "invalid_token"})
_ORDER_REFUSED_MESSAGE = (
    "The server refused this order: this computer must be enrolled to trade. "
    "Call client.enroll_device()."
)
_ENROLLING_NOW_MESSAGE = (
    "This computer is not enrolled for trading. Enrolling now; "
    "Windows will ask for administrator permission once."
)
# ACTIVATION "off" runs no activate, so there is no administrator prompt.
_ENROLLING_NOW_NO_PROMPT_MESSAGE = "This computer is not enrolled for trading. Enrolling now."


def is_order_route(method: str, path: str) -> bool:
    """True for the six order endpoints (path relative to the API base, no query)."""
    method = method.upper()
    return any(m == method and p.match(path) for m, p in _ORDER_ROUTE_PATTERNS)


def needs_signing(method: str, path: str, policy: SigningPolicy) -> bool:
    """Whether a request (path relative to the API base, no query) must be signed."""
    if policy is SigningPolicy.ALL:
        return path not in _NEVER_SIGNED_PATHS and not path.startswith(BALANCE_PATH_PREFIX)
    return is_order_route(method, path)


_LOGIN_BODY = b"{}"
_MAX_ATTEMPTS_PER_HOUR = 3
_RATE_WINDOW = timedelta(hours=1)
_REFRESH_MARGIN_SECONDS = 30.0
_STATE_FILE = "device.json"

_NOT_ENROLLED_MESSAGE = (
    "This computer is not enrolled for trading. Call client.enroll_device() to enroll it."
)
_REJECTED_MESSAGE = (
    "This computer cannot be used for trading on this account. Please contact support."
)
_SERVER_NOT_ENROLLED_MESSAGE = (
    "The server does not recognise this computer as enrolled. "
    "Call client.enroll_device() to enroll it again."
)
_CLOCK_HINT = " Check that this computer's clock is set correctly."

_REJECTED_CODES = frozenset(
    {
        "client_has_device",
        "chip_other_client",
        "device_other_client",
        "device_revoked",
    }
)
# Server answers that end the local enrollment.
_UNENROLL_CODES = frozenset({"device_not_enrolled", "device_revoked"})
_TRADING_AUTH_CODES = frozenset(
    {
        "signature_required",
        "body_hash_mismatch",
        "bad_signature",
        "stale_timestamp",
        "replayed_request",
        "invalid_token",
        "token_expired",
        "token_device_mismatch",
        "token_ip_mismatch",
    }
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class TradingToken:
    """A trading token held in memory only."""

    access_token: str = field(repr=False)
    token_type: str
    expires_in: int
    expires_at: float  # time.monotonic() deadline


# Staging wording (EFG response style) as of 2026-11-06, matched case-insensitively.
# To be replaced by codes if the server adds them.
_MESSAGE_CODES: dict[str, str] = {
    "the user already has a device binded": "client_has_device",
    "the device is already enrolled": "chip_other_client",
    "the request signature could not be verified": "bad_signature",
}


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _unwrap(payload: dict[str, Any]) -> dict[str, Any]:
    """EFG style wraps fields in {"data": {...}}; the contract style puts them at the top."""
    data = payload.get("data")
    return data if isinstance(data, dict) else payload


def _field(fields: dict[str, Any], name: str) -> Any:  # noqa: ANN401
    """Read a snake_case field, or its camelCase spelling."""
    value = fields.get(name)
    if value is None:
        head, *rest = name.split("_")
        value = fields.get(head + "".join(part.title() for part in rest))
    return value


def _first_message(payload: dict[str, Any]) -> str | None:
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return None
    return next((m for m in messages if isinstance(m, str) and m.strip()), None)


def _server_error(response: httpx.Response) -> tuple[str | None, str | None]:
    """Return (code, message) from a contract or EFG style error answer."""
    payload = _json_object(response)
    if payload is None:
        return None, None
    fields = _unwrap(payload)
    code = fields.get("error", payload.get("error"))
    if isinstance(code, str):
        message = fields.get("message", payload.get("message"))
        return code, message if isinstance(message, str) and message else None
    text = _first_message(payload)
    if text is None:
        return None, None
    return _MESSAGE_CODES.get(text.strip().lower()), text


def _contract_code(response: httpx.Response) -> str | None:
    return _server_error(response)[0]


def _raise_server_error(response: httpx.Response) -> None:
    """Raise the exception for a contract error answer; fall back to the HTTP mapping."""
    code, message = _server_error(response)
    if code is None:
        # raise_for_status puts the server's "messages" text in the exception message.
        raise_for_status(response)
        detail = f": {message}" if message else ""
        raise DeviceBindingError(f"Unexpected HTTP {response.status_code} from the server{detail}.")
    message = message or code

    if code == "too_many_enrollments":
        raise EnrollmentRateLimited(message, code=code)
    if code == "enrollment_expired":
        raise EnrollmentExpired(message, code=code)
    if code in ("activation_failed", "attestation_rejected"):
        raise EnrollmentError(message, code=code)
    if code == "device_not_enrolled":
        raise DeviceNotEnrolled(
            _SERVER_NOT_ENROLLED_MESSAGE,
            code=code,
            status_code=response.status_code,
            response_body=response.text,
        )
    if code in _REJECTED_CODES:
        raise DeviceRejected(f"{_REJECTED_MESSAGE} ({message})", code=code)
    if code == "invalid_api_key":
        raise InvalidCredentials(message, code=code, status_code=response.status_code)
    if code in _TRADING_AUTH_CODES:
        hint = _CLOCK_HINT if code == "stale_timestamp" else ""
        raise TradingAuthError(f"{message}{hint}", code=code)
    raise_for_status(response)
    raise DeviceBindingError(message, code=code)


_ALREADY_ENROLLED_STATUSES = frozenset({"already_enrolled", "enrolled", "success"})


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _parse_enroll_answer(response: httpx.Response) -> dict[str, Any]:
    """Normalise a contract or EFG style enroll answer to the contract field names.

    The fields decide the flow, not the status word: staging answers a challenge
    with status "success", the contract with "challenge". Staging answers a device
    that is already active with status "success", an empty challenge and an
    enrollmentId; that is already enrolled.
    """
    payload = _json_object(response)
    if payload is None:
        raise EnrollmentError("Unexpected enrollment answer.", code="bad_response")
    fields = _unwrap(payload)
    status = _field(fields, "status")
    device_id = _field(fields, "device_id")
    enrollment_id = _field(fields, "enrollment_id")
    challenge = _field(fields, "challenge")
    already = isinstance(status, str) and status.lower() in _ALREADY_ENROLLED_STATUSES
    no_challenge = challenge is None or challenge == ""

    if _is_text(challenge) and _is_text(enrollment_id):
        if _is_text(device_id):
            return {
                "status": "challenge",
                "device_id": device_id,
                "enrollment_id": enrollment_id,
                "challenge": challenge,
            }
    elif already and no_challenge and _is_text(device_id):
        return {"status": "already_enrolled", "device_id": device_id}

    partial = already or _is_text(challenge) or _is_text(enrollment_id)
    problem = "Incomplete" if partial else "Unexpected"
    shown = repr(status)
    if len(shown) > 80:
        shown = shown[:77] + "..."
    raise EnrollmentError(f"{problem} enrollment answer: status {shown}.", code="bad_response")


class DeviceBinding:
    """Enrollment, the local device state and the signed trading login."""

    def __init__(
        self,
        *,
        http: httpx.Client,
        base_url: str,
        default_headers: dict[str, str],
        settings: Settings,
        signer: Callable[[], Signer],
        now: Callable[[], datetime] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._http = http
        self._base_url = base_url.rstrip("/")
        self._default_headers = default_headers
        self._settings = settings
        self._signer = signer
        self._now = now if now is not None else _utcnow
        self._clock = clock if clock is not None else time.monotonic
        if (TOKEN_MODE, ACTIVATION) not in _SUPPORTED_MODES:
            raise ConfigError(
                f"Unsupported device binding mode: TOKEN_MODE={TOKEN_MODE!r}, "
                f"ACTIVATION={ACTIVATION!r}."
            )
        self.token_mode = TOKEN_MODE
        self.activation_mode = ACTIVATION
        # (enrollment_id, activation secret) for the first signed request; memory only.
        self._pending_activation: tuple[str, str] | None = None

    def take_activation(self) -> tuple[str, str] | None:
        """Return the enrollment headers once, for the first signed request."""
        pending, self._pending_activation = self._pending_activation, None
        return pending

    # ------------------------------------------------------------------
    # Local state (device.json)
    # ------------------------------------------------------------------

    @staticmethod
    def _state_path() -> Path:
        return _state.state_dir() / _STATE_FILE

    def _load_all(self) -> dict[str, Any]:
        path = self._state_path()
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            _log.warning("device_state_unreadable")
            return {}
        return data if isinstance(data, dict) else {}

    def _save_all(self, data: dict[str, Any]) -> None:
        path = self._state_path()
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".device-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _entry(self) -> dict[str, Any]:
        entry = self._load_all().get(self._settings.trading_id)
        return dict(entry) if isinstance(entry, dict) else {}

    def _update_entry(self, **changes: Any) -> None:  # noqa: ANN401
        data = self._load_all()
        entry = data.get(self._settings.trading_id)
        entry = dict(entry) if isinstance(entry, dict) else {}
        for key, value in changes.items():
            if value is None:
                entry.pop(key, None)
            else:
                entry[key] = value
        data[self._settings.trading_id] = entry
        self._save_all(data)

    def is_enrolled(self) -> bool:
        return self._entry().get("status") == "enrolled"

    def clock(self) -> float:
        return self._clock()

    def local_status(self) -> dict[str, Any]:
        """The device.json entry for this trading ID (no server call)."""
        entry = self._entry()
        entry.setdefault("status", "not_enrolled")
        entry.setdefault("attempts", [])
        return entry

    def _clear_enrolled(self) -> None:
        if self._entry().get("status") == "enrolled":
            self._update_entry(status=None)

    # ------------------------------------------------------------------
    # Rate limit
    # ------------------------------------------------------------------

    def _recent_attempts(self) -> list[datetime]:
        cutoff = self._now() - _RATE_WINDOW
        recent = []
        for raw in self._entry().get("attempts", []):
            try:
                at = datetime.fromisoformat(raw)
            except (TypeError, ValueError):
                continue
            if at > cutoff:
                recent.append(at)
        return sorted(recent)

    def _retry_after(self) -> float | None:
        """Seconds until the next attempt is allowed, or None if allowed now."""
        recent = self._recent_attempts()
        if len(recent) < _MAX_ATTEMPTS_PER_HOUR:
            return None
        wait = recent[-_MAX_ATTEMPTS_PER_HOUR] + _RATE_WINDOW - self._now()
        return max(wait.total_seconds(), 0.0)

    def _check_rate(self) -> None:
        retry_after = self._retry_after()
        if retry_after is not None:
            minutes = max(1, round(retry_after / 60))
            raise EnrollmentRateLimited(
                "Too many enrollment attempts in the last hour. "
                f"Try again in about {minutes} minute(s).",
                code="too_many_enrollments",
                retry_after=retry_after,
            )

    def _record_attempt(self) -> str:
        stamp = self._now().isoformat()
        attempts = [at.isoformat() for at in self._recent_attempts()] + [stamp]
        self._update_entry(attempts=attempts)
        return stamp

    def _forget_attempt(self, stamp: str) -> None:
        attempts = [a for a in self._entry().get("attempts", []) if a != stamp]
        self._update_entry(attempts=attempts)

    # ------------------------------------------------------------------
    # Server calls
    # ------------------------------------------------------------------

    def _api_key(self) -> str:
        return self._settings.api_key.get_secret_value()

    def _post_enroll(self, key: dict[str, Any]) -> dict[str, Any]:
        body = {
            "public_jwk": key.get("public_jwk"),
            "device_name": key.get("device_name"),
            "platform": key.get("platform"),
            "attestation": key.get("attestation"),
        }
        headers = {
            **self._default_headers,
            "X-API-Key": self._api_key(),
            "Content-Type": "application/json",
        }
        response = self._http.post(
            f"{self._base_url}{ENROLL_PATH}",
            content=json.dumps(body, separators=(",", ":")).encode("utf-8"),
            headers=headers,
            auth=httpx.Auth(),  # The read-only bearer token must not be sent here.
            follow_redirects=False,
        )
        if not response.is_success:
            _raise_server_error(response)
        raise_for_status(response)
        return _parse_enroll_answer(response)

    def _login_target(self) -> str:
        return urlsplit(self._base_url).path.rstrip("/") + SIGNED_LOGIN_PATH

    def login(
        self, *, enrollment_id: str | None = None, activation: str | None = None
    ) -> TradingToken:
        """Signed login; the enrollment headers are sent only on the first login."""
        signature = self._signer().sign_request("POST", self._login_target(), _LOGIN_BODY)
        headers = {
            **self._default_headers,
            "Content-Type": "application/json",
            "X-API-Key": self._api_key(),
            **signature,
        }
        if enrollment_id is not None and activation is not None:
            headers["X-Enrollment-Id"] = enrollment_id
            headers["X-Activation"] = activation
        response = self._http.post(
            f"{self._base_url}{SIGNED_LOGIN_PATH}",
            content=_LOGIN_BODY,
            headers=headers,
            auth=httpx.Auth(),  # Trading login uses X-API-Key, not the read-only token.
            follow_redirects=False,
        )
        if not response.is_success:
            try:
                _raise_server_error(response)
            except (DeviceRejected, DeviceNotEnrolled) as exc:
                if exc.code in _UNENROLL_CODES:
                    self._clear_enrolled()
                raise
        raise_for_status(response)
        return self._parse_token(response)

    def _parse_token(self, response: httpx.Response) -> TradingToken:
        payload = _json_object(response)
        if payload is None:
            raise TradingAuthError("The login answer was not a JSON object.", code="bad_response")
        fields = _unwrap(payload)
        token = _field(fields, "access_token")
        token_type = _field(fields, "token_type")
        expires_in = _field(fields, "expires_in")
        if (
            not isinstance(token, str)
            or not token
            or not isinstance(token_type, str)
            or not token_type
            or type(expires_in) is not int
            or expires_in <= 0
        ):
            raise TradingAuthError("The login answer is missing token fields.", code="bad_response")
        return TradingToken(token, token_type, expires_in, self._clock() + expires_in)

    # ------------------------------------------------------------------
    # Enrollment
    # ------------------------------------------------------------------

    def _require_chip(self, status: dict[str, Any]) -> None:
        chip = status.get("chip")
        if chip == "present":
            return
        if chip == "not_found":
            raise NoSecurityChip("No security chip (TPM) was found on this computer.", code=chip)
        if chip == "no_permission":
            raise SignerPermissionError("No permission to use the security chip.", code=chip)
        raise SignerError(
            str(status.get("message") or "The security chip is not usable."),
            code=str(chip or "unknown"),
        )

    def enroll(self) -> tuple[dict[str, Any], TradingToken | None]:
        """Enroll this computer; returns ({device_id, status}, trading token or None).

        TOKEN_MODE "trading" logs in and returns the trading token; "single" returns None.
        """
        signer = self._signer()
        self._require_chip(signer.status())
        # Without --new the signer reuses an existing key and returns its proof.
        key = signer.register()

        for attempt in range(2):
            self._check_rate()
            stamp = self._record_attempt()
            _log.info("device_enrollment_request")
            answer = self._post_enroll(key)
            device_id = answer["device_id"]

            if answer["status"] == "already_enrolled":
                # Contract rule 7: an already_enrolled answer does not count as an attempt.
                self._forget_attempt(stamp)
                self._update_entry(device_id=device_id, status="enrolled")
                token = self.login() if self.token_mode == "trading" else None  # noqa: S105
                _log.info("device_already_enrolled")
                return {"device_id": device_id, "status": "enrolled"}, token

            token = None
            if self.activation_mode == "first_signed_request":
                activation = signer.activate(answer["challenge"])
                self._pending_activation = (answer["enrollment_id"], activation)
            elif self.activation_mode == "login":
                activation = signer.activate(answer["challenge"])
                try:
                    token = self.login(enrollment_id=answer["enrollment_id"], activation=activation)
                except EnrollmentExpired:
                    if attempt == 0 and self._retry_after() is None:
                        _log.warning(
                            "device_enrollment_expired_restarting",
                            reason="the administrator prompt took more than 5 minutes",
                        )
                        continue
                    raise
            self._update_entry(
                device_id=device_id, status="enrolled", enrolled_at=self._now().isoformat()
            )
            _log.info("device_enrolled")
            return {"device_id": device_id, "status": "enrolled"}, token

        raise EnrollmentExpired("The enrollment expired twice.", code="enrollment_expired")


class TradingSession:
    """Holds the trading token in memory and logs in again before it expires."""

    def __init__(self, binding: DeviceBinding) -> None:
        self._binding = binding
        self._token: TradingToken | None = None

    def set_token(self, token: TradingToken) -> None:
        self._token = token

    def invalidate(self) -> None:
        """Drop the cached token so the next call logs in again."""
        self._token = None

    def get_authorization(self) -> str:
        """Return the Authorization header value for the trading token."""
        token = self._valid_token()
        return f"{token.token_type} {token.access_token}"

    def get_token(self) -> str:
        """Return a valid trading token, logging in when under 30 s remain."""
        return self._valid_token().access_token

    def _valid_token(self) -> TradingToken:
        if not self._binding.is_enrolled():
            self._token = None
            raise DeviceNotEnrolled(_NOT_ENROLLED_MESSAGE, code="not_enrolled")
        token = self._token
        if token is None or token.expires_at - self._binding.clock() < _REFRESH_MARGIN_SECONDS:
            try:
                token = self._binding.login()
            except (DeviceRejected, DeviceNotEnrolled):
                self._token = None
                raise
            self._token = token
        return token


class TradingAuth(httpx.Auth):
    """Sign one request with the chip and attach the token for TOKEN_MODE.

    "single": the normal Authorization value (same as BearerTokenAuth).
    "trading": the token from the signed login (TradingSession).
    """

    requires_request_body = True
    requires_response_body = True

    def __init__(
        self,
        *,
        session: TradingSession,
        binding: DeviceBinding,
        signer: Callable[[], Signer],
        enroll: Callable[[], object],
        base_path: str,
        authorization: Callable[[], str],
        refresh_authorization: Callable[[], str],
    ) -> None:
        self._session = session
        self._binding = binding
        self._signer = signer
        self._enroll = enroll
        self._base_path = base_path
        self._normal_authorization = authorization
        self._refresh_normal_authorization = refresh_authorization

    def _single(self) -> bool:
        return self._binding.token_mode == "single"  # noqa: S105

    def _authorization(self) -> str:
        if not self._binding.is_enrolled():
            if self._binding.activation_mode == "off":
                _log.info(_ENROLLING_NOW_NO_PROMPT_MESSAGE)
            else:
                _log.info(_ENROLLING_NOW_MESSAGE)
            self._enroll()
        if self._single():
            return self._normal_authorization()
        return self._session.get_authorization()

    def _refreshed_authorization(self) -> str:
        if self._single():
            return self._refresh_normal_authorization()
        self._session.invalidate()
        return self._authorization()

    def _is_token_problem(self, response: httpx.Response) -> bool:
        """A 401 about the token, not a signature refusal (those are never retried)."""
        if response.status_code != 401:
            return False
        code = _contract_code(response)
        if code in _REFRESH_CODES:
            return True
        # EFG answers an expired normal token without a contract code.
        return self._single() and code is None

    def _sign(self, request: httpx.Request, authorization: str) -> None:
        # Sign the exact target and bytes that go on the wire.
        target = request.url.raw_path.decode("ascii")
        headers = self._signer().sign_request(request.method, target, request.content)
        request.headers["Authorization"] = authorization
        request.headers.update(headers)

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        authorization = self._authorization()
        activation = self._binding.take_activation()
        if activation is not None:
            request.headers["X-Enrollment-Id"], request.headers["X-Activation"] = activation
        self._sign(request, authorization)
        response = yield request
        if self._is_token_problem(response):
            self._sign(request, self._refreshed_authorization())
            response = yield request
        self._raise_for_refusal(request, response)

    def _raise_for_refusal(self, request: httpx.Request, response: httpx.Response) -> None:
        if response.is_success:
            return
        code, text = _server_error(response)
        if code is not None:
            if code in _UNENROLL_CODES:
                self._binding._clear_enrolled()
                self._session.invalidate()
            _raise_server_error(response)
        path = _relative_path(request, self._base_path)
        # Phase 1 placeholder: exact server answers are to be confirmed on staging.
        if response.status_code in (401, 403) and is_order_route(request.method, path):
            message = _ORDER_REFUSED_MESSAGE
            if text is not None:
                message = f"{message} Server message: {text}"
            raise DeviceNotEnrolled(
                message,
                code="order_refused",
                status_code=response.status_code,
                response_body=response.text,
            )


def _relative_path(request: httpx.Request, base_path: str) -> str:
    path = request.url.path
    if base_path and path.startswith(base_path):
        path = path[len(base_path) :] or "/"
    return path


class RequestAuth(httpx.Auth):
    """Route each request to the trading signature or the read-only token."""

    requires_request_body = True
    requires_response_body = True

    def __init__(
        self,
        *,
        read_only: BearerTokenAuth,
        trading: TradingAuth,
        policy: SigningPolicy,
        api_base_url: str,
    ) -> None:
        parts = urlsplit(api_base_url)
        self._read_only = read_only
        self._trading = trading
        self._policy = policy
        self._api_netloc = parts.netloc.lower()
        self._base_path = parts.path.rstrip("/")

    def _needs_signing(self, request: httpx.Request) -> bool:
        if request.url.netloc.decode("ascii").lower() != self._api_netloc:
            return False
        return needs_signing(request.method, _relative_path(request, self._base_path), self._policy)

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        if self._needs_signing(request):
            yield from self._trading.auth_flow(request)
        else:
            yield from self._read_only.auth_flow(request)
