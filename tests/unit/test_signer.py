"""Signer: runs younit-signer and maps its JSON output to results and exceptions.

A Python fake (``_fake_signer.py``) stands in for the executable so these tests
run on any OS. The Windows elevation call is replaced by a function that runs
the fake directly.
"""

from __future__ import annotations

import hashlib
import json
import platform
import re
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import structlog
import structlog.testing

from younit import _signer, _state
from younit._signer import Signer
from younit._version import __version__
from younit.exceptions import (
    DeviceBindingError,
    DeviceNotRegistered,
    ElevationDeclined,
    NoSecurityChip,
    SignerError,
    SignerPermissionError,
    SignerUnavailable,
)

FAKE = Path(__file__).with_name("_fake_signer.py")
FAKE_SECRET = "fake-activation-secret-0123456789"
CHALLENGE = "q83vEjRWeJq7zN7v+/8AAQ=="
HEADER_NAMES = {"X-Device-Id", "X-Timestamp", "X-Request-ID", "X-Content-SHA256", "X-Signature"}


@pytest.fixture
def control(tmp_path: Path) -> Path:
    return tmp_path / "control.json"


@pytest.fixture
def set_control(control: Path) -> Callable[..., None]:
    def _set(**settings: Any) -> None:
        control.write_text(json.dumps(settings), "utf-8")

    return _set


@pytest.fixture
def command(control: Path) -> list[str]:
    return [sys.executable, str(FAKE), str(control)]


@pytest.fixture
def signer(command: list[str]) -> Signer:
    return Signer(command)


@pytest.fixture
def state_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "state-tmp"
    path.mkdir()
    monkeypatch.setattr(_state, "tmp_dir", lambda: path)
    return path


@pytest.fixture
def recorded_runs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    real_run = subprocess.run

    def _spy(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        calls.append(list(cmd))
        assert kwargs.get("shell") is not True
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(_signer.subprocess, "run", _spy)
    return calls


def _fake_elevation(
    command: list[str], behaviour: str = "run", seen: list[str] | None = None
) -> Callable[[str, str, float], int]:
    """Stand-in for _run_elevated: runs the fake signer without elevation."""

    def _elevated(executable: str, parameters: str, timeout: float) -> int:
        assert executable == command[0]
        assert parameters.startswith(subprocess.list2cmdline(command[1:]))
        match = re.search(r'--challenge (\S+) --out "([^"]+)"$', parameters)
        assert match, parameters
        challenge, out = match.groups()
        if seen is not None:
            seen.append(out)
        assert not Path(out).exists()
        if behaviour != "run":
            # Leave a file behind to prove activate() deletes it on every path.
            Path(out).write_text('{"ok": true, "activation_secret": "leftover"}', "utf-8")
        if behaviour == "decline":
            raise _signer._ElevationError(1223)
        if behaviour == "fail":
            raise _signer._ElevationError(5)
        if behaviour == "timeout":
            raise subprocess.TimeoutExpired(executable, timeout)
        args = [*command[1:], "activate", "--challenge", challenge, "--out", out]
        return subprocess.run([executable, *args], check=False, timeout=30).returncode  # noqa: S603

    return _elevated


class TestState:
    def test_windows_uses_localappdata(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        assert _state.state_dir() == tmp_path / "local" / "younit"
        assert _state.tmp_dir() == tmp_path / "local" / "younit" / "tmp"
        assert _state.tmp_dir().is_dir()

    def test_other_platforms_use_home(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(_state.Path, "home", lambda: tmp_path / "home")
        assert _state.state_dir() == tmp_path / "home" / ".younit"
        assert _state.tmp_dir().is_dir()


class TestSuccess:
    def test_status(self, signer: Signer) -> None:
        assert signer.status() == {"registered": True, "backend": "fake"}

    @pytest.mark.parametrize("new", [False, True])
    def test_register(self, signer: Signer, new: bool) -> None:
        result = signer.register(new=new)
        assert {
            "public_jwk",
            "thumbprint",
            "device_name",
            "platform",
            "backend",
            "attestation",
        } <= set(result)
        assert result["thumbprint"] == "fake-thumbprint"
        assert result["replaced"] is new

    def test_sign_request_sends_exact_body_on_stdin(
        self, signer: Signer, recorded_runs: list[list[str]]
    ) -> None:
        body = b'{"a":1}\r\n\x00\xff'
        headers = signer.sign_request("POST", "/api/v1/orders/normal?x=1", body)
        assert set(headers) == HEADER_NAMES
        assert headers["X-Content-SHA256"] == hashlib.sha256(body).hexdigest()
        assert recorded_runs[-1][3:] == [
            "sign-request",
            "--method",
            "POST",
            "--path",
            "/api/v1/orders/normal?x=1",
            "--body",
            "-",
        ]

    def test_sign_request_omits_body_flag_for_empty_body(
        self, signer: Signer, recorded_runs: list[list[str]]
    ) -> None:
        headers = signer.sign_request("GET", "/api/v1/orders/7/info", b"")
        assert headers["X-Content-SHA256"] == hashlib.sha256(b"").hexdigest()
        assert "--body" not in recorded_runs[-1]

    def test_sign_request_returns_only_the_headers(self, signer: Signer) -> None:
        headers = signer.sign_request("POST", "/x", b"{}")
        assert headers == {
            "X-Device-Id": "fake-device",
            "X-Timestamp": "1700000000",
            "X-Request-ID": "fake-request-id",
            "X-Content-SHA256": hashlib.sha256(b"{}").hexdigest(),
            "X-Signature": "fake-signature",
        }


class TestErrors:
    @pytest.mark.parametrize(
        ("exit_code", "expected"),
        [
            (3, NoSecurityChip),
            (4, SignerPermissionError),
            (5, DeviceNotRegistered),
            (1, SignerError),
            (2, SignerError),
        ],
    )
    @pytest.mark.parametrize("call", ["status", "register", "sign_request"])
    def test_exit_code_maps_to_exception(
        self,
        signer: Signer,
        set_control: Callable[..., None],
        exit_code: int,
        expected: type[DeviceBindingError],
        call: str,
    ) -> None:
        set_control(mode="error", exit=exit_code, code="fake_code", message="fake message")
        with pytest.raises(expected) as caught:
            if call == "sign_request":
                signer.sign_request("POST", "/x", b"{}")
            else:
                getattr(signer, call)()
        assert type(caught.value) is expected
        assert caught.value.code == "fake_code"
        assert caught.value.message == "fake message"
        assert caught.value.exit_code == exit_code

    @pytest.mark.parametrize(
        ("mode", "code"), [("bad_json", "bad_json"), ("empty", "empty_output")]
    )
    def test_unusable_output_raises_signer_error(
        self, signer: Signer, set_control: Callable[..., None], mode: str, code: str
    ) -> None:
        set_control(mode=mode, exit=0)
        with pytest.raises(SignerError) as caught:
            signer.status()
        assert caught.value.code == code

    def test_timeout_raises_signer_error(
        self, signer: Signer, set_control: Callable[..., None], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(_signer, "_TIMEOUT", 0.5)
        set_control(mode="sleep")
        with pytest.raises(SignerError) as caught:
            signer.status()
        assert caught.value.code == "timeout"


class TestUnavailable:
    def test_missing_command_executable(self, tmp_path: Path) -> None:
        with pytest.raises(SignerUnavailable):
            Signer([str(tmp_path / "no-such-signer.exe")]).status()

    def test_start_failure_has_support_message(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _blocked(*args: Any, **kwargs: Any) -> Any:
            raise PermissionError("blocked by antivirus")

        monkeypatch.setattr(_signer.subprocess, "run", _blocked)
        path = str(tmp_path / "younit-signer.exe")
        with pytest.raises(SignerUnavailable) as caught:
            Signer([path]).status()
        message = caught.value.message
        assert message.startswith(
            f"The Younit signer could not be started (PermissionError; path: {path}; "
        )
        assert "If antivirus blocked it, allow younit-signer" in message
        _assert_support_details(message, platform.machine())
        assert caught.value.code == "signer_start_failed"


SIGNER_FILES = {
    "windows-amd64": ("windows-amd64", "younit-signer.exe"),
    "linux-amd64": ("linux-amd64", "younit-signer"),
    "linux-arm64": ("linux-arm64", "younit-signer"),
    "macos-arm64": ("macos-arm64", "Younit Signer.app", "Contents", "MacOS", "younit-signer"),
}


def _set_platform(monkeypatch: pytest.MonkeyPatch, sys_platform: str, machine: str) -> None:
    monkeypatch.setattr(sys, "platform", sys_platform)
    monkeypatch.setattr(_signer.platform, "machine", lambda: machine)


def _assert_support_details(message: str, machine: str) -> None:
    assert f"OS: {platform.system()} {platform.release()}" in message
    assert f"processor: {machine}" in message
    assert f"SDK {__version__}" in message
    assert "support@younit.io" in message


class TestBundledSigner:
    @pytest.fixture
    def bin_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        path = tmp_path / "_bin"
        monkeypatch.setattr(_signer, "_BIN_DIR", path)
        return path

    @pytest.fixture
    def all_signers(self, bin_dir: Path) -> Path:
        for parts in SIGNER_FILES.values():
            file = bin_dir.joinpath(*parts)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"signer")
        return bin_dir

    @pytest.mark.parametrize(
        ("sys_platform", "machine", "folder"),
        [
            ("win32", "AMD64", "windows-amd64"),
            ("win32", "ARM64", "windows-amd64"),
            ("linux", "x86_64", "linux-amd64"),
            ("linux", "aarch64", "linux-arm64"),
            ("darwin", "arm64", "macos-arm64"),
        ],
    )
    def test_platform_resolves_to_its_folder(
        self,
        monkeypatch: pytest.MonkeyPatch,
        all_signers: Path,
        sys_platform: str,
        machine: str,
        folder: str,
    ) -> None:
        _set_platform(monkeypatch, sys_platform, machine)
        expected = all_signers.joinpath(*SIGNER_FILES[folder])
        assert Signer()._resolve_command() == [str(expected)]

    @pytest.mark.parametrize(
        ("sys_platform", "machine"),
        [("darwin", "x86_64"), ("linux", "armv7l"), ("win32", "x86"), ("freebsd14", "amd64")],
    )
    def test_unknown_platform_has_support_message(
        self, monkeypatch: pytest.MonkeyPatch, all_signers: Path, sys_platform: str, machine: str
    ) -> None:
        _set_platform(monkeypatch, sys_platform, machine)
        with pytest.raises(SignerUnavailable) as caught:
            Signer().status()
        message = caught.value.message
        assert message.startswith("Trading is not supported yet on this computer (")
        assert "Market data and account features still work." in message
        _assert_support_details(message, machine)
        assert caught.value.code == "unsupported_platform"

    def test_missing_signer_names_the_expected_path(
        self, monkeypatch: pytest.MonkeyPatch, bin_dir: Path
    ) -> None:
        _set_platform(monkeypatch, "win32", "AMD64")
        with pytest.raises(SignerUnavailable) as caught:
            Signer().register()
        message = caught.value.message
        expected = bin_dir.joinpath(*SIGNER_FILES["windows-amd64"])
        assert message.startswith("The Younit signer is missing from this installation")
        assert f"expected: {expected};" in message
        assert "Reinstall younit-sdk" in message
        _assert_support_details(message, "AMD64")
        assert caught.value.code == "signer_missing"

    @pytest.mark.parametrize(
        ("sys_platform", "machine"),
        [("win32", "AMD64"), ("linux", "aarch64"), ("darwin", "arm64"), ("sunos5", "sparc")],
    )
    def test_command_override_wins_on_every_platform(
        self, monkeypatch: pytest.MonkeyPatch, bin_dir: Path, sys_platform: str, machine: str
    ) -> None:
        _set_platform(monkeypatch, sys_platform, machine)
        assert Signer(["my-signer", "--flag"])._resolve_command() == ["my-signer", "--flag"]

    def test_executable_signer_is_not_changed(
        self, monkeypatch: pytest.MonkeyPatch, all_signers: Path
    ) -> None:
        _set_platform(monkeypatch, "linux", "x86_64")
        monkeypatch.setattr(_signer.os, "access", lambda path, mode: True)

        def _no_chmod(*args: Any) -> None:
            raise AssertionError("an executable signer must not be changed")

        monkeypatch.setattr(_signer.os, "chmod", _no_chmod)
        expected = all_signers.joinpath(*SIGNER_FILES["linux-amd64"])
        assert Signer()._resolve_command() == [str(expected)]

    def test_missing_exec_bit_is_added(
        self, monkeypatch: pytest.MonkeyPatch, all_signers: Path
    ) -> None:
        _set_platform(monkeypatch, "darwin", "arm64")
        monkeypatch.setattr(_signer.os, "access", lambda path, mode: False)
        calls: list[tuple[Path, int]] = []
        monkeypatch.setattr(_signer.os, "chmod", lambda path, mode: calls.append((path, mode)))
        expected = all_signers.joinpath(*SIGNER_FILES["macos-arm64"])

        assert Signer()._resolve_command() == [str(expected)]
        assert [path for path, _ in calls] == [expected]
        assert calls[0][1] & stat.S_IXUSR

    def test_exec_bit_that_cannot_be_added_has_support_message(
        self, monkeypatch: pytest.MonkeyPatch, all_signers: Path
    ) -> None:
        _set_platform(monkeypatch, "linux", "aarch64")
        monkeypatch.setattr(_signer.os, "access", lambda path, mode: False)

        def _read_only(*args: Any) -> None:
            raise PermissionError("read-only file system")

        monkeypatch.setattr(_signer.os, "chmod", _read_only)
        with pytest.raises(SignerUnavailable) as caught:
            Signer().status()
        message = caught.value.message
        assert "not executable" in message
        assert str(all_signers.joinpath(*SIGNER_FILES["linux-arm64"])) in message
        _assert_support_details(message, "aarch64")
        assert caught.value.code == "signer_not_executable"


class TestActivatePerPlatform:
    def test_windows_uses_the_elevated_path(
        self,
        signer: Signer,
        command: list[str],
        state_tmp: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "platform", "win32")
        seen: list[str] = []
        monkeypatch.setattr(_signer, "_run_elevated", _fake_elevation(command, seen=seen))
        assert signer.activate(CHALLENGE) == FAKE_SECRET
        assert len(seen) == 1

    @pytest.mark.parametrize("sys_platform", ["linux", "darwin"])
    def test_linux_and_macos_run_without_elevation(
        self,
        signer: Signer,
        command: list[str],
        monkeypatch: pytest.MonkeyPatch,
        recorded_runs: list[list[str]],
        sys_platform: str,
    ) -> None:
        monkeypatch.setattr(sys, "platform", sys_platform)

        def _no_elevation(*args: Any) -> int:
            raise AssertionError("Linux and macOS must not elevate")

        monkeypatch.setattr(_signer, "_run_elevated", _no_elevation)
        assert signer.activate(CHALLENGE) == FAKE_SECRET
        assert recorded_runs == [[*command, "activate", "--challenge", CHALLENGE]]

    def test_linux_activate_uses_the_activate_timeout(
        self, signer: Signer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "linux")
        seen: list[float] = []
        real_run = subprocess.run

        def _spy(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
            seen.append(kwargs["timeout"])
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(_signer.subprocess, "run", _spy)
        signer.activate(CHALLENGE)
        assert seen == [_signer._ACTIVATE_TIMEOUT]


class TestActivate:
    @pytest.fixture(autouse=True)
    def _windows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(sys, "platform", "win32")

    def test_success_reads_and_deletes_the_file(
        self,
        signer: Signer,
        command: list[str],
        state_tmp: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        seen: list[str] = []
        monkeypatch.setattr(_signer, "_run_elevated", _fake_elevation(command, seen=seen))
        assert signer.activate(CHALLENGE) == FAKE_SECRET
        assert Path(seen[0]).parent == state_tmp
        assert list(state_tmp.iterdir()) == []

    @pytest.mark.parametrize(
        ("behaviour", "expected", "code"),
        [
            ("decline", ElevationDeclined, "elevation_declined"),
            ("fail", SignerError, "elevation_failed"),
            ("timeout", SignerError, "timeout"),
        ],
    )
    def test_elevation_failures_delete_the_file(
        self,
        signer: Signer,
        command: list[str],
        state_tmp: Path,
        monkeypatch: pytest.MonkeyPatch,
        behaviour: str,
        expected: type[DeviceBindingError],
        code: str,
    ) -> None:
        monkeypatch.setattr(_signer, "_run_elevated", _fake_elevation(command, behaviour))
        with pytest.raises(expected) as caught:
            signer.activate(CHALLENGE)
        assert type(caught.value) is expected
        assert caught.value.code == code
        assert list(state_tmp.iterdir()) == []

    @pytest.mark.parametrize("mode", ["error", "exit_only"])
    def test_exit_5_explains_the_different_account(
        self,
        signer: Signer,
        command: list[str],
        state_tmp: Path,
        set_control: Callable[..., None],
        monkeypatch: pytest.MonkeyPatch,
        mode: str,
    ) -> None:
        set_control(mode=mode, exit=5, code="not_registered", message="no key")
        monkeypatch.setattr(_signer, "_run_elevated", _fake_elevation(command))
        with pytest.raises(DeviceNotRegistered, match="different Windows account") as caught:
            signer.activate(CHALLENGE)
        assert caught.value.exit_code == 5
        assert caught.value.code == "not_registered"
        if mode == "error":
            assert "no key" in caught.value.message
        assert list(state_tmp.iterdir()) == []

    def test_other_signer_error_is_mapped_and_file_deleted(
        self,
        signer: Signer,
        command: list[str],
        state_tmp: Path,
        set_control: Callable[..., None],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        set_control(mode="error", exit=3, code="no_tpm", message="no chip")
        monkeypatch.setattr(_signer, "_run_elevated", _fake_elevation(command))
        with pytest.raises(NoSecurityChip):
            signer.activate(CHALLENGE)
        assert list(state_tmp.iterdir()) == []


class TestValidation:
    @pytest.fixture(autouse=True)
    def _no_process(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _fail(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("no process may start for invalid input")

        monkeypatch.setattr(_signer.subprocess, "run", _fail)
        monkeypatch.setattr(_signer, "_run_elevated", _fail)

    @pytest.mark.parametrize("method", ["post", "GET ", "", "PO-ST", "GET\n"])
    def test_invalid_method(self, signer: Signer, method: str) -> None:
        with pytest.raises(ValueError, match="method"):
            signer.sign_request(method, "/x", b"")

    @pytest.mark.parametrize("target", ["api/x", "", "https://api.example.test/x"])
    def test_invalid_target(self, signer: Signer, target: str) -> None:
        with pytest.raises(ValueError, match="target"):
            signer.sign_request("GET", target, b"")

    @pytest.mark.parametrize(
        "challenge", ["", "abc$", "a b", "abc-_", 'x" --out "y', "abc=\n", "abcd==="]
    )
    def test_invalid_challenge(self, signer: Signer, challenge: str) -> None:
        with pytest.raises(ValueError, match="challenge"):
            signer.activate(challenge)


class TestLogging:
    def test_secrets_never_logged(
        self,
        signer: Signer,
        command: list[str],
        state_tmp: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr(_signer, "_run_elevated", _fake_elevation(command))
        real_platform = sys.platform
        with structlog.testing.capture_logs() as logs:
            monkeypatch.setattr(_signer, "_log", structlog.get_logger("younit._signer"))
            monkeypatch.setattr(sys, "platform", "win32")
            assert signer.activate(CHALLENGE) == FAKE_SECRET
            monkeypatch.setattr(sys, "platform", real_platform)
            signer.sign_request("POST", "/x", b"{}")
        captured = capsys.readouterr()
        text = repr(logs) + captured.out + captured.err
        assert FAKE_SECRET not in text
        assert "fake-signature" not in text
        events = [e for e in logs if e["event"] == "signer_command"]
        assert [e["command"] for e in events] == ["activate", "sign-request"]
        for event in events:
            assert event["log_level"] == "debug"
            assert set(event) == {"event", "log_level", "command", "exit_code", "duration_ms"}
            assert event["exit_code"] == 0
