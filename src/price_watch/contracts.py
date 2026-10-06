"""Structural ports supplied by the application composition boundary."""

from collections.abc import Callable
from typing import Any, Protocol

from src.market.bars import Bar


class WatchSignal(Protocol):
    direction: str
    price: float
    trigger: float
    metadata: dict[str, Any]


class AlertEvaluator(Protocol):
    def reset(self) -> None: ...

    def on_bar(self, bar: Bar) -> WatchSignal | None: ...


class JournalReceipt(Protocol):
    pnl_usd: float | None


class JournalRecorder(Protocol):
    async def record(self, **values) -> JournalReceipt: ...


AlertFactory = Callable[[], AlertEvaluator]
