"""Optional algorithmic execution enhancement package for OnlineTrader.

Pure in-memory deterministic computation only: no SDK, broker, file, network,
thread, process, or wall-clock dependencies.
"""

from online_trader_algo_execution.adaptive import AdaptiveExecutionEngine

API_VERSION = 1
PACKAGE_VERSION = '0.1.0'


def create_engine() -> AdaptiveExecutionEngine:
    return AdaptiveExecutionEngine(api_version=API_VERSION, package_version=PACKAGE_VERSION)


__all__ = ['API_VERSION', 'PACKAGE_VERSION', 'AdaptiveExecutionEngine', 'create_engine']
