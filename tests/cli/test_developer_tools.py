"""Developer tooling must preserve preview defaults and address only its own orders."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from scripts import analyze_benchmark, benchmark, chaos_test
from src.cli.main import app


def test_benchmark_default_storage_is_resolved_per_current_account(monkeypatch, tmp_path):
    monkeypatch.delenv("OMNITRADE_BENCHMARK_DIR", raising=False)
    monkeypatch.setattr(benchmark.getpass, "getuser", lambda: "test-account")
    assert benchmark.benchmark_output_root() == Path("/share/test-account/outputs/omnitrade-benchmark")
    monkeypatch.setenv("OMNITRADE_BENCHMARK_DIR", str(tmp_path))
    assert benchmark.benchmark_output_root() == tmp_path


def test_chaos_execution_requires_explicit_testnet_opt_in():
    assert not chaos_test.parse_args([]).execute
    command = chaos_test.order_command("owned-request")
    assert "--dry-run" in command
    assert "--yes" not in command
    assert command[command.index("--network") + 1] == "testnet"
    assert command[command.index("--intent-id") + 1] == "owned-request"
    assert Path(command[0]).name == "omnitrade-quant"
    with pytest.raises(SystemExit):
        chaos_test.parse_args(["--execute"])
    with pytest.raises(SystemExit):
        chaos_test.parse_args(["--execute", "--network", "mainnet"])
    assert chaos_test.parse_args(["--execute", "--network", "testnet"]).execute


async def test_default_chaos_kills_preview_worker_and_recovers_its_exact_id(monkeypatch, tmp_path):
    calls = []

    class Child:
        def __init__(self, command, **kwargs):
            self.command = command
            self.returncode = None
            calls.append(command)

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -9

        def communicate(self, **kwargs):
            return "", ""

    def recover(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    statuses = iter(["EXECUTING", "ROLLED_BACK"])
    monkeypatch.setattr(chaos_test.subprocess, "Popen", Child)
    monkeypatch.setattr(chaos_test.subprocess, "run", recover)
    monkeypatch.setattr(chaos_test.random, "random", lambda: 0)
    monkeypatch.setattr(chaos_test.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(chaos_test, "_intent_status", lambda *args: next(statuses))
    monkeypatch.setattr(chaos_test, "verify_db_consistency", lambda *args: [])
    assert await chaos_test.chaos_run(1, tmp_path / "test.db", tmp_path) == 0
    order, recovery = calls
    assert "--dry-run" in order and "--yes" not in order
    assert "recover" in recovery
    assert recovery[recovery.index("--intent-id") + 1] == order[order.index("--intent-id") + 1]
    assert recovery[recovery.index("--network") + 1] == "testnet"


def test_successful_recover_exit_does_not_hide_unresolved_intent(monkeypatch, tmp_path):
    monkeypatch.setattr(chaos_test, "_intent_status", lambda *args: "EXECUTING")
    monkeypatch.setattr(
        chaos_test.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr="")
    )
    assert not chaos_test.recover_intent("owned-request", tmp_path / "test.db")


def test_onefill_cli_forwards_explicit_request_identity(monkeypatch):
    submit = AsyncMock(return_value={"status": "DRY_RUN", "intent_id": "stable-request", "legs": []})
    orch = SimpleNamespace(submit=submit, close=AsyncMock())
    monkeypatch.setattr("src.cli.bootstrap.build_orchestrator", AsyncMock(return_value=orch))
    result = CliRunner().invoke(
        app,
        [
            "order",
            "--intent-id",
            "stable-request",
            "--base",
            "BTC",
            "--product",
            "spot",
            "--side",
            "buy",
            "--type",
            "market",
            "--total-notional-usd",
            "20",
            "--split",
            "binance=1",
            "--dry-run",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    intent = submit.call_args.args[0]
    assert intent.intent_id == "stable-request"
    assert intent.owner == "strategy.onefill"


def test_analysis_labels_and_summary_come_from_input(capsys):
    trials = {
        "A1": [
            {
                "timestamp": "2030-02-03T00:00:00Z",
                "parameters": {"network": "testnet", "venue": "binance"},
                "status": "REJECTED",
                "trial_ms": 0,
                "timing": {"phases": {"plan": {"total_ms": 0}}},
            }
        ]
    }
    analyze_benchmark.print_summary(trials)
    output = capsys.readouterr().out
    assert "2030-02-03" in output
    assert "REJECTED" in output
    assert "n=1" in output
    assert "SEQUENTIALLY" not in output
    assert "2026-05-31" not in output
