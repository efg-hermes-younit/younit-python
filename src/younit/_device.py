"""Internal: device enrollment and the signed trading login (contract v0.1.0).

Not used for orders yet.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable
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
from younit.http import raise_for_status
from younit.logging import get_logger

_log = get_logger(__name__)

ENROLL_PATH = "/api/public-keys/devices/enroll"
# Contract proposal (CONTRACT.md section 4); to be confirmed with the server team.
SIGNED_LOGIN_PATH = "/v1/token"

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
_CLOCK_HINT = " Check that this computer's clock is set correctly."

_REJECTED_CODES = frozenset(
    {
        "client_has_device",
        "chip_other_client",
        "device_other_client",
        "device_revoked",
        "device_not_enrolled",
    }
)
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


def _raise_server_error(response: httpx.Response) -> None:
    """Raise the exception for a contract error answer; fall back to the HTTP mapping."""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    code = payload.get("error") if isinstance(payload, dict) else None
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(code, str):
        raise_for_status(response)
        raise DeviceBindingError(f"Unexpected HTTP {response.status_code} from the server.")
    message = message if isinstance(message, str) and message else code

    if code == "too_many_enrollments":
        raise EnrollmentRateLimited(message, code=code)
    if code == "enrollment_expired":
        raise EnrollmentExpired(message, code=code)
    if code in ("activation_failed", "attestation_rejected"):
        raise EnrollmentError(message, code=code)
    if code in _REJECTED_CODES:
        raise DeviceRejected(f"{_REJECTED_MESSAGE} ({message})", code=code)
    if code == "invalid_api_key":
        raise InvalidCredentials(message, code=code, status_code=response.status_code)
    if code in _TRADING_AUTH_CODES:
        hint = _CLOCK_HINT if code == "stale_timestamp" else ""
        raise TradingAuthError(f"{message}{hint}", code=code)
    raise_for_status(response)
    raise DeviceBindingError(message, code=code)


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
        answer = response.json()
        if not isinstance(answer, dict) or answer.get("status") not in (
            "challenge",
            "already_enrolled",
        ):
            raise EnrollmentError("Unexpected enrollment answer.", code="bad_response")
        required: tuple[str, ...] = ("device_id",)
        if answer["status"] == "challenge":
            required = ("device_id", "enrollment_id", "challenge")
        if not all(isinstance(answer.get(k), str) and answer[k] for k in required):
            raise EnrollmentError("Incomplete enrollment answer.", code="bad_response")
        return answer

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
            except DeviceRejected as exc:
                if exc.code in ("device_not_enrolled", "device_revoked"):
                    self._clear_enrolled()
                raise
        raise_for_status(response)
        return self._parse_token(response)

    def _parse_token(self, response: httpx.Response) -> TradingToken:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise TradingAuthError("The login answer was not a JSON object.", code="bad_response")
        token = payload.get("access_token")
        token_type = payload.get("token_type")
        expires_in = payload.get("expires_in")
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

    def enroll(self) -> tuple[dict[str, Any], TradingToken]:
        """Enroll this computer and log in; returns ({device_id, status}, token)."""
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
                token = self.login()
                _log.info("device_already_enrolled")
                return {"device_id": device_id, "status": "enrolled"}, token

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

    def get_token(self) -> str:
        """Return a valid trading token, logging in when under 30 s remain."""
        if not self._binding.is_enrolled():
            self._token = None
            raise DeviceNotEnrolled(_NOT_ENROLLED_MESSAGE, code="not_enrolled")
        token = self._token
        if token is None or token.expires_at - self._binding.clock() < _REFRESH_MARGIN_SECONDS:
            try:
                token = self._binding.login()
            except DeviceRejected:
                self._token = None
                raise
            self._token = token
        return token.access_token
