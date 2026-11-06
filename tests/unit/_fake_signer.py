"""Fake younit-signer used by tests/unit/test_signer.py.

Usage: python _fake_signer.py <control.json> <signer command> [args...]

The control file (optional) picks the behaviour: {"mode": "ok" | "error" |
"bad_json" | "empty" | "sleep" | "exit_only", "exit": int, "code": str,
"message": str}. A missing control file means "ok".
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path

FAKE_SECRET = "fake-activation-secret-0123456789"


def _option(args: list[str], name: str) -> str | None:
    return args[args.index(name) + 1] if name in args else None


def _success(command: str, args: list[str]) -> dict[str, object]:
    if command == "status":
        return {"ok": True, "registered": True, "backend": "fake"}
    if command == "register":
        return {
            "ok": True,
            "public_jwk": {"kty": "EC", "crv": "P-256", "x": "fake-x", "y": "fake-y"},
            "thumbprint": "fake-thumbprint",
            "device_name": "FAKE-PC",
            "platform": "windows",
            "backend": "fake",
            "attestation": None,
            "replaced": "--new" in args,
        }
    if command == "sign-request":
        body = sys.stdin.buffer.read() if _option(args, "--body") == "-" else b""
        return {
            "ok": True,
            "headers": {
                "X-Device-Id": "fake-device",
                "X-Timestamp": "1700000000",
                "X-Request-ID": "fake-request-id",
                "X-Content-SHA256": hashlib.sha256(body).hexdigest(),
                "X-Signature": "fake-signature",
            },
            "argv": args,
        }
    if command == "activate":
        return {"ok": True, "activation_secret": FAKE_SECRET}
    return {"ok": False, "error": {"code": "usage", "exit": 2, "message": "unknown command"}}


def main() -> int:
    control_path, command, *args = sys.argv[1:]
    control = Path(control_path)
    settings = json.loads(control.read_text("utf-8")) if control.is_file() else {}
    mode = settings.get("mode", "ok")
    exit_code = int(settings.get("exit", 0))
    out = _option(args, "--out") if command == "activate" else None

    if mode == "sleep":
        time.sleep(30)
        return 0
    if mode == "exit_only":
        return exit_code
    if mode == "empty":
        text = ""
    elif mode == "bad_json":
        text = "this is not json"
    elif mode == "error":
        error = {
            "code": settings.get("code", "fake_error"),
            "exit": exit_code,
            "message": settings.get("message", "fake failure"),
        }
        text = json.dumps({"ok": False, "error": error})
    else:
        text = json.dumps(_success(command, args))

    if out is not None:
        Path(out).write_text(text, "utf-8")
    else:
        sys.stdout.write(text)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
