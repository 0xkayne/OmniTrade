"""Adapter construction owns every resource until it returns successfully."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.exchange.factory import ExchangeFactory


def _adapter(error=None):
    return SimpleNamespace(
        connect=AsyncMock(side_effect=error), close=AsyncMock(), get_network_info=lambda: {"network": "testnet"}
    )


@pytest.mark.parametrize("fail_fast", [False, True])
@pytest.mark.parametrize("error", [RuntimeError("synthetic-secret-signature"), asyncio.TimeoutError()])
async def test_failed_adapter_is_closed_and_fail_fast_releases_earlier_adapters(monkeypatch, caplog, fail_fast, error):
    ready, failed = _adapter(), _adapter(error)
    failed.close.side_effect = RuntimeError("synthetic-cleanup-secret")
    monkeypatch.setattr(
        ExchangeFactory, "create_exchange", lambda name, config, secrets: {"ready": ready, "failed": failed}[name]
    )
    configs = {"ready": {"enabled": True, "account_id": "funding-account"}, "failed": {"enabled": True}}
    if fail_fast:
        with pytest.raises(RuntimeError) as caught:
            await ExchangeFactory.initialize_exchanges(configs, {}, fail_fast=True)
        assert "synthetic-secret-signature" not in str(caught.value)
        assert caught.value.__suppress_context__
        ready.close.assert_awaited_once()
    else:
        assert await ExchangeFactory.initialize_exchanges(configs, {}) == {"ready": ready}
        ready.close.assert_not_awaited()
    failed.close.assert_awaited_once()
    assert ready.execution_account_id == "funding-account"
    assert "synthetic-secret-signature" not in caplog.text
    assert "synthetic-cleanup-secret" not in caplog.text


async def test_cancelling_factory_releases_inflight_and_ready_adapters(monkeypatch):
    started = asyncio.Event()
    ready, inflight = _adapter(), _adapter()

    async def connecting():
        started.set()
        await asyncio.Event().wait()

    inflight.connect.side_effect = connecting
    monkeypatch.setattr(
        ExchangeFactory, "create_exchange", lambda name, config, secrets: {"ready": ready, "inflight": inflight}[name]
    )
    task = asyncio.create_task(
        ExchangeFactory.initialize_exchanges({"ready": {"enabled": True}, "inflight": {"enabled": True}}, {})
    )
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ready.close.assert_awaited_once()
    inflight.close.assert_awaited_once()
