"""MCP server in paper trading mode: instructions, "paper": true, paper_reset.

Uses the stub client from the order-safety tests; no network access.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from filelock import FileLock, Timeout
from mcp.server.fastmcp.exceptions import ToolError

from unit.test_mcp_order_safety import StubClient
from unit.test_paper import WED, Clock, Market, at, make_broker
from younit.mcp_server import server as mcp_server
from younit.mcp_server.safety import DailyOrderCounter, FundPriceCache, SafetySettings
from younit.models.portfolio import PortfolioSummary
from younit.paper.engine import ENGINE_LOCK_FILE


class PaperStubClient(StubClient):
    def __init__(self) -> None:
        super().__init__()
        self.paper_trading = True

    def paper_reset(self, cash: float = 500_000) -> PortfolioSummary:
        self.calls.append(("paper_reset", {"cash": cash}))
        return PortfolioSummary(total_cash=cash, total_balance=cash, currency="EGP")


def _tools() -> set[str]:
    return {t.name for t in asyncio.run(mcp_server.app.list_tools())}


def _run(name: str, arguments: dict[str, Any]) -> Any:
    tool = mcp_server.app._tool_manager.get_tool(name)
    assert tool is not None, f"{name} is not registered"
    return tool.fn(**arguments)


@pytest.fixture
def paper(monkeypatch: pytest.MonkeyPatch) -> Iterator[PaperStubClient]:
    """Paper mode with write tools enabled and a 1000 EGP cap."""
    monkeypatch.setenv("EFG_MCP_READONLY", "false")
    monkeypatch.setenv("EFG_MCP_MAX_ORDER_VALUE_EGP", "1000")
    stream = mcp_server._OrderStream(up_timeout=0.05, status_timeout=0.05, idle_timeout=60)
    monkeypatch.setattr(mcp_server, "_order_stream", stream)
    client = PaperStubClient()
    monkeypatch.setattr(mcp_server, "_client", client)
    monkeypatch.setattr(mcp_server, "_safety", SafetySettings())
    monkeypatch.setattr(mcp_server, "_order_counter", DailyOrderCounter())
    monkeypatch.setattr(mcp_server, "_fund_prices", FundPriceCache())
    mcp_server.configure_paper(True, mcp_server.configure_write_tools(mcp_server._safety))
    yield client
    mcp_server.configure_paper(False, False)
    mcp_server._remove_write_tools()
    stream.stop()


ORDER_CALLS = [
    ("buy", {"symbol": "COMI", "qty": 10, "limit": 9.5}),
    ("sell", {"symbol": "COMI", "qty": 10, "limit": 9.5}),
    ("amend_order", {"order_id": -1, "qty": 20}),
    ("amend_order", {"order_id": -1}),
    ("cancel_order", {"order_id": -1}),
    ("buy_fund", {"fund_id": 7, "qty": 2, "price": 50.0}),
    ("sell_fund", {"fund_id": 7, "qty": 2, "price": 50.0}),
    ("cancel_fund_order", {"order_id": -2}),
]


class TestPaperMode:
    def test_instructions_mention_paper_mode(self, paper: PaperStubClient) -> None:
        assert (mcp_server.app.instructions or "").endswith(mcp_server.PAPER_INSTRUCTIONS)
        mcp_server.configure_paper(False, True)
        assert mcp_server.app.instructions == mcp_server.INSTRUCTIONS

    @pytest.mark.parametrize(("tool", "arguments"), ORDER_CALLS)
    def test_every_order_tool_result_says_paper(
        self, paper: PaperStubClient, tool: str, arguments: dict[str, Any]
    ) -> None:
        assert _run(tool, arguments)["paper"] is True

    def test_live_results_have_no_paper_key(self, paper: PaperStubClient) -> None:
        mcp_server.configure_paper(False, True)
        assert "paper" not in _run("cancel_order", {"order_id": 1})

    def test_value_cap_still_applies(self, paper: PaperStubClient) -> None:
        with pytest.raises(ToolError, match="safety cap"):
            asyncio.run(
                mcp_server.app.call_tool("buy", {"symbol": "COMI", "qty": 100, "limit": 120})
            )
        assert paper.calls == []


class TestPaperReset:
    def test_requires_confirm(self, paper: PaperStubClient) -> None:
        assert _run("paper_reset", {"cash": 1000}) == mcp_server.PAPER_RESET_CONFIRM_MESSAGE
        assert paper.calls == []
        result = _run("paper_reset", {"cash": 1000, "confirm": True})
        assert paper.calls == [("paper_reset", {"cash": 1000})]
        assert result == {
            "paper": True,
            "reset": True,
            "cash": 1000,
            "total_balance": 1000,
            "currency": "EGP",
        }

    def test_registered_only_in_paper_mode_with_write_tools(self, paper: PaperStubClient) -> None:
        assert "paper_reset" in _tools()
        mcp_server.configure_paper(False, True)
        assert "paper_reset" not in _tools()
        mcp_server.configure_paper(True, False)
        assert "paper_reset" not in _tools()
        mcp_server.configure_paper(True, True)
        assert "paper_reset" in _tools()


# ---------------------------------------------------------------------------
# Background paper engine
# ---------------------------------------------------------------------------


class _QuietStreaming:
    """Streaming stand-in: no open orders, so the engine never subscribes."""

    def is_connected(self) -> bool:
        return False

    def disconnect(self) -> None:
        pass


def _paper_client(tmp_path: Path) -> SimpleNamespace:
    broker = make_broker(tmp_path, Clock(at(WED, 11)), Market())
    return SimpleNamespace(
        paper_trading=True,
        _paper=broker,
        streaming=_QuietStreaming(),
        _settings=SimpleNamespace(trading_id="acct"),
    )


def _wait_for(condition: Callable[[], bool]) -> None:
    for _ in range(200):
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError("timed out")


class TestBackgroundEngine:
    def test_not_started_outside_paper_mode(self) -> None:
        assert mcp_server.start_paper_engine(None) is None
        assert mcp_server.start_paper_engine(SimpleNamespace(paper_trading=False)) is None  # type: ignore[arg-type]

    def test_starts_in_paper_mode_and_shutdown_stops_it(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        client = _paper_client(tmp_path)
        monkeypatch.setattr(mcp_server, "_client", None)
        runner = mcp_server.start_paper_engine(client)  # type: ignore[arg-type]
        assert runner is not None
        monkeypatch.setattr(mcp_server, "_paper_engine", runner)
        _wait_for(lambda: "Paper engine running" in capsys.readouterr().err)

        engine_lock = FileLock(str(tmp_path / "acct" / ENGINE_LOCK_FILE), timeout=0)
        with pytest.raises(Timeout):
            engine_lock.acquire()

        mcp_server.shutdown()
        assert not runner.is_alive()
        assert mcp_server._paper_engine is None
        assert capsys.readouterr().out == ""  # nothing on the MCP protocol stream
        engine_lock.acquire()
        engine_lock.release()

    def test_only_reports_when_another_engine_runs(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        client = _paper_client(tmp_path)
        engine_lock = FileLock(str(tmp_path / "acct" / ENGINE_LOCK_FILE), timeout=0)
        engine_lock.acquire()
        try:
            runner = mcp_server.start_paper_engine(client)  # type: ignore[arg-type]
            assert runner is not None
            _wait_for(lambda: not runner.is_alive())
            assert "A paper engine is already running for this account" in capsys.readouterr().err
        finally:
            engine_lock.release()
