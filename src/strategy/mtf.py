"""Business policy for the optional multi-timeframe buy gate."""

from collections.abc import Callable

from src.market.bars import Bar


def make_buy_prefilter(mtf_interval: str, mtf_sma: int) -> Callable[[Bar], bool] | None:
    """Return a buy-prefilter (downtrend blocks buys), or None when MTF is disabled.

    The prefilter reads ``bar.context["coarse_trend"]`` (populated by :func:`bar_contexts`) and
    only allows BUY when it is not a downtrend; a missing/neutral context passes through.
    """
    if not mtf_interval:
        return None
    return lambda bar: bar.context.get("coarse_trend") != -1
