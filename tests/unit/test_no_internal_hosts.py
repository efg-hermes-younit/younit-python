"""Tracked files must not mention hosts outside the public allowlist."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

ALLOWED_HOSTS = frozenset(
    {
        "tradingapis.efghermesone.com",
        "iengine138.hermesonline.com",
        "github.com",
        "img.shields.io",
        "pypi.org",
        "astral.sh",
        "younit.io",
        "localhost",
        "127.0.0.1",
        "your-resource.cognitiveservices.azure.com",
        "keepachangelog.com",
        "semver.org",
        "www.contributor-covenant.org",
        "www.apache.org",
        "py.sdk.modelcontextprotocol.io",
        # Authority of the MCP resource URIs younit://guides/<name> (not a network host).
        "guides",
    }
)
ALLOWED_SUFFIXES = (".test",)

# Last labels treated as hostnames when they appear bare (outside a URL or email).
_BARE_TLDS = "com|net|org|io|eg|sh|dev|ai|cloud|local|internal|corp|lan|test"
_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://(?:[^@/\s]+@)?([^/\s:?#\"'`<>()\[\]{},;|\\]+)", re.I)
_EMAIL = re.compile(rf"[\w.+-]+@({_LABEL}(?:\.{_LABEL})+)", re.I)
_BARE = re.compile(
    rf"(?<![\w.@/-])({_LABEL}(?:\.{_LABEL})*\.(?:{_BARE_TLDS}))(?![\w-])(?!\.[a-z0-9])", re.I
)
_IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?![\w.])")
_HOSTNAME = re.compile(rf"^{_LABEL}(?:\.{_LABEL})*$", re.I)


def _tracked_files() -> list[Path]:
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            check=False,
        )
    except (FileNotFoundError, OSError):
        pytest.skip("git is not available")
    if result.returncode != 0:
        pytest.skip("not a git checkout")
    return [ROOT / name for name in result.stdout.decode("utf-8").split("\0") if name]


def _read_text(path: Path) -> str | None:
    if path.suffix.lower() == ".pem" or not path.is_file():
        return None
    data = path.read_bytes()
    if b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _hosts_in_line(line: str) -> list[str]:
    hosts = [m.group(1) for m in _URL.finditer(line)]
    rest = _URL.sub(" ", line)
    hosts += [m.group(1) for m in _EMAIL.finditer(rest)]
    rest = _EMAIL.sub(" ", rest)
    hosts += [m.group(1) for m in _BARE.finditer(rest)]
    hosts += [m.group(1) for m in _IPV4.finditer(rest)]
    # Skip templated hosts such as f-string or pipeline placeholders.
    return [h.lower().rstrip(".") for h in hosts if _HOSTNAME.match(h.rstrip("."))]


def _allowed(host: str) -> bool:
    return host in ALLOWED_HOSTS or host.endswith(ALLOWED_SUFFIXES)


# Sample hosts are assembled at runtime so this file does not trip its own check.
_SAMPLE = "svc.acme" + ".internal"


@pytest.mark.parametrize(
    "line",
    [
        f'URL = "https://{_SAMPLE}:8443/api"',
        f"see {_SAMPLE} for details",
        f"mail ops@{_SAMPLE}",
        "connect to 10.1.2" + ".3 now",
    ],
)
def test_guard_detects_unlisted_hosts(line: str) -> None:
    hosts = _hosts_in_line(line)
    assert hosts and not any(_allowed(h) for h in hosts)


def test_guard_ignores_code_and_allowed_hosts() -> None:
    assert _hosts_in_line("self._http.post(url); structlog.dev.ConsoleRenderer()") == []
    assert _hosts_in_line("server.app.call_tool(...)") == []
    assert all(_allowed(h) for h in _hosts_in_line("https://api.efg-one.test/x localhost"))


def test_tracked_files_only_mention_allowed_hosts() -> None:
    violations = []
    for path in _tracked_files():
        text = _read_text(path)
        if text is None:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            for host in _hosts_in_line(line):
                if not _allowed(host):
                    violations.append(f"{path.relative_to(ROOT).as_posix()}:{number}: {host}")
    assert not violations, "Hosts not in the allowlist:\n" + "\n".join(violations)
