"""Market observations independent of any trading or notification policy."""

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Bar:
    ts: str
    open: float
    high: float
    low: float
    close: float
    context: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: dict, context: dict | None = None) -> "Bar":
        return cls(
            ts=str(row["ts"]),
            open=float(row.get("open") or row["close"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            context=context or {},
        )
