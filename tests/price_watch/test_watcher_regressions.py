"""Previously forming candles must be revised before advancing preview state."""

from src.market.asset import Asset
from src.market.instrument import Instrument, NetworkType
from src.market.watchlist import WatchItem
from src.price_watch.watcher import PriceWatchConfig, PriceWatcher
from src.strategy.preview import create_signal_preview


async def test_new_bar_applies_final_revision_of_previous_forming_bar():
    item = WatchItem("BTC", "crypto")
    instrument = Instrument("test", NetworkType.TESTNET, "spot", Asset("BTC"), Asset("USDT"), "BTCUSDT")
    watcher = PriceWatcher(
        {},
        None,
        None,
        [item],
        None,
        PriceWatchConfig(dry_run=True, mtf_interval="", signal_cooldown_hours=0),
        evaluator_factory=lambda: create_signal_preview(cooldown_hours=0),
    )
    watcher._resolved_instruments[watcher._watch_key(item)] = instrument
    rows = [
        {"ts": f"2026-10-01T00:{minute:02}:00+00:00", "open": 100, "high": 100, "low": 100, "close": 100}
        for minute in (0, 5)
    ]
    assert await watcher._evaluate_alert(item, "test", rows, []) is None
    rows[-1] = rows[-1] | {"high": 200, "close": 200}
    rows.append({"ts": "2026-10-01T00:10:00+00:00", "open": 170, "high": 170, "low": 170, "close": 170})
    alert = await watcher._evaluate_alert(item, "test", rows, [])
    assert alert is not None
    assert alert[0].direction == "buy"
    assert alert[0].metadata["window_high"] == 200
