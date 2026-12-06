"""Progressive static typing contracts for core Standalone trading data (M02).

Only defines enums, minimal consumer-oriented ``TypedDict`` views, and
immutable value objects that already have active runtime consumers and match
real temporary Journal / native-fact payloads.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, NotRequired, TypedDict


class SendState(StrEnum):
    SEND_POSSIBLE = 'SEND_POSSIBLE'
    CALL_RETURNED = 'CALL_RETURNED'
    NATIVE_SEEN = 'NATIVE_SEEN'
    UNKNOWN = 'UNKNOWN'
    DEFINITELY_NOT_SENT = 'DEFINITELY_NOT_SENT'


class CancelStatus(StrEnum):
    SEND_POSSIBLE = 'SEND_POSSIBLE'
    CALL_RETURNED = 'CALL_RETURNED'
    UNKNOWN = 'UNKNOWN'
    DEFINITELY_NOT_SENT = 'DEFINITELY_NOT_SENT'
    NOT_NEEDED = 'NOT_NEEDED'


class CancelCapability(StrEnum):
    READY = 'READY'
    IN_FLIGHT = 'IN_FLIGHT'
    IDENTITY_UNAVAILABLE = 'IDENTITY_UNAVAILABLE'
    RETRIES_EXHAUSTED = 'RETRIES_EXHAUSTED'
    RISK_REFUSED = 'RISK_REFUSED'
    NO_REMAINING_ORDER = 'NO_REMAINING_ORDER'
    FACT_CONFLICT = 'FACT_CONFLICT'


class BrokerOrderState(StrEnum):
    NOT_SEEN = 'NOT_SEEN'
    ALIVE = 'ALIVE'
    FILLED = 'FILLED'
    CANCELLED = 'CANCELLED'
    REJECTED = 'REJECTED'


class CloseBucket(StrEnum):
    TODAY = 'today'
    HISTORICAL = 'historical'
    COMBINED = 'combined'
    UNKNOWN = 'unknown'


class ChildOrderRecord(TypedDict, total=False):
    """Minimal consumer contract for persisted child-order dicts read by risk, budget, and native-fact helpers."""

    child_order_id: str
    position_id: str | None
    contract_id: str
    effect: str
    direction: str
    native_offset: str | None
    original_qty: int
    filled_qty: int
    reported_fill_qty: int | None
    limit_price: str
    send_state: SendState | str
    broker_state: BrokerOrderState | str | None
    terminal_confirmed: bool
    terminal_conflict: bool
    native_id: str | None
    local_order_id: str | None
    native_trading_day: str | None
    native_order_time_ns: str | None
    broker_presence_observed: dict[str, Any] | None
    cancel_status: CancelStatus | str | None
    cancel_attempt: int
    cancel_seq: int
    cancel_risk_blocked: bool
    convergence_order: bool
    local_send_rejection: dict[str, Any] | None
    local_cancel_rejection: dict[str, Any] | None
    last_cancel_dispatch: dict[str, Any] | None
    cross_day_manual_resolution: dict[str, Any] | None
    cross_day_local_expiry: dict[str, Any] | None


class LocalOrderFactRecord(TypedDict):
    """Typed view of an unacknowledged local-session ``LOCAL_ORDER`` fact dict."""

    kind: Literal['LOCAL_ORDER']
    account_key: str
    provider: str
    contract_id: str
    direction: str
    native_offset: str
    child_order_id: str
    native_order_id: str
    trading_day: str


class BrokerOrderFactRecord(TypedDict):
    """Typed view of a verified native ``ORDER`` fact dict."""

    kind: Literal['ORDER']
    account_key: str
    provider: str
    contract_id: str
    direction: str
    native_offset: str
    child_order_id: str
    native_order_id: str
    trading_day: str
    status: BrokerOrderState | str
    filled_qty: int
    source_time_ns: NotRequired[str]
    native_message: NotRequired[str]
    rejection_category: NotRequired[str]
    rejection_detail: NotRequired[str]


class BrokerTradeFactRecord(TypedDict):
    """Typed view of a normalized native ``TRADE`` fact dict."""

    kind: Literal['TRADE']
    account_key: str
    provider: str
    contract_id: str
    direction: str
    native_offset: str
    child_order_id: str
    native_order_id: str
    trading_day: str
    native_trade_id: str
    quantity: int
    price: str
    fill_day: str
    source_time_ns: str


class PreparedEffectRecord(TypedDict):
    """Typed view of an execution effect committed to ``Journal.prepare`` before dispatch."""

    id: str
    kind: Literal['SEND', 'CANCEL']
    child_order_id: str
    contract_id: str
    account_key: str
    provider: str
    trading_day: str
    quantity: NotRequired[int]
    limit_price: NotRequired[str]
    native_offset: NotRequired[str]
    direction: NotRequired[str]
    price_intent: NotRequired[str]
    order_source: NotRequired[str]
    native_order_id: NotRequired[str]
    reason: NotRequired[str]
    cancel_attempt: NotRequired[int]
    cancel_seq: NotRequired[int]
    external_order: NotRequired[bool]
    throttle_mono_s: NotRequired[str]
    requested_wall_time: NotRequired[str]


@dataclass(frozen=True, slots=True)
class PositionBuckets:
    """Immutable broker-proved position bucket capacities for one contract side."""

    today: int
    historical: int
    total: int
    separated: bool
    buckets_incomplete: bool = False

    def __post_init__(self) -> None:
        if self.today < 0 or self.historical < 0 or self.total < 0:
            raise ValueError('Position bucket quantities must be nonnegative')

    def capacity_for(self, bucket: CloseBucket | str) -> int:
        key = str(bucket)
        if key == CloseBucket.TODAY:
            return self.today
        if key == CloseBucket.HISTORICAL:
            return self.historical
        if key == CloseBucket.COMBINED:
            return self.total
        return 0
