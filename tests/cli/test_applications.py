"""Application routing, shared profiles, and explicit migration without venue I/O."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from src.cli.arbitrage import app as arb_app
from src.cli.journal import app as journal_app
from src.cli.quant import app as quant_app
from src.cli.runtime import configure_runtime, get_database_path
from src.cli.watch import app as watch_app


@pytest.mark.parametrize(
    "app,groups",
    [
        (arb_app, ["funding", "spread"]),
        (journal_app, ["record", "list", "export"]),
        (quant_app, ["run", "backtest", "onefill"]),
        (watch_app, ["run", "backfill", "migrate-candles"]),
    ],
)
def test_application_help_is_available_without_configuration(app, groups):
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    assert all(name in result.output for name in groups)
    assert not Path("data").exists()


def test_profile_resolves_relative_paths_and_reuses_legacy_ledger(tmp_path):
    (tmp_path / "data").mkdir()
    legacy = tmp_path / "data/onefill.db"
    legacy.write_bytes(b"existing-ledger")
    with pytest.raises(ValueError, match="explicit shared runtime profile"):
        get_database_path()
    profile = tmp_path / "runtime.yaml"
    profile.write_text("database: data/onefill.db\nexchanges: accounts/exchanges.yaml\n")
    config = configure_runtime(profile)
    assert get_database_path() == legacy
    assert config.exchanges == tmp_path / "accounts/exchanges.yaml"
    assert legacy.read_bytes() == b"existing-ledger"
    assert not (tmp_path / "data/omnitrade.db").exists()


def test_profile_cannot_implicitly_create_a_new_ledger(tmp_path):
    profile = tmp_path / "config/runtime.yaml"
    profile.parent.mkdir()
    profile.write_text("exchanges: exchanges.yaml\n")
    with pytest.raises(ValueError, match="explicit shared database"):
        configure_runtime(profile)
    assert not (profile.parent / "data").exists()


def test_quant_preview_defaults_and_failure_cleanup(monkeypatch, tmp_path):
    settings = tmp_path / "strategy.yaml"
    settings.write_text("task_id: example\n")
    tick = AsyncMock(side_effect=RuntimeError("task is already running"))
    close = AsyncMock()
    build = AsyncMock(return_value=(SimpleNamespace(tick=tick), SimpleNamespace(close=close)))
    monkeypatch.setattr("src.cli.bootstrap.build_strategy_runner", build)
    result = CliRunner().invoke(quant_app, ["run", "--strategy-config", str(settings), "--once"])
    assert result.exit_code == 1
    assert "task is already running" in result.output
    assert build.await_args.kwargs["execute"] is False
    assert build.await_args.kwargs["target_network"].value == "testnet"
    close.assert_awaited_once()


def test_nested_onefill_keeps_outer_profile(monkeypatch, tmp_path):
    profile = tmp_path / "runtime.yaml"
    profile.write_text("database: shared.db\n")
    environment_profile = tmp_path / "environment.yaml"
    environment_profile.write_text("database: wrong.db\n")
    monkeypatch.setenv("OMNITRADE_CONFIG", str(environment_profile))
    observed = []

    async def build():
        observed.append(get_database_path())
        return SimpleNamespace(list_intents=AsyncMock(return_value=[]), close=AsyncMock())

    monkeypatch.setattr("src.cli.bootstrap.build_store", build)
    result = CliRunner().invoke(quant_app, ["--config", str(profile), "onefill", "list-intents"])
    assert result.exit_code == 0, result.output
    assert observed == [tmp_path / "shared.db"]


def test_journal_roundtrip_and_candle_migration_share_profile(tmp_path):
    import sqlite3

    profile = tmp_path / "runtime.yaml"
    profile.write_text("database: shared.db\naudit: audit\n")
    runner = CliRunner()
    result = runner.invoke(
        journal_app,
        ["--config", str(profile), "record", "--symbol", "BTC", "--side", "buy", "--qty", "0.1", "--price", "100"],
    )
    assert result.exit_code == 0, result.output
    db_path = tmp_path / "shared.db"
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO watch_candles (asset,venue,interval,ts,open,high,low,close) "
            "VALUES ('BTC','binance','5m','2026-01-01T00:00:00+00:00',100,101,99,100)"
        )
    mapping = tmp_path / "mapping.yaml"
    mapping.write_text(
        "candles:\n  - asset: BTC\n    network: testnet\n    venue: binance\n"
        "    market_type: perp\n    venue_symbol: BTC/USDT:USDT\n    interval: 5m\n"
    )
    result = runner.invoke(watch_app, ["--config", str(profile), "migrate-candles", "--mapping", str(mapping)])
    assert result.exit_code == 0, result.output
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM watch_candles").fetchone()[0] == 1
        assert db.execute("SELECT network,market_type FROM market_candles").fetchall() == [("testnet", "perp")]
    result = runner.invoke(journal_app, ["--config", str(profile), "list", "--json"])
    assert result.exit_code == 0 and '"symbol": "BTC"' in result.output


async def test_failed_assembly_releases_connections_once(monkeypatch, tmp_path):
    from src.cli.bootstrap import build_orchestrator

    exchange = SimpleNamespace(close=AsyncMock())
    store = SimpleNamespace(close=AsyncMock())
    monkeypatch.setattr(
        "src.market.registry.InstrumentRegistry.load_all", AsyncMock(side_effect=ValueError("bad market"))
    )
    with pytest.raises(ValueError, match="bad market"):
        await build_orchestrator(
            _exchanges={"mock": exchange}, _store=store, sqlite_path=tmp_path / "ledger.db", use_websocket=False
        )
    exchange.close.assert_awaited_once()
    store.close.assert_awaited_once()


def test_journal_csv_stdout_preserves_notes_and_long_lines(tmp_path):
    import csv
    import io

    profile = tmp_path / "runtime.yaml"
    profile.write_text("database: journal.db\n")
    note = "[red]literal markup[/red]," + "long text " * 40
    runner = CliRunner()
    result = runner.invoke(
        journal_app,
        [
            "--config",
            str(profile),
            "record",
            "--symbol",
            "BTC",
            "--side",
            "buy",
            "--qty",
            "1",
            "--price",
            "100",
            "--note",
            note,
        ],
    )
    assert result.exit_code == 0, result.output
    result = runner.invoke(journal_app, ["--config", str(profile), "export"])
    assert result.exit_code == 0, result.output
    assert next(iter(csv.DictReader(io.StringIO(result.stdout))))["note"] == note


@pytest.mark.parametrize("params", [{"buy_drawdown_pct": -1}, {"unknown_parameter": 1}])
async def test_invalid_strategy_parameters_fail_before_assembly(monkeypatch, params):
    from src.cli.bootstrap import build_strategy_runner
    from src.market.instrument import NetworkType

    build = AsyncMock()
    monkeypatch.setattr("src.cli.bootstrap.build_orchestrator", build)
    with pytest.raises(ValueError):
        await build_strategy_runner(
            {"task_id": "task", "strategy_params": params, "instruments": [{"base": "BTC", "venue": "binance"}]},
            target_network=NetworkType.TESTNET,
        )
    build.assert_not_awaited()
