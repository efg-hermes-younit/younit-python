"""Local files for the paper account.

Layout, under the SDK state directory (same place as ``device.json``)::

    paper/<trading_id>/state.json      cash, positions, open orders, next order ID
    paper/<trading_id>/history.jsonl   one line per fill, cancel, expiry, reject, reset

``state.json`` is written atomically (temporary file, then replace).
History lines older than 90 days are dropped.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from younit import _state
from younit._device import _replace
from younit.logging import get_logger

_log = get_logger(__name__)

STATE_FILE = "state.json"
HISTORY_FILE = "history.jsonl"
HISTORY_RETENTION = timedelta(days=90)
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9_.-]")


def _folder_name(trading_id: str) -> str:
    cleaned = _UNSAFE_CHARS.sub("_", trading_id.strip()).strip(".")
    return cleaned or "default"


class PaperStore:
    """Reads and writes one paper account's files.

    Args:
        trading_id: The account's trading ID (cleaned for use as a folder name).
        root: Base folder; defaults to ``<state dir>/paper``.
    """

    def __init__(self, trading_id: str, root: Path | None = None) -> None:
        base = root if root is not None else _state.state_dir() / "paper"
        self.directory = base / _folder_name(trading_id)
        self._lock = threading.Lock()
        self._pruned_on: str | None = None

    @property
    def state_path(self) -> Path:
        return self.directory / STATE_FILE

    @property
    def history_path(self) -> Path:
        return self.directory / HISTORY_FILE

    def load(self) -> dict[str, Any] | None:
        """The saved state, or None when there is none (or it cannot be read)."""
        path = self.state_path
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            _log.warning("paper_state_unreadable", path=str(path))
            return None
        return data if isinstance(data, dict) else None

    def save(self, state: dict[str, Any]) -> None:
        """Write ``state.json`` atomically."""
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=".state-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(state, handle, indent=2, sort_keys=True)
                _replace(tmp, self.state_path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise

    def backup(self, now: datetime) -> Path | None:
        """Copy ``state.json`` to ``state-<timestamp>.json``; None if there is no state yet."""
        with self._lock:
            if not self.state_path.is_file():
                return None
            target = self.directory / f"state-{now.strftime('%Y%m%d-%H%M%S-%f')}.json"
            shutil.copy2(self.state_path, target)
            return target

    def append_history(self, entry: dict[str, Any], now: datetime) -> None:
        """Append one history line; drop lines older than 90 days once a day."""
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            today = now.date().isoformat()
            if self._pruned_on != today:
                self._prune_locked(now)
                self._pruned_on = today
            with self.history_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")

    def read_history(self) -> list[dict[str, Any]]:
        """All history lines, oldest first (unreadable lines are skipped)."""
        with self._lock:
            return self._read_locked()

    def prune(self, now: datetime) -> None:
        """Drop history lines older than 90 days."""
        with self._lock:
            self._prune_locked(now)
            self._pruned_on = now.date().isoformat()

    def _read_locked(self) -> list[dict[str, Any]]:
        path = self.history_path
        if not path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        try:
            lines = path.read_text("utf-8").splitlines()
        except OSError:
            _log.warning("paper_history_unreadable", path=str(path))
            return []
        for line in lines:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                entries.append(item)
        return entries

    def _prune_locked(self, now: datetime) -> None:
        entries = self._read_locked()
        if not entries:
            return
        cutoff = now - HISTORY_RETENTION
        kept = [e for e in entries if not _older_than(e, cutoff)]
        if len(kept) == len(entries):
            return
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=".history-", suffix=".jsonl")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for entry in kept:
                    handle.write(json.dumps(entry, sort_keys=True) + "\n")
            _replace(tmp, self.history_path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def _older_than(entry: dict[str, Any], cutoff: datetime) -> bool:
    stamp = entry.get("time")
    if not isinstance(stamp, str):
        return False
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    if when.tzinfo is None or cutoff.tzinfo is None:
        return when.replace(tzinfo=None) < cutoff.replace(tzinfo=None)
    return when < cutoff
