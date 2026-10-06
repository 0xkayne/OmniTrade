"""Journal matching and replay invariants across independent writers."""

import asyncio

import pytest

from src.persistence.store import PersistenceStore
from src.trade_log.service import TradeLogService


@pytest.fixture
async def journal(tmp_path):
    store = PersistenceStore(tmp_path / "journal.db", tmp_path / "audit")
    await store.initialize()
    try:
        yield TradeLogService(store), store
    finally:
        await store.close()


@pytest.mark.parametrize("changes", [{"qty": 2}, {"venue": "b"}, {"ts": "2026-01-01T00:00:00+00:00"}])
async def test_sell_does_not_fabricate_matching_position(journal, changes):
    service, store = journal
    await service.record(symbol="BTC", side="buy", qty=1, price=100, venue="a", ts="2026-02-01T00:00:00+00:00")
    values = {"symbol": "BTC", "side": "sell", "qty": 1, "price": 120, "venue": "a", "ts": "2026-03-01T00:00:00+00:00"}
    result = await service.record(**(values | changes))
    assert result.pnl_usd is None
    assert (await store.get_trade(result.id))["matched_buy_id"] is None


async def test_only_one_concurrent_writer_claims_buy(journal, tmp_path):
    service, _store = journal
    await service.record(symbol="BTC", side="buy", qty=1, price=100, fee_usd=1)
    second_store = PersistenceStore(tmp_path / "journal.db", tmp_path / "other-audit")
    await second_store.initialize()
    try:
        second = TradeLogService(second_store)
        rows = await asyncio.gather(
            *(s.record(symbol="BTC", side="sell", qty=1, price=120, fee_usd=2) for s in (service, second))
        )
        assert sorted(r.pnl_usd for r in rows if r.pnl_usd is not None) == [17]
        assert sum(r.pnl_usd is None for r in rows) == 1
    finally:
        await second_store.close()


async def test_sell_with_explicit_pnl_still_consumes_exact_matching_buy(journal):
    service, store = journal
    buy = await service.record(symbol="BTC", side="buy", qty=1, price=100)
    known = await service.record(symbol="BTC", side="sell", qty=1, price=120, pnl_usd=19)
    assert known.pnl_usd == 19
    assert (await store.get_trade(known.id))["matched_buy_id"] == buy.id
    later = await service.record(symbol="BTC", side="sell", qty=1, price=130)
    assert later.pnl_usd is None


async def test_replay_returns_original_and_conflicting_id_is_rejected(journal):
    service, store = journal
    values = {"id": "source-event", "symbol": "BTC", "side": "buy", "qty": 1, "price": 100}
    first = await service.record(**values)
    assert (await service.record(**values)).ts == first.ts
    with pytest.raises(ValueError, match="different facts"):
        await service.record(**(values | {"qty": 2}))
    assert (await store.get_trade(first.id))["qty"] == 1


@pytest.mark.parametrize(
    "values", [{"pnl_usd": float("nan")}, {"qty": 1e308, "price": 1e308}, {"ts": "2026-01-01T00:00:00"}]
)
async def test_invalid_financial_facts_never_persist(journal, values):
    service, store = journal
    with pytest.raises(ValueError):
        await service.record(**({"symbol": "BTC", "side": "buy", "qty": 1, "price": 100} | values))
    assert await store.list_trades() == []
