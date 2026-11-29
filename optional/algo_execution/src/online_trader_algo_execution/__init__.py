"""Optional algorithmic execution enhancement package for OnlineTrader.

Pure in-memory deterministic computation only: no SDK, broker, file, network,
thread, process, or wall-clock dependencies.
"""

from online_trader_algo_execution.adaptive import AdaptiveExecutionEngine
from online_trader_algo_execution.twap import compute_twap_cumulative_release

API_VERSION = 1
PACKAGE_VERSION = '0.2.0'


def create_engine() -> AdaptiveExecutionEngine:
    return AdaptiveExecutionEngine(api_version=API_VERSION, package_version=PACKAGE_VERSION)


__all__ = [
    'API_VERSION',
    'PACKAGE_VERSION',
    'AdaptiveExecutionEngine',
    'compute_twap_cumulative_release',
    'create_engine',
]
