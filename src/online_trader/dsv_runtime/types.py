"""Progressive static typing contracts for core Standalone trading data (M02).

Uses ``StrEnum``, ``TypedDict``, and immutable ``dataclass`` records so existing
temporary Journal JSON serialization and IPC wire formats stay 100% compatible
while exposing missing fields, state mix-ups, and invalid combinations earlier.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, TypedDict


class SendState(StrEnum):
    PREPARED = 'PREPARED'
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


class CancelCapability(StrEnum):
    READY = 'READY'
    IN_FLIGHT = 'IN_FLIGHT'
    IDENTITY_UNAVAILABLE = 'IDENTITY_UNAVAILABLE'
    RETRIES_EXHAUSTED = 'RETRIES_EXHAUSTED'
    RISK_REFUSED = 'RISK_REFUSED'
    NO_REMAINING_ORDER = 'NO_REMAINING_ORDER'
    FACT_CONFLICT = 'FACT_CONFLICT'


class OrderEffect(StrEnum):
    OPEN = 'OPEN'
    REDUCE = 'REDUCE'


class OrderDirection(StrEnum):
    BUY = 'BUY'
    SELL = 'SELL'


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
    """Typed view of a persisted child-order dict inside temporary Journal state."""

    child_order_id: str
    position_id: str | None
    contract_id: str
    effect: str
    direction: str
    native_offset: str
    original_qty: int
    filled_qty: int
    reported_fill_qty: int
    limit_price: str
    send_state: str
    broker_state: str | None
    terminal_confirmed: bool
    terminal_conflict: bool
    native_id: str | None
    local_order_id: str | None
    native_trading_day: str
    native_order_time_ns: str | None
    broker_presence_observed: bool
    cancel_status: str | None
    cancel_attempt: int
    cancel_seq: int
    cancel_reason: str | None
    cancel_risk_blocked: bool
    convergence_order: bool
    local_send_rejection: dict[str, Any] | None
    local_cancel_rejection: dict[str, Any] | None
    last_cancel_dispatch: dict[str, Any] | None
    cross_day_manual_resolution: dict[str, Any] | None


class BrokerOrderFactRecord(TypedDict, total=False):
    """Typed view of a normalized native ORDER / LOCAL_ORDER fact dict."""

    kind: Literal['ORDER', 'LOCAL_ORDER']
    account_key: str
    provider: str
    contract_id: str
    direction: str
    native_offset: str
    child_order_id: str
    native_order_id: str
    trading_day: str
    status: str
    filled_qty: int
    source_time_ns: str
    native_message: str
    rejection_category: str
    rejection_detail: str


class BrokerTradeFactRecord(TypedDict):
    """Typed view of a normalized native TRADE fact dict."""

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


class MarketPermissionRecord(TypedDict, total=False):
    """Typed view of unified per-contract market phase and execution permissions."""

    contract_id: str
    market_phase: str
    evidence_state: str
    status_source: str
    continuous_matching: bool
    can_open: bool
    can_close: bool
    can_cancel: bool
    wait_reason: str | None
    live_trading_status: str | None


class MarketSnapshotRecord(TypedDict, total=False):
    """Typed view of one contract's round market snapshot."""

    contract_id: str
    session_open: str
    session_close: str
    opening_session: bool
    ticks: list[dict[str, Any]]
    external_orders: bool
    native_coverage: bool
    market_session_active: bool
    standalone_external_model: bool
    external_active_orders: bool
    market_permission: MarketPermissionRecord
    position_known: bool
    long_qty: int
    short_qty: int
    long_today: int | None
    long_historical: int | None
    short_today: int | None
    short_historical: int | None
    long_frozen_qty: int
    long_frozen_today: int
    long_frozen_historical: int
    short_frozen_qty: int
    short_frozen_today: int
    short_frozen_historical: int
    active_close_order_qty: dict[str, int]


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


@dataclass(frozen=True, slots=True)
class BrokerOrderFact:
    """Immutable typed representation of a verified broker order observation."""

    child_order_id: str
    native_order_id: str
    contract_id: str
    direction: OrderDirection
    native_offset: str
    trading_day: str
    status: BrokerOrderState
    filled_qty: int
    source_time_ns: str | None = None
    native_message: str | None = None
    rejection_category: str | None = None
    rejection_detail: str | None = None

    @classmethod
    def from_record(cls, record: BrokerOrderFactRecord) -> BrokerOrderFact:
        return cls(
            child_order_id=record['child_order_id'],
            native_order_id=record['native_order_id'],
            contract_id=record['contract_id'],
            direction=OrderDirection(record['direction']),
            native_offset=record['native_offset'],
            trading_day=record['trading_day'],
            status=BrokerOrderState(record['status']),
            filled_qty=int(record['filled_qty']),
            source_time_ns=record.get('source_time_ns'),
            native_message=record.get('native_message'),
            rejection_category=record.get('rejection_category'),
            rejection_detail=record.get('rejection_detail'),
        )


@dataclass(frozen=True, slots=True)
class BrokerTradeFact:
    """Immutable typed representation of a verified broker fill observation."""

    child_order_id: str
    native_order_id: str
    native_trade_id: str
    contract_id: str
    direction: OrderDirection
    native_offset: str
    trading_day: str
    fill_day: str
    quantity: int
    price: str
    source_time_ns: str

    @classmethod
    def from_record(cls, record: BrokerTradeFactRecord) -> BrokerTradeFact:
        return cls(
            child_order_id=record['child_order_id'],
            native_order_id=record['native_order_id'],
            native_trade_id=record['native_trade_id'],
            contract_id=record['contract_id'],
            direction=OrderDirection(record['direction']),
            native_offset=record['native_offset'],
            trading_day=record['trading_day'],
            fill_day=record['fill_day'],
            quantity=int(record['quantity']),
            price=record['price'],
            source_time_ns=record['source_time_ns'],
        )


@dataclass(frozen=True, slots=True)
class ExecutionIntent:
    """Immutable planned execution effect prior to Journal commit and dispatch."""

    kind: Literal['SEND', 'CANCEL']
    contract_id: str
    child_order_id: str
    effect: OrderEffect | None = None
    direction: OrderDirection | None = None
    native_offset: str | None = None
    quantity: int | None = None
    limit_price: str | None = None
    reason: str | None = None
