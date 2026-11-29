"""Unit tests for config, exceptions, and enums."""

from __future__ import annotations

import pathlib

import pytest
from pydantic import ValidationError

from younit import config
from younit.client import Client
from younit.config import Settings
from younit.enums import (
    ExecutionInstruction,
    OperationType,
    OrderCategory,
    OrderExpireTerm,
    OrderVia,
)
from younit.exceptions import (
    APIError,
    AuthError,
    BadRequest,
    ConfigError,
    EFGError,
    Forbidden,
    InsufficientFunds,
    InvalidCredentials,
    InvalidOrder,
    InvalidSymbol,
    NotFound,
    OrderError,
    OrderRejected,
    RateLimited,
    ServerError,
    TokenExpired,
    Unauthorized,
)


class TestExceptionHierarchy:
    """Verify the exception hierarchy is correct."""

    def test_efg_error_is_base(self) -> None:
        exc = EFGError("test")
        assert isinstance(exc, Exception)
        assert str(exc) == "test"

    def test_auth_error_hierarchy(self) -> None:
        for cls in (AuthError, InvalidCredentials, TokenExpired):
            exc = cls("msg")
            assert isinstance(exc, EFGError)
            assert isinstance(exc, AuthError)

    def test_api_error_has_context(self) -> None:
        exc = APIError(
            "HTTP 404", status_code=404, response_body='{"msg": "not found"}', request_id="req-123"
        )
        assert exc.status_code == 404
        assert exc.response_body == '{"msg": "not found"}'
        assert exc.request_id == "req-123"

    def test_api_error_subclasses(self) -> None:
        for cls in (BadRequest, Unauthorized, Forbidden, NotFound, RateLimited, ServerError):
            exc = cls("msg", status_code=400)
            assert isinstance(exc, APIError)
            assert isinstance(exc, EFGError)

    def test_order_error_hierarchy(self) -> None:
        for cls in (OrderError, OrderRejected, InsufficientFunds, InvalidOrder):
            exc = cls("msg")
            assert isinstance(exc, EFGError)
            assert isinstance(exc, OrderError)

    def test_invalid_symbol(self) -> None:
        exc = InvalidSymbol("FAKE", market_id=1)
        assert isinstance(exc, EFGError)
        assert exc.symbol == "FAKE"
        assert exc.market_id == 1
        assert "FAKE" in str(exc)

    def test_config_error(self) -> None:
        exc = ConfigError("missing TRADING_ID")
        assert isinstance(exc, EFGError)


class TestEnums:
    """Verify documented enum values are correct."""

    def test_operation_types(self) -> None:
        assert OperationType.BUY == 100
        assert OperationType.SELL == 200

    def test_order_expire_terms(self) -> None:
        assert OrderExpireTerm.DAY == 7
        assert OrderExpireTerm.GOOD_TILL_DATE == 8

    def test_order_via_api(self) -> None:
        assert OrderVia.API == 8

    def test_order_category_normal(self) -> None:
        assert OrderCategory.NORMAL == 0

    def test_execution_instruction_default(self) -> None:
        assert ExecutionInstruction.DEFAULT == 1


class TestSettings:
    """Test Settings configuration loading."""

    @pytest.fixture(autouse=True)
    def isolate_environment(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        for variable in ("TRADING_ID", "API_KEY", "EFG_SIMULATION"):
            monkeypatch.delenv(variable, raising=False)

    def test_settings_from_kwargs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
    ) -> None:
        monkeypatch.chdir(tmp_path)  # no .env file in tmp_path
        s = Settings(
            trading_id="test-id",
            api_key="test-key",
        )
        assert s.trading_id == "test-id"
        assert s.api_key.get_secret_value() == "test-key"
        assert s.simulation is False
        assert s.company_code == "003"
        assert s.accept_language == "en"

    def test_default_values(self, monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> None:
        monkeypatch.chdir(tmp_path)  # no .env file in tmp_path
        s = Settings(
            trading_id="test-id",
            api_key="test-key",
        )
        assert s.timeout_seconds == 30.0
        assert s.default_market_id == 1

    def test_base_url_is_a_constant_not_a_settings_field(self) -> None:
        """base_url must not be configurable via Settings/env: it's a fixed module constant."""
        assert "base_url" not in Settings.model_fields
        assert config._BASE_URL == "https://tradingapis.efghermesone.com"

    def test_token_url_uses_production_host(self) -> None:
        assert config._TOKEN_URL == ("https://tradingapis.efghermesone.com/api/public-keys/token")

    def test_streaming_url_is_a_constant_not_a_settings_field(self) -> None:
        """Streaming URL must not be configurable via Settings/env: no sim/prod split."""
        assert "streaming_url" not in Settings.model_fields
        assert "streaming_url_prod" not in Settings.model_fields
        assert "streaming_url_sim" not in Settings.model_fields
        assert config._STREAMING_URL == "https://iengine138.hermesonline.com/"

    def test_simulation_defaults_to_false(self) -> None:
        s = Settings(trading_id="test-id", api_key="test-key")
        assert s.simulation is False
        assert s.server_select_header == "real"

    def test_simulation_true_selects_simulation_server(self) -> None:
        s = Settings(trading_id="test-id", api_key="test-key", simulation=True)
        assert s.server_select_header == "simulation"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            *((v, True) for v in ("true", "True", "1", "yes", "on")),
            *((v, False) for v in ("false", "0", "no", "off")),
        ],
    )
    def test_simulation_env_parsing(
        self, monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
    ) -> None:
        monkeypatch.setenv("TRADING_ID", "env-id")
        monkeypatch.setenv("API_KEY", "env-key")
        monkeypatch.setenv("EFG_SIMULATION", value)
        assert Settings().simulation is expected

    def test_false_simulation_env_is_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TRADING_ID", "env-id")
        monkeypatch.setenv("API_KEY", "env-key")
        monkeypatch.setenv("EFG_SIMULATION", "false")
        assert Settings().simulation is False

    def test_client_builds_with_simulation_true(self) -> None:
        client = Client(
            trading_id="test-id",
            api_key="test-key",
            simulation=True,
            lazy_auth=True,
            lazy_symbols=True,
        )
        try:
            assert client._settings.simulation is True
        finally:
            client.close()

    def test_real_mode(self) -> None:
        s = Settings(
            trading_id="test-id",
            api_key="test-key",
            simulation=False,
        )
        assert s.server_select_header == "real"

    def test_simulation_and_paper_trading_together_via_env_are_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TRADING_ID", "env-id")
        monkeypatch.setenv("API_KEY", "env-key")
        monkeypatch.setenv("EFG_SIMULATION", "true")
        monkeypatch.setenv("EFG_PAPER_TRADING", "true")
        with pytest.raises(ValidationError) as caught:
            Settings()
        assert config.SIMULATION_AND_PAPER_MESSAGE in str(caught.value)
        assert config.SIMULATION_AND_PAPER_MESSAGE == (
            "EFG_SIMULATION and EFG_PAPER_TRADING cannot both be true. Use paper trading to "
            "practise strategies, or simulation to test the order path, not both."
        )

    @pytest.mark.parametrize("simulation_from", ["env", "argument"])
    def test_client_paper_trading_with_simulation_on_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, simulation_from: str
    ) -> None:
        kwargs: dict[str, object] = {}
        if simulation_from == "env":
            monkeypatch.setenv("EFG_SIMULATION", "true")
        else:
            kwargs["simulation"] = True
        with pytest.raises(ConfigError) as caught:
            Client(
                trading_id="test-id",
                api_key="test-key",
                paper_trading=True,
                lazy_auth=True,
                lazy_symbols=True,
                **kwargs,  # type: ignore[arg-type]
            )
        assert str(caught.value) == (
            f"Invalid configuration: {config.SIMULATION_AND_PAPER_MESSAGE}"
        )

    @pytest.mark.parametrize(
        ("simulation", "paper_trading"), [(True, False), (False, True), (False, False)]
    )
    def test_each_test_mode_alone_is_accepted(self, simulation: bool, paper_trading: bool) -> None:
        s = Settings(
            trading_id="test-id",
            api_key="test-key",
            simulation=simulation,
            paper_trading=paper_trading,
        )
        assert (s.simulation, s.paper_trading) == (simulation, paper_trading)

    def test_env_examples_document_both_test_modes_off(self) -> None:
        root = pathlib.Path(__file__).resolve().parents[2]
        ai_client_example = root / "examples" / "mcp" / "ai_client" / ".env.example"
        for path in (root / ".env.example", ai_client_example):
            lines = path.read_text(encoding="utf-8").splitlines()
            assert "EFG_SIMULATION=false" in lines, path
            assert "EFG_PAPER_TRADING=false" in lines, path
            assert "EFG_SIMULATION=true" not in lines, path
            assert "EFG_PAPER_TRADING=true" not in lines, path

    def test_mcp_tool_descriptions_do_not_mention_paper_trading(self) -> None:
        import asyncio

        from younit.mcp_server import server as mcp_server
        from younit.mcp_server.safety import SafetySettings

        settings = SafetySettings()
        settings.readonly = False
        mcp_server.configure_write_tools(settings)
        try:
            tools = asyncio.run(mcp_server.app.list_tools())
        finally:
            mcp_server._remove_write_tools()
        assert {"buy", "sell", "buy_fund", "sell_fund"} <= {t.name for t in tools}
        for tool in tools:
            text = (tool.description or "").lower()
            assert "paper" not in text, tool.name
            assert "simulation" not in text, tool.name

    def test_invalid_language_raises(self) -> None:
        with pytest.raises(ValidationError):
            Settings(
                trading_id="test-id",
                api_key="test-key",
                accept_language="fr",
            )

    def test_env_var_loading(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TRADING_ID", "env-id")
        monkeypatch.setenv("API_KEY", "env-key")
        monkeypatch.setenv("EFG_SIMULATION", "true")
        s = Settings()
        assert s.trading_id == "env-id"
        assert s.api_key.get_secret_value() == "env-key"
        assert s.simulation is True

    def test_constructor_overrides_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TRADING_ID", "env-id")
        monkeypatch.setenv("API_KEY", "env-key")
        s = Settings(trading_id="override-id", api_key="override-key")
        assert s.trading_id == "override-id"
        assert s.api_key.get_secret_value() == "override-key"

    def test_dotenv_loading_and_constructor_precedence(self, tmp_path):
        (tmp_path / ".env").write_text("TRADING_ID=file-id\nAPI_KEY=file-key\n")
        settings = Settings()
        assert settings.trading_id == "file-id"
        assert settings.api_key.get_secret_value() == "file-key"
        overridden = Settings(trading_id="override-id", api_key="override-key")
        assert overridden.trading_id == "override-id"
        assert overridden.api_key.get_secret_value() == "override-key"

    @pytest.mark.parametrize("missing", ["TRADING_ID", "API_KEY"])
    def test_missing_credentials_named_in_error(self, monkeypatch, missing):
        provided = "API_KEY" if missing == "TRADING_ID" else "TRADING_ID"
        monkeypatch.setenv(provided, "test-value")
        with pytest.raises(ConfigError, match=missing) as caught:
            Client(lazy_auth=True, lazy_symbols=True)
        assert "test-value" not in str(caught.value)

    def test_missing_both_credentials(self):
        with pytest.raises(ConfigError) as caught:
            Client(lazy_auth=True, lazy_symbols=True)
        assert "TRADING_ID" in str(caught.value)
        assert "API_KEY" in str(caught.value)

    @pytest.mark.parametrize("field", ["trading_id", "api_key"])
    @pytest.mark.parametrize("value", ["", "   "])
    def test_empty_credentials_are_rejected(self, field, value):
        kwargs = {"trading_id": "test-id", "api_key": "test-key", field: value}
        with pytest.raises(ConfigError, match=field):
            Client(**kwargs, lazy_auth=True, lazy_symbols=True)

    def test_settings_repr_does_not_include_credentials(self):
        settings = Settings(trading_id="test-id", api_key="test-key")
        assert "test-id" not in repr(settings)
        assert "test-key" not in repr(settings)
