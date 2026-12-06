"""MockExchange — configurable test double implementing BaseExchange for tests."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace

from src.exchange.base import BaseExchange
from src.exchange.order import OrderAccountSnapshot, OrderPositionSnapshot


class MockExchange(BaseExchange):
    """
    Configurable mock exchange for testing.

    Usage:
        mock = MockExchange("mock")
        mock.set_orderbook("BTCUSDT", bids=[(50000.0, 1.0)], asks=[(50010.0, 0.5)])
        mock.set_balance("USDT", 50000.0)
        mock.set_markets([Instrument(...), Instrument(...)])
        mock.inject_order_error("BTCUSDT", RuntimeError("rate limit"))
    """

    def __init__(self, name: str = "mock"):
        config = {
            "default_network": "testnet",
            "networks": {
                "testnet": {
                    "rest_base_url": "http://mock.local",
                    "websocket_url": "ws://mock.local",
                    "api_paths": {},
                },
                "mainnet": {
                    "rest_base_url": "http://mock.local",
                    "websocket_url": "ws://mock.local",
                    "api_paths": {},
                },
            },
            "fees": {"taker": 0.001, "maker": 0.0005},
        }
        secrets = {}
        super().__init__(name=name, config=config, secrets=secrets)

        # Canned data stores
        self._orderbooks: dict[str, dict] = {}
        self._ohlcv: dict[str, list] = {}
        self._balances: dict[str, float] = {}
        self._balances_by_type: dict[str, dict[str, float]] = {}
        self._markets: list = []
        self._order_errors: dict[str, Exception] = {}
        self._next_order_results: dict[str, dict] = {}
        self._connected = False
        self._order_counter = 0

        # Order lifecycle tracking (for polling simulation)
        self._orders: dict[str, dict] = {}

        # Per-symbol listing statuses (for Validator tests)
        self._listing_statuses: dict[str, str] = {}

        # Perp-specific state
        self._funding_rates: dict[str, dict] = {}
        self._margins: dict[str, dict[str, float]] = {}
        self._max_leverages: dict = {}

        # Ticker state (24h volume / open interest)
        self._tickers: dict[str, dict] = {}

        # Global fail switches (for Executor/Reconciler tests)
        self._fail_create: bool = False
        self._fail_create_message: str = "network error"
        self._fail_cancel: bool = False
        self._fail_fetch: bool = False
        self.balance_fetch_params: list[dict | None] = []
        self.create_order_calls: list[dict] = []
        self.cancel_order_calls: list[dict] = []
        self.fetch_order_calls: list[dict] = []
        self.fetch_ohlcv_calls: list[dict] = []
        self.watch_order_calls: list[dict] = []
        self.set_leverage_calls: list[dict] = []
        self._positions: dict[str, OrderPositionSnapshot] = {}
        self._applied_fills: dict[str, float] = {}

    # ---- Configuration methods for test code ----

    def set_orderbook(self, symbol: str, bids: list, asks: list, *, timestamp: float | int | None = None) -> None:
        book = {
            "bids": [[p, q] for p, q in bids],
            "asks": [[p, q] for p, q in asks],
        }
        if timestamp is not None:
            book["timestamp"] = timestamp
        self._orderbooks[symbol] = book

    def set_ohlcv(self, symbol: str, candles: list) -> None:
        """Seed canned OHLCV candles: list of [ts, open, high, low, close, volume]."""
        self._ohlcv[symbol] = candles

    def set_balance(self, asset: str, amount: float, account_type: str | None = None) -> None:
        if account_type is None:
            self._balances[asset] = amount
            return
        self._balances_by_type.setdefault(account_type, {})[asset] = amount

    def set_markets(self, instruments: list) -> None:
        self._markets = list(instruments)

    def set_position(self, symbol: str, qty_native: float, *, entry_price: float = 50000.0, leverage: int = 1) -> None:
        """Opt into position-aware execution for one market in a test."""
        self._positions[symbol] = OrderPositionSnapshot(
            symbol, qty_native, entry_price, entry_price, leverage, "cross", time.time()
        )

    async def fetch_order_position(self, instrument) -> OrderPositionSnapshot:
        if instrument.venue_symbol not in self._positions:
            raise NotImplementedError(f"{self.name}: position fixture is not configured")
        return replace(self._positions[instrument.venue_symbol], timestamp=time.time())

    async def fetch_order_positions(self) -> list[OrderPositionSnapshot]:
        return [replace(position, timestamp=time.time()) for position in self._positions.values()]

    async def fetch_order_account(self, instrument) -> OrderAccountSnapshot:
        family = "coinm" if instrument.is_inverse else "usdm" if instrument.market_type == "perp" else "spot"
        available = self._balances_by_type.get(family, self._balances)
        return OrderAccountSnapshot(family, dict(available), timestamp=time.time())

    def set_listing_status(self, symbol: str, status: str) -> None:
        self._listing_statuses[symbol] = status

    def get_listing_status(self, symbol: str) -> str:
        return self._listing_statuses.get(symbol, "trading")

    def set_fail_create(self, fail: bool, message: str = "network error") -> None:
        self._fail_create = fail
        self._fail_create_message = message

    def set_fail_cancel(self, fail: bool) -> None:
        self._fail_cancel = fail

    def set_fail_fetch(self, fail: bool) -> None:
        self._fail_fetch = fail

    def inject_order_error(self, symbol: str, exception: Exception) -> None:
        """Make the next create_order call for `symbol` raise `exception`. One-shot."""
        self._order_errors[symbol] = exception

    def inject_next_order_result(self, symbol: str, result: dict) -> None:
        """Make the next create_order call for `symbol` return `result`. One-shot."""
        self._next_order_results[symbol] = result

    def get_order(self, order_id: str) -> dict | None:
        return self._orders.get(order_id)

    def set_funding_rate(self, symbol: str, funding_rate: float, next_funding_time: float | None = None) -> None:
        """Configure funding rate data that fetch_funding_rate will return."""
        self._funding_rates[symbol] = {
            "fundingRate": funding_rate,
            "nextFundingTimestamp": (next_funding_time * 1000) if next_funding_time else None,
            "fundingTimestamp": None,
            "symbol": symbol,
        }

    def set_ticker(self, symbol: str, quote_volume: float | None = None, open_interest: float | None = None) -> None:
        """Configure ticker data that fetch_ticker / fetch_tickers will return."""
        self._tickers[symbol] = {
            "symbol": symbol,
            "quoteVolume": quote_volume,
            "info": {"openInterest": open_interest} if open_interest is not None else {},
        }

    def set_max_leverage(self, symbol: str, leverage: float) -> None:
        """Configure the max leverage reported for a symbol.

        Use to test leverage-feasibility checks in Validator — set a low
        max_leverage on the Instrument and verify Validator rejects.
        """
        self._max_leverages[symbol] = leverage

    def set_margin(self, asset: str, amount: float, account_type: str | None = None) -> None:
        """Set free margin by account type (for Validator perp checks)."""
        key = account_type or "default"
        self._margins.setdefault(key, {})[asset] = amount

    # ---- BaseExchange abstract method implementations ----

    async def connect(self) -> None:
        self._connected = True

    async def close(self) -> None:
        self._connected = False
        if self._session and not self._session.closed:
            await self._session.close()

    async def fetch_orderbook(self, symbol: str, limit: int = 20, params: dict | None = None) -> dict:
        return self._orderbooks.get(symbol, {"bids": [], "asks": []})

    async def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1m",
        since: int | None = None,
        limit: int | None = None,
        params: dict | None = None,
    ) -> list:
        """Return seeded OHLCV candles (list of [ts, open, high, low, close, volume])."""
        self.fetch_ohlcv_calls.append(
            {"symbol": symbol, "timeframe": timeframe, "since": since, "limit": limit, "params": params}
        )
        candles = self._ohlcv.get(symbol, [])
        if since is not None:
            candles = [c for c in candles if c[0] >= since]
        if limit is not None:
            candles = candles[:limit]
        return candles

    async def _fetch_balance_impl(self, params: dict | None = None) -> dict:
        self.balance_fetch_params.append(dict(params) if params else None)
        account_type = (params or {}).get("type")
        balances = self._balances_by_type.get(account_type, self._balances)
        return {"free": dict(balances), "total": dict(balances), "used": dict.fromkeys(balances, 0.0)}

    def order_capabilities(self, instrument):
        from .order import OrderCapabilities

        return OrderCapabilities(
            True, ("GTC", "IOC", "FOK"), instrument.venue_symbol in self._positions, spot_sell_fee_in_base=False
        )

    async def create_order(
        self,
        symbol: str,
        order_type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params=None,
    ) -> dict:
        self.create_order_calls.append(
            {
                "symbol": symbol,
                "order_type": order_type,
                "side": side,
                "amount": amount,
                "price": price,
                "params": dict(params) if params else None,
            }
        )
        if self._fail_create:
            from ccxt.base.errors import InvalidOrder

            raise InvalidOrder(self._fail_create_message)

        if symbol in self._order_errors:
            err = self._order_errors.pop(symbol)
            raise err

        if symbol in self._next_order_results:
            order = self._next_order_results.pop(symbol)
            order.setdefault("symbol", symbol)
            order.setdefault("side", side)
            order.setdefault("amount", amount)
            order.setdefault("clientOrderId", (params or {}).get("clientOrderId"))
            if order.get("id") is not None:
                self._orders[str(order["id"])] = order
                self._apply_position_fill(order)
            return order

        if (params or {}).get("reduceOnly") and symbol in self._positions:
            from ccxt.base.errors import InvalidOrder

            position = self._positions[symbol]
            if (1 if side == "buy" else -1) * position.qty_native >= 0 or amount > abs(position.qty_native) + 1e-12:
                raise InvalidOrder("reduce-only mock order would increase or reverse the position")

        self._order_counter += 1
        order_id = f"mock-{self.name}-{self._order_counter}"
        order = {
            "id": order_id,
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "amount": amount,
            "price": price,
            "status": "open",
            "filled": 0.0,
            "average": None,
            "fee": {"cost": 1.25, "currency": "USDT"},
            "timestamp": time.time(),
            "clientOrderId": (params or {}).get("clientOrderId"),
        }
        self._orders[order_id] = order
        return dict(order)

    async def cancel_order(self, order_id: str, symbol: str, params=None) -> bool:
        self.cancel_order_calls.append(
            {
                "order_id": order_id,
                "symbol": symbol,
                "params": dict(params) if params else None,
            }
        )
        if self._fail_cancel:
            raise RuntimeError("cancel failed")
        if order_id not in self._orders:
            raise ValueError(f"order {order_id} not found")
        self._orders[order_id]["status"] = "canceled"
        return True

    async def fetch_order(self, order_id: str, symbol: str, params=None) -> dict:
        self.fetch_order_calls.append(
            {
                "order_id": order_id,
                "symbol": symbol,
                "params": dict(params) if params else None,
            }
        )
        if self._fail_fetch:
            raise RuntimeError("fetch order failed")
        order = self._orders.get(order_id)
        if order is None and (params or {}).get("clientOrderId"):
            order = next((o for o in self._orders.values() if o.get("clientOrderId") == params["clientOrderId"]), None)
        if order is None:
            raise ValueError(f"order {order_id} not found")
        # Simulate fill on first fetch (like FakeExchange)
        if order["status"] == "open":
            order["status"] = "closed"
            order["filled"] = order["amount"]
            order["average"] = 50000.0
        self._apply_position_fill(order)
        return dict(order)

    def _apply_position_fill(self, order: dict) -> None:
        symbol = order.get("symbol")
        instrument = next((inst for inst in self._markets if inst.venue_symbol == symbol), None)
        if instrument is not None and instrument.market_type == "spot" and order.get("filled") and order.get("average"):
            previous = self._applied_fills.get(str(order["id"]), 0.0)
            delta = float(order["filled"]) - previous
            if delta > 0:
                balances = self._balances_by_type.get("spot", self._balances)
                base, quote = instrument.base.symbol, instrument.quote.symbol
                sign = 1 if order["side"] == "buy" else -1
                balances[base] = balances.get(base, 0) + sign * delta
                balances[quote] = balances.get(quote, 0) - sign * delta * float(order["average"])
                for fee in order.get("fees") or ([order["fee"]] if order.get("fee") else []):
                    currency = fee.get("currency")
                    if currency and fee.get("cost") is not None and previous == 0:
                        balances[currency] = balances.get(currency, 0) - float(fee["cost"])
                self._applied_fills[str(order["id"])] = float(order["filled"])
                self.invalidate_balance_cache()
            return
        if symbol not in self._positions or not order.get("filled") or not order.get("average"):
            return
        previous = self._applied_fills.get(str(order["id"]), 0.0)
        delta = float(order["filled"]) - previous
        if delta <= 0:
            return
        instrument = next(inst for inst in self._markets if inst.venue_symbol == symbol)
        position = self._positions[symbol]
        price = float(order["average"])
        sign = 1 if order["side"] == "buy" else -1
        qty_after = position.qty_native + sign * delta
        realized = 0.0
        if position.qty_native * sign < 0:
            closed = min(abs(position.qty_native), delta)
            if instrument.is_inverse:
                realized = closed * instrument.contract_size * (1 / position.entry_price - 1 / price)
            else:
                realized = instrument.base_equivalent(closed, price) * (price - position.entry_price)
            realized *= 1 if position.qty_native > 0 else -1
            entry = position.entry_price if qty_after else 0.0
        elif position.qty_native:
            before_base = instrument.base_equivalent(abs(position.qty_native), position.entry_price)
            added_base = instrument.base_equivalent(delta, price)
            entry = (before_base * position.entry_price + added_base * price) / (before_base + added_base)
        else:
            entry = price
        self._positions[symbol] = replace(position, qty_native=qty_after, entry_price=entry, mark_price=price)
        self._applied_fills[str(order["id"])] = float(order["filled"])
        order.setdefault("trades", []).append(
            {
                "id": f"{order['id']}-{previous}",
                "amount": delta,
                "price": price,
                "timestamp": int(time.time() * 1000),
                "fee": order.get("fee", {"currency": instrument.quote.symbol, "cost": 0.0}),
                "info": {
                    "realizedPnl": str(realized),
                    "marginAsset": (instrument.settlement_asset or instrument.quote).symbol,
                },
            }
        )

    async def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None) -> list:
        return [
            dict(order)
            for order in self._orders.values()
            if order["status"] == "open" and (symbol is None or order["symbol"] == symbol)
        ]

    async def watch_orders(self, symbol: str | None = None, params: dict | None = None) -> dict:
        """Simulate WebSocket order watching.

        Returns the first open order as filled (matching the behaviour of
        fetch_order), simulating an immediate fill notification via WS.
        If no open orders, sleeps briefly and returns a dummy response.
        """
        self.watch_order_calls.append(
            {
                "symbol": symbol,
                "params": dict(params) if params else None,
            }
        )
        for _order_id, order in self._orders.items():
            if order["status"] == "open" and (symbol is None or order.get("symbol") == symbol):
                order["status"] = "closed"
                order["filled"] = order["amount"]
                order["average"] = 50000.0
                self._apply_position_fill(order)
                return dict(order)
        await asyncio.sleep(0.01)
        return {"id": "no-open-orders", "status": "open"}

    async def list_markets(self) -> list:
        return list(self._markets)

    async def connect_websocket(self) -> bool:
        return True

    async def subscribe_orderbook(self, symbol: str) -> None:
        pass

    # ---- Perp-specific overrides (Stage 4) ----

    async def set_leverage(self, leverage: int, symbol: str | None = None, params: dict | None = None) -> dict:
        self.set_leverage_calls.append(
            {"leverage": leverage, "symbol": symbol, "params": dict(params) if params else None}
        )
        if symbol in self._positions:
            self._positions[symbol] = replace(self._positions[symbol], leverage=leverage)
        return {"leverage": leverage, "symbol": symbol}

    async def fetch_funding_rate(self, symbol: str, params: dict | None = None) -> dict:
        if symbol in self._funding_rates:
            return dict(self._funding_rates[symbol])
        return {"fundingRate": None, "nextFundingTimestamp": None, "symbol": symbol}

    async def fetch_funding_rates(self, symbols: list[str] | None = None, params: dict | None = None) -> dict:
        result = {}
        for sym in symbols or list(self._funding_rates.keys()):
            if sym in self._funding_rates:
                result[sym] = dict(self._funding_rates[sym])
        return result

    async def fetch_market_statistics(self, symbols: list[str]) -> dict[str, dict]:
        """Return per-symbol funding/volume/open-interest stats (test double)."""
        result = {}
        for sym in symbols:
            t = self._tickers.get(sym, {})
            fr = self._funding_rates.get(sym, {})
            nft = fr.get("nextFundingTimestamp")
            result[sym] = {
                "funding_rate": fr.get("fundingRate"),
                "next_funding_time": (nft / 1000.0 if isinstance(nft, (int, float)) and nft > 0 else None),
                "quote_volume_24h": t.get("quoteVolume"),
                "open_interest": (t.get("info") or {}).get("openInterest"),
            }
        return result

    async def fetch_free_margin(self, params: dict | None = None) -> dict:
        account_type = (params or {}).get("type", "default")
        free = dict(self._margins.get(account_type, {}))
        if not free:
            # Fall back to regular balance if no perp margin set
            free = dict(self._balances)
        return {"free": free}

    async def create_reduce_only_order(
        self,
        symbol: str,
        type: str,
        side: str,
        amount: float,
        price: float | None = None,
        params: dict | None = None,
    ) -> dict:
        params = dict(params) if params else {}
        params["reduceOnly"] = True
        return await self.create_order(symbol, type, side, amount, price=price, params=params)
