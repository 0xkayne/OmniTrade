---
status: current
authority: reference
owner: project maintainers
updated: 2026-10-04
applies_to: src/arbitrage/funding/
---

# Funding Arbitrage Strategy

Cross-venue funding rate arbitrage — premium mean-reversion model, spread scanner, and hedged
position lifecycle management. The model and its rationale are in
[Funding Arbitrage](../../design/strat-funding-arb.md); this page indexes the implementation.

## FundingRateComparator

::: src.arbitrage.funding.comparator
    options:
      show_root_heading: false

## FundingRateMonitor

::: src.arbitrage.funding.monitor
    options:
      show_root_heading: false

## HedgedPositionManager

::: src.arbitrage.funding.position_manager
    options:
      show_root_heading: false

## AutoArbRunner

::: src.arbitrage.funding.runner
    options:
      show_root_heading: false
