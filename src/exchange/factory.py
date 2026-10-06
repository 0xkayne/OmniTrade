import asyncio
import logging

from src.exchange.arcus import ArcusExchange
from src.exchange.base import BaseExchange
from src.exchange.binance import BinanceExchange
from src.exchange.ccxt import CCXTExchange
from src.market.instrument import NetworkType

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 15.0
NATIVE_ADAPTERS = {"arcus": ArcusExchange}


class ExchangeFactory:
    """交易所工厂，统一创建和管理交易所实例 - 增强网络支持"""

    @staticmethod
    def create_exchange(name: str, config: dict, secrets: dict) -> BaseExchange:
        """根据配置创建交易所实例"""
        exchange_type = config.get("type", "ccxt")

        if exchange_type == "native":
            adapter_name = str(config.get("adapter", name)).lower()
            adapter = NATIVE_ADAPTERS.get(adapter_name)
            if adapter is None:
                raise ValueError(f"未注册的native交易所适配器: venue={name}, adapter={adapter_name}")
            return adapter(name, config, secrets)

        elif exchange_type == "ccxt":
            if name == "binance":
                return BinanceExchange(name, config, secrets)
            return CCXTExchange(name, config, secrets)

        else:
            raise ValueError(f"不支持的交易所类型: {exchange_type}")

    @staticmethod
    async def initialize_exchanges(
        exchange_configs: dict,
        secrets: dict,
        target_network: NetworkType | None = None,
        *,
        fail_fast: bool = False,
    ) -> dict[str, BaseExchange]:
        """批量初始化所有启用的交易所

        Args:
            exchange_configs: 交易所配置字典
            secrets: 交易所密钥字典
            target_network: 目标网络，如果指定则覆盖配置中的 default_network
        """
        exchanges = {}

        async def close_created(created):
            outcomes = await asyncio.gather(*(item.close() for item in created), return_exceptions=True)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    logger.warning("Exchange initialization cleanup failed (%s)", type(outcome).__name__)

        for name, config in exchange_configs.items():
            if config.get("enabled", False):
                exchange = None
                try:
                    # 如果指定了目标网络，覆盖配置中的 default_network
                    if target_network:
                        config = config.copy()  # 避免修改原始配置
                        config["default_network"] = target_network.value

                    exchange = ExchangeFactory.create_exchange(name, config, secrets.get(name, {}))
                    exchange.execution_account_id = str(config.get("account_id", "default"))
                    await asyncio.wait_for(exchange.connect(), timeout=CONNECT_TIMEOUT_SECONDS)

                    # 简洁输出网络信息（走日志 stderr，避免污染 --json 的 stdout）
                    network_info = exchange.get_network_info()
                    logger.info("✅ %s: %s", name, network_info["network"])

                    exchanges[name] = exchange
                except BaseException as exc:
                    if exchange is not None:
                        await close_created([exchange])
                    if not isinstance(exc, Exception):
                        await close_created(exchanges.values())
                        raise
                    detail = (
                        f"connect timed out after {CONNECT_TIMEOUT_SECONDS}s"
                        if isinstance(exc, asyncio.TimeoutError)
                        else f"exchange initialization failed ({type(exc).__name__})"
                    )
                    # Transport exceptions may include signed URLs or echoed credentials.
                    logger.error("%s: %s", name, detail)
                    if fail_fast:
                        await close_created(exchanges.values())
                        raise RuntimeError(f"{name}: {detail}") from None

        return exchanges
