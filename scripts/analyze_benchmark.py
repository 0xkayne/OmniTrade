#!/usr/bin/env python3
"""Summarize recorded Omnitrade benchmark timings and generate a chart.

Usage:
  uv run --locked python scripts/analyze_benchmark.py /share/$USER/outputs/omnitrade-benchmark/<date>
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import Counter, defaultdict
from pathlib import Path

_PHASES = ("plan", "validate", "execute", "reconcile")


def load_trials(raw_dir: Path) -> dict[str, list[dict]]:
    """Load raw trial records, preserving condition and actual execution status."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for path in sorted(raw_dir.glob("*.json")):
        with path.open() as handle:
            trial = json.load(handle)
        groups[trial["condition"]].append(trial)
    return dict(groups)


def _timings(trials: list[dict], phase: str | None = None) -> list[float]:
    values = []
    for trial in trials:
        value = (
            trial.get("timing", {}).get("phases", {}).get(phase, {}).get("total_ms") if phase else trial.get("trial_ms")
        )
        if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
            values.append(float(value))
    return values


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    index = 0.95 * (len(ordered) - 1)
    lower, upper = math.floor(index), math.ceil(index)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def _run_label(trials: dict[str, list[dict]]) -> str:
    records = [trial for condition in trials.values() for trial in condition]
    dates = sorted({trial["timestamp"][:10] for trial in records if trial.get("timestamp")})
    networks = sorted({trial.get("parameters", {}).get("network", "unknown") for trial in records})
    return f"{', '.join(networks)}; {', '.join(dates) or 'date unknown'}"


def build_figure(trials: dict[str, list[dict]], out_dir: Path) -> str:
    """Plot recorded phase wall times and complete-trial latency by condition."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    conditions = sorted(trials)
    labels = [
        f"{name}\n{trials[name][0].get('parameters', {}).get('venue', 'unknown')}\n(n={len(trials[name])})"
        for name in conditions
    ]
    fig, axes = plt.subplots(1, 2, figsize=(max(12, len(conditions) * 1.8), 6))
    fig.suptitle(f"Omnitrade execution timings — {_run_label(trials)}")
    bottom = [0.0] * len(conditions)
    for phase in _PHASES:
        values = [_timings(trials[name], phase) for name in conditions]
        means = [statistics.mean(items) if items else 0.0 for items in values]
        axes[0].bar(labels, means, bottom=bottom, label=phase)
        bottom = [a + b for a, b in zip(bottom, means, strict=True)]
    axes[0].set_title("Recorded phase means (missing phases omitted)")
    axes[0].set_ylabel("Milliseconds")
    axes[0].legend()
    complete = [(label, _timings(trials[name])) for label, name in zip(labels, conditions, strict=True)]
    complete = [(label, values) for label, values in complete if values]
    if complete:
        axes[1].boxplot([values for _, values in complete], tick_labels=[label for label, _ in complete])
    else:
        axes[1].text(0.5, 0.5, "No complete-trial timings recorded", ha="center")
    axes[1].set_title("Complete-trial wall time")
    axes[1].set_ylabel("Milliseconds")
    for axis in axes:
        axis.grid(axis="y", alpha=0.3)
    fig.text(
        0.5, 0.02, "Statuses are summarized separately. Timings alone do not establish bottleneck causes.", ha="center"
    )
    fig.tight_layout(rect=(0, 0.06, 1, 0.94))
    path = out_dir / "bottleneck_analysis.png"
    fig.savefig(path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return str(path)


def print_summary(trials: dict[str, list[dict]]) -> None:
    print(f"Omnitrade execution timing summary — {_run_label(trials)}")
    for condition, records in sorted(trials.items()):
        statuses = dict(sorted(Counter(trial.get("status", "unknown") for trial in records).items()))
        print(f"\n{condition}: {len(records)} trials, statuses={statuses}")
        for phase in (None, *_PHASES):
            values = _timings(records, phase)
            if values:
                print(
                    f"  {phase or 'trial'}: median={statistics.median(values):.1f}ms, "
                    f"p95={_p95(values):.1f}ms, n={len(values)}"
                )
    print("\nPhase totals measure wall time. Concurrent per-leg timings must not be added as elapsed time.")
    print("Planner quote timings assigned to individual legs are allocations, not independent venue measurements.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Analyze recorded Omnitrade benchmark timings without network I/O")
    parser.add_argument("experiment_dir", type=Path, help="Experiment directory containing raw/*.json")
    args = parser.parse_args()
    directory = args.experiment_dir.expanduser()
    raw_dir = directory / "raw"
    if not raw_dir.is_dir():
        parser.error(f"raw/ directory not found in {directory}")
    trials = load_trials(raw_dir)
    if not trials:
        parser.error(f"No trial JSON files found in {raw_dir}")
    print_summary(trials)
    print(f"\nChart saved to: {build_figure(trials, directory)}")


if __name__ == "__main__":
    main()
