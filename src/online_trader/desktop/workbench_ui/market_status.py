"""Display labels for accepted market and convergence projections."""

from collections.abc import Iterable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Any

ProjectionRecord = Mapping[str, Any]


class QuoteHealth(StrEnum):
    """Structured per-contract quote health states."""

    FRESH = 'FRESH'
    STALE = 'STALE'
    QUIET = 'QUIET'
    CLOSED = 'CLOSED'
    WAITING_FIRST_QUOTE = 'WAITING_FIRST_QUOTE'
    WAITING = 'WAITING'
    INVALID = 'INVALID'
    SESSION_MISMATCH = 'SESSION_MISMATCH'
    CLOCK_ERROR = 'CLOCK_ERROR'
    BACKLOGGED = 'BACKLOGGED'
    UNKNOWN = 'UNKNOWN'


QUOTE_HEALTH_LABELS: Mapping[QuoteHealth, str] = MappingProxyType({
    QuoteHealth.FRESH: '新鲜',
    QuoteHealth.STALE: '行情已滞后',
    QuoteHealth.QUIET: '盘口静默',
    QuoteHealth.CLOSED: '休市',
    QuoteHealth.WAITING_FIRST_QUOTE: '等待首笔报价',
    QuoteHealth.WAITING: '等待行情',
    QuoteHealth.INVALID: '报价异常',
    QuoteHealth.SESSION_MISMATCH: '跨盘段报价',
    QuoteHealth.CLOCK_ERROR: '时钟异常',
    QuoteHealth.BACKLOGGED: '本机处理积压',
    QuoteHealth.UNKNOWN: '状态未知',
})

QUOTE_HEALTH_BY_LABEL: Mapping[str, QuoteHealth] = MappingProxyType({
    label: health for health, label in QUOTE_HEALTH_LABELS.items()
})

_SYMBOL_HEALTH_MAP: Mapping[str, QuoteHealth] = MappingProxyType({
    'FRESH': QuoteHealth.FRESH,
    'STALE': QuoteHealth.STALE,
    'QUIET': QuoteHealth.QUIET,
    'MARKET_CLOSED': QuoteHealth.CLOSED,
    'WAITING_FIRST_QUOTE': QuoteHealth.WAITING_FIRST_QUOTE,
    'INVALID_QUOTE': QuoteHealth.INVALID,
    'SESSION_MISMATCH': QuoteHealth.SESSION_MISMATCH,
})


def normalize_quote_health(value: QuoteHealth | str) -> QuoteHealth:
    """Normalize a QuoteHealth member, enum string, or display label fail-closed."""
    if isinstance(value, QuoteHealth):
        return value
    if value in QUOTE_HEALTH_BY_LABEL:
        return QUOTE_HEALTH_BY_LABEL[value]
    try:
        return QuoteHealth(value)
    except ValueError:
        return QuoteHealth.UNKNOWN


def current_trading_day(view: ProjectionRecord) -> str | None:
    day = (view.get('account_metrics') or {}).get('trading_day')
    if day is not None:
        return day
    days = {item['trading_day'] for item in view['markets'] if item.get('fresh') and item.get('trading_day')}
    return next(iter(days)) if len(days) == 1 else None


CONVERGENCE_WAIT_MESSAGES = {
    'DEFERRED_AUCTION_ORDERING': '集合竞价申报期暂停主动平仓，保留目标等待连续交易',
    'DEFERRED_AUCTION_MATCH': '集合竞价撮合期禁止报撤单，等待连续交易',
    'DEFERRED_HALTED': '市场临时停牌或延迟开市，等待恢复交易',
    'DEFERRED_STATUS_UNKNOWN': '市场交易状态或时段暂未确认，保留目标等待',
    'DEFERRED_OUTSIDE_SESSION': '当前休市或未开盘，保留目标等待开盘',
    'DEFERRED_SESSION_OR_QUOTE': '等待连续交易时段与有效行情',
    'DEFERRED_QUOTE_UNAVAILABLE': '等待当前盘次有效行情',
    'DEFERRED_LIMIT_LOCKED': '涨跌停封板暂无成交盘口，保留目标等待流动性',
    'DEFERRED_NO_LEGAL_PRICE': '当前盘口缺少合法委托价，等待有效报价',
    'DEFERRED_TRANSIENT_RETRY_BACKOFF': '柜台临时状态或流控退避中，稍后自动重试',
    'DEFERRED_NO_TRADING_PERMISSION': '账号缺少该合约交易权限，已暂停自动报单',
    'DEFERRED_STRUCTURAL_REJECTION': '柜台拒单条件未变化，等待持仓/挂单或盘口变化后重试',
    'DEFERRED_STARTUP_EVIDENCE_PENDING': '启动证据待核对，暂缓自动收敛（不影响其他正常合约）',
    'WAITING_NON_STRATEGY_CANCEL': '正在撤销非策略活动挂单',
    'WAITING_PRIOR_DAY_ORDER_CANCEL': '正在自动撤销跨日遗留活动挂单',
}


QUOTE_TIME_MESSAGES = {
    'CALENDAR_COVERAGE_UNKNOWN': '当前时段无完整日历',
    'QUOTE_OUTSIDE_CURRENT_SESSION': '当前休市',
    'AUCTION_QUOTE': '当前处于集合竞价阶段',
    'QUOTE_UNAVAILABLE': '尚无当前报价',
    'QUOTE_TIMESTAMP_INVALID': '报价时间格式无效',
    'QUOTE_SESSION_UNKNOWN': '报价所属交易时段无法确认',
    'QUOTE_SESSION_MISMATCH': '报价属于其他交易时段',
    'QUOTE_TIME_REGRESSION': '报价源时间发生倒退',
    'QUOTE_LEADS_LOCAL_UTC': '源报价时间领先应用 UTC',
    'QUOTE_REFERENCE_CONFLICT': '报价时间与独立参考冲突',
    'QUOTE_STALE': '当前报价已过时',
    'CABINET_DAY_UNPROVED': '柜台交易日待核对',
    'CLOCK_PROTECTION_WINDOW_EXPIRED': '参考时钟保护窗口已过',
}


QUIET_ENTRY_REASONS = {
    'CANDLE_OPPORTUNITY_CONSUMED',
    'OBSERVATION_ONLY_BACKLOG',
    'LONG:TRIGGER_NOT_REACHED',
    'SHORT:TRIGGER_NOT_REACHED',
    'DUPLICATE_MARKET_EVENT',
}


def convergence_status_label(conv_state: str | None, wait_reason: str | None, *, configured: bool) -> str:
    code = conv_state or wait_reason
    if code == 'DEFERRED_AUCTION_ORDERING' or wait_reason == 'DEFERRED_AUCTION_ORDERING':
        return '集合竞价申报待平' if configured else '集合竞价待清仓'
    if code == 'DEFERRED_AUCTION_MATCH' or wait_reason == 'DEFERRED_AUCTION_MATCH':
        return '集合竞价撮合待平' if configured else '竞价撮合待清仓'
    if code == 'DEFERRED_HALTED' or wait_reason == 'DEFERRED_HALTED':
        return '暂停待平' if configured else '停牌待清仓'
    if code == 'DEFERRED_LIMIT_LOCKED':
        return '封板待平'
    if code == 'DEFERRED_NO_TRADING_PERMISSION':
        return '无权限阻断'
    if code == 'DEFERRED_STRUCTURAL_REJECTION':
        return '拒单待核对'
    if code == 'DEFERRED_STARTUP_EVIDENCE_PENDING':
        return '证据待核对'
    if code == 'DEFERRED_TRANSIENT_RETRY_BACKOFF':
        return '退避重报中'
    if code == 'DEFERRED_STATUS_UNKNOWN' or wait_reason == 'DEFERRED_STATUS_UNKNOWN':
        return '状态待确认'
    if code in {'DEFERRED_SESSION_OR_QUOTE', 'DEFERRED_OUTSIDE_SESSION', 'DEFERRED_QUOTE_UNAVAILABLE'}:
        return '休市待平'
    if code in {'CANCELLING_NON_STRATEGY_ORDERS', 'CANCELLING_PRIOR_DAY_ORDERS'}:
        return '撤销委托中'
    return '收敛平仓中' if configured else '清仓收敛中'


def market_quote_health(
    markets: Mapping[str, ProjectionRecord], codes: Iterable[str], monitor: ProjectionRecord
) -> dict[str, QuoteHealth]:
    """Classify per-contract quote health into structured QuoteHealth values."""
    legacy_resting = monitor.get('quote_status') == '休市' and not any(
        quote.get('market_session_active') is True or quote.get('fresh') for quote in markets.values()
    )
    states: dict[str, QuoteHealth] = {}
    for code in codes:
        quote = markets.get(code, {})
        reason = quote.get('quote_time_reason')
        symbol_health = quote.get('symbol_health')
        if quote.get('local_market_wait_ns') is not None:
            states[code] = QuoteHealth.BACKLOGGED
        elif reason in {'CLOCK_PROTECTION_WINDOW_EXPIRED', 'QUOTE_LEADS_LOCAL_UTC', 'QUOTE_REFERENCE_CONFLICT'}:
            states[code] = QuoteHealth.CLOCK_ERROR
        elif symbol_health in _SYMBOL_HEALTH_MAP:
            states[code] = _SYMBOL_HEALTH_MAP[symbol_health]
        elif reason == 'QUOTE_OUTSIDE_CURRENT_SESSION':
            states[code] = QuoteHealth.CLOSED
        elif reason == 'QUOTE_SESSION_MISMATCH':
            states[code] = QuoteHealth.SESSION_MISMATCH
        elif reason in {'QUOTE_TIMESTAMP_INVALID', 'QUOTE_TIME_REGRESSION', 'QUOTE_SESSION_UNKNOWN'}:
            states[code] = QuoteHealth.INVALID
        elif quote.get('fresh'):
            states[code] = QuoteHealth.FRESH
        elif legacy_resting and reason is None and quote.get('market_session_active') is not True:
            states[code] = QuoteHealth.CLOSED
        elif quote.get('source_time_utc'):
            states[code] = QuoteHealth.STALE
        else:
            states[code] = QuoteHealth.WAITING
    return states


def market_quote_states(
    markets: Mapping[str, ProjectionRecord], codes: Iterable[str], monitor: ProjectionRecord
) -> dict[str, str]:
    """Return localized per-contract quote status labels for display tables."""
    return {
        code: QUOTE_HEALTH_LABELS[health]
        for code, health in market_quote_health(markets, codes, monitor).items()
    }
