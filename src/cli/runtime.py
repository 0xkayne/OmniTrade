"""Shared execution profile resolved once at a command boundary."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from src.cli.config import read_yaml_mapping


@dataclass(frozen=True)
class RuntimeConfig:
    exchanges: Path
    database: Path
    audit: Path
    risk: Path
    watchlist: Path
    explicit_database: bool = False


_runtime: ContextVar[RuntimeConfig | None] = ContextVar("omnitrade_runtime", default=None)


def configure_runtime(path: Path | None = None) -> RuntimeConfig:
    path = path.expanduser().resolve() if path is not None else None
    root = path.parent if path is not None else Path.cwd()
    raw = read_yaml_mapping(path) if path is not None else {}
    if path is not None and not raw.get("database"):
        raise ValueError("A runtime profile requires an explicit shared database path")
    prefix = "" if path is not None else "config/"

    def resolve(name: str, default: str) -> Path:
        value = Path(raw.get(name, default)).expanduser()
        return (root / value).resolve() if not value.is_absolute() else value.resolve()

    config = RuntimeConfig(
        exchanges=resolve("exchanges", prefix + "exchanges.yaml"),
        database=resolve("database", "data/omnitrade.db"),
        audit=resolve("audit", "logs"),
        risk=resolve("risk", prefix + "risk.yaml"),
        watchlist=resolve("watchlist", prefix + "watchlist.yaml"),
        explicit_database="database" in raw,
    )
    _runtime.set(config)
    return config


def get_runtime_config() -> RuntimeConfig:
    return _runtime.get() or configure_runtime()


def get_database_path() -> Path:
    config = get_runtime_config()
    legacy = config.database.with_name("onefill.db")
    if not config.explicit_database and legacy.exists() and legacy != config.database:
        raise ValueError(
            "An existing onefill.db requires an explicit shared runtime profile. "
            "Pass --config with database pointing to the existing ledger before trading."
        )
    return config.database
