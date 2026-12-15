"""Parent-side, event-driven Fake Broker for the QA Target Owner harness.

Outbound adapter calls are observations only. Broker acceptance, order updates,
trades and position changes happen only through explicit methods below.
This module is QA-only and never connects to a real gateway.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
from threading import RLock

from online_trader.domain.values import decimal_text, decimal_value, quantity
from online_trader.errors import TraderError
from qa.target_owner.offline_runtime import CONTRACT, DAY


class FakeBrokerError(ValueError):
    """The requested fake broker transition contradicts its explicit facts."""


@dataclass
class FakeBrokerOrder:
    request: dict[str, object]
    send_effect_id: str
    send_adapter_result: str
    native_order_id: str | None = None
    status: str = "SEND_REQUESTED"
    reported_filled_qty: int = 0
    traded_qty: int = 0
    cancel_effect_ids: list[str] = field(default_factory=list)


class FakeBroker:
    """Offline broker model with separately ordered native facts across one or more contracts.

    The model starts flat. Call ``observe_adapter_event`` for Owner outputs,
    then explicitly call ``accept_order``, ``report_order``, ``report_trade``
    or ``confirm_cancel`` to create broker facts. ``prepare_frame`` snapshots
    those facts and current broker positions for the next Owner round.
    """

    def __init__(self, *, account_key: str, contract: str = CONTRACT,
                 contracts: list[str] | tuple[str, ...] | None = None,
                 trading_day: str = DAY, provider: str = "OFFLINE",
                 session_id: str = "qa-fake-broker-session",
                 trace_path: str | Path,
                 run_id: str | None = None):
        if not isinstance(account_key, str) or not account_key.startswith("DEV:"):
            raise FakeBrokerError("Fake Broker requires a DEV account key")
        ordered_contracts = tuple(dict.fromkeys([contract, *(contracts or ())]))
        for code in ordered_contracts:
            if not isinstance(code, str) or "." not in code:
                raise FakeBrokerError("Fake Broker requires valid exchange.symbol contracts")
        if not isinstance(trading_day, str) or len(trading_day) != 10:
            raise FakeBrokerError("Fake Broker requires an ISO trading_day YYYY-MM-DD")
        if provider != "OFFLINE":
            raise FakeBrokerError("Fake Broker provider must be OFFLINE")
        if not isinstance(session_id, str) or not session_id:
            raise FakeBrokerError("A stable fake session id is required")
        if run_id is not None and (not isinstance(run_id, str) or not run_id):
            raise FakeBrokerError("A nonempty harness run id is required")

        self.account_key = account_key
        self.contract = contract
        self.contracts = ordered_contracts
        self.trading_day = trading_day
        self.provider = provider
        self.session_id = session_id
        self.run_id = run_id or "qa-fake-broker"
        self._orders: dict[str, FakeBrokerOrder] = {}
        self._native_orders: dict[str, str] = {}
        self._external_orders: dict[str, dict[str, object]] = {}
        self._trades: dict[str, dict[str, object]] = {}
        self._positions_by_contract: dict[str, dict[str, int]] = {
            code: {
                "long_today": 0, "long_historical": 0,
                "short_today": 0, "short_historical": 0,
            }
            for code in self.contracts
        }
        self._positions = self._positions_by_contract[self.contract]
        self._pending_facts: list[dict[str, object]] = []
        self._held_facts: list[dict[str, object]] = []
        self._hold_new_facts = False
        self._sequence = 0
        self._last_monotonic_ms = -1
        self._next_order_id = 1
        self._next_trade_id = 1
        self._trace_seq = 0
        self._events: list[dict[str, object]] = []
        self._trace_path = Path(trace_path).resolve()
        self._trace_path.parent.mkdir(parents=True, exist_ok=True)
        self._trace_path.open("x", encoding="utf-8").close()
        self._inflight: dict[str, object] | None = None
        self._inflight_fact_count = 0
        self._delivery_cursor: int | None = None
        self._delivery_started = False
        self._lock = RLock()

    @property
    def orders(self) -> dict[str, dict[str, object]]:
        with self._lock:
            return {
                child: {
                    "request": deepcopy(order.request),
                    "send_effect_id": order.send_effect_id,
                    "send_adapter_result": order.send_adapter_result,
                    "native_order_id": order.native_order_id,
                    "status": order.status,
                    "reported_filled_qty": order.reported_filled_qty,
                    "traded_qty": order.traded_qty,
                    "cancel_effect_ids": list(order.cancel_effect_ids),
                }
                for child, order in self._orders.items()
            }

    @property
    def events(self) -> tuple[dict[str, object], ...]:
        with self._lock:
            return tuple(deepcopy(self._events))

    @property
    def pending_facts(self) -> tuple[dict[str, object], ...]:
        with self._lock:
            return tuple(deepcopy(self._pending_facts))

    @property
    def held_facts(self) -> tuple[dict[str, object], ...]:
        with self._lock:
            return tuple(deepcopy(self._held_facts))

    def set_fact_delivery_hold(self, hold: bool) -> None:
        """When True, newly created broker facts are held instead of queued for immediate delivery."""
        with self._lock:
            self._hold_new_facts = bool(hold)
            self._record("BROKER_FACT_HOLD_UPDATED", hold=self._hold_new_facts)

    def hold_pending_facts(self) -> int:
        """Move currently pending facts into the held queue to simulate delayed/interrupted broker return."""
        with self._lock:
            if self._inflight is not None:
                raise FakeBrokerError("Cannot hold pending facts while a broker frame is inflight")
            moved = len(self._pending_facts)
            if moved:
                self._held_facts.extend(self._pending_facts)
                self._pending_facts.clear()
                self._record("BROKER_FACTS_HELD", count=moved, total_held=len(self._held_facts))
            return moved

    def release_held_facts(self, count: int | None = None, *, reverse_order: bool = False) -> int:
        """Release held broker facts into the pending delivery queue (optionally reordered)."""
        with self._lock:
            if count is None:
                batch = list(self._held_facts)
                self._held_facts.clear()
            else:
                if count <= 0:
                    return 0
                batch = list(self._held_facts[:count])
                del self._held_facts[:count]
            if reverse_order:
                batch.reverse()
            if batch:
                self._pending_facts.extend(batch)
                self._record(
                    "BROKER_FACTS_RELEASED",
                    count=len(batch),
                    reverse_order=bool(reverse_order),
                    remaining_held=len(self._held_facts),
                )
            return len(batch)

    def _enqueue_fact(self, fact: dict[str, object]) -> None:
        target = self._held_facts if self._hold_new_facts else self._pending_facts
        target.append(deepcopy(fact))

    @property
    def positions(self) -> dict[str, int]:
        with self._lock:
            return self._position_snapshot(self.contract)

    @property
    def positions_by_contract(self) -> dict[str, dict[str, int]]:
        with self._lock:
            return {code: self._position_snapshot(code) for code in self.contracts}

    def positions_for(self, contract_id: str) -> dict[str, int]:
        with self._lock:
            if contract_id not in self._positions_by_contract:
                raise FakeBrokerError(f"Unknown broker contract: {contract_id}")
            return self._position_snapshot(contract_id)

    def seed_external_position(
        self,
        contract_id: str,
        *,
        long_today: int = 0,
        long_historical: int = 0,
        short_today: int = 0,
        short_historical: int = 0,
    ) -> dict[str, int]:
        """Seed pre-existing broker holdings on a configured or unconfigured contract."""
        with self._lock:
            bucket = self._positions_by_contract.setdefault(contract_id, {
                "long_today": 0, "long_historical": 0, "short_today": 0, "short_historical": 0,
            })
            bucket["long_today"] = self._quantity(long_today)
            bucket["long_historical"] = self._quantity(long_historical)
            bucket["short_today"] = self._quantity(short_today)
            bucket["short_historical"] = self._quantity(short_historical)
            self._record("EXTERNAL_POSITION_SEEDED", contract_id=contract_id, positions=dict(bucket))
            return self._position_snapshot(contract_id)

    def add_external_order(
        self,
        native_order_id: str,
        contract_id: str,
        direction: str,
        native_offset: str,
        volume_left: int,
        *,
        limit_price: str = "1060",
    ) -> dict[str, object]:
        """Register an active non-strategy broker order before a frame."""
        with self._lock:
            if not isinstance(native_order_id, str) or not native_order_id:
                raise FakeBrokerError("External order requires a nonempty native_order_id")
            if direction not in {"BUY", "SELL"}:
                raise FakeBrokerError("Invalid external order direction")
            record = {
                "native_order_id": native_order_id,
                "contract_id": contract_id,
                "direction": direction,
                "native_offset": native_offset,
                "volume_left": self._quantity(volume_left, positive=True),
                "limit_price": self._price(limit_price),
                "status": "ALIVE",
                "cancel_effect_ids": [],
            }
            self._external_orders[native_order_id] = record
            self._record("EXTERNAL_ORDER_ADDED", **record)
            return deepcopy(record)

    def confirm_external_cancel(self, native_order_id: str) -> dict[str, object]:
        """Mark a previously observed non-strategy active order CANCELLED at broker."""
        with self._lock:
            ext = self._external_orders.get(native_order_id)
            if ext is None or not ext.get("cancel_effect_ids"):
                raise FakeBrokerError("No outbound cancel was observed for this external order")
            ext["status"] = "CANCELLED"
            ext["volume_left"] = 0
            self._record("EXTERNAL_ORDER_CANCELLED", native_order_id=native_order_id)
            return deepcopy(ext)

    def roll_trading_day(self, new_trading_day: str) -> dict[str, int]:
        """Advance broker cabinet trading day, moving today positions to historical."""
        with self._lock:
            if not isinstance(new_trading_day, str) or new_trading_day <= self.trading_day:
                raise FakeBrokerError("New trading_day must advance strictly forward")
            previous_day = self.trading_day
            for bucket in self._positions_by_contract.values():
                bucket["long_historical"] += bucket["long_today"]
                bucket["long_today"] = 0
                bucket["short_historical"] += bucket["short_today"]
                bucket["short_today"] = 0
            self.trading_day = new_trading_day
            snap = self._position_snapshot(self.contract)
            self._record(
                "BROKER_TRADING_DAY_ROLLED",
                previous_day=previous_day,
                new_trading_day=new_trading_day,
                positions=snap,
                positions_by_contract=self.positions_by_contract,
            )
            return snap

    def reset_session_sequence(self) -> None:
        """Reset inbound frame sequence for a newly started Runtime boot reconnecting to the same broker."""
        with self._lock:
            if self._inflight is not None:
                raise FakeBrokerError("Cannot reset sequence with an inflight frame")
            self._sequence = 0
            self._record("BROKER_SESSION_RECONNECTED")

    def snapshot(self) -> dict[str, object]:
        """Return an isolated read-only snapshot of current broker truth."""
        with self._lock:
            active_children = [
                child for child, order in self._orders.items()
                if order.status == "ALIVE" and order.native_order_id is not None
            ]
            return {
                "account_key": self.account_key,
                "provider": self.provider,
                "contract_id": self.contract,
                "contracts": list(self.contracts),
                "trading_day": self.trading_day,
                "session_id": self.session_id,
                "positions": self._position_snapshot(self.contract),
                "positions_by_contract": {code: self._position_snapshot(code) for code in self.contracts},
                "orders": self.orders,
                "active_children": active_children,
                "trades": deepcopy(self._trades),
                "pending_fact_count": len(self._pending_facts) + len(self._held_facts),
                "held_fact_count": len(self._held_facts),
            }

    def prepare_broker_snapshot(
        self,
        *,
        frame_id: str,
        sequence: int,
        complete: bool = True,
        synchronized: bool | None = None,
        broker_order_snapshot_complete: bool | None = None,
        absent_orders: list[str] | None = None,
    ) -> dict[str, object]:
        """Snapshot broker positions, active orders and pending native facts for a frame.

        Call ``acknowledge_frame(frame_id)`` once the Owner reports ``FACT_FRAME_APPLIED``.
        """
        with self._lock:
            if self._inflight is not None:
                raise FakeBrokerError("A broker frame is already prepared; deliver or resolve it first")
            if not isinstance(frame_id, str) or not frame_id:
                raise FakeBrokerError("Prepared broker snapshot requires a frame_id")
            if type(sequence) is not int or sequence <= self._sequence:
                raise FakeBrokerError("Scenario sequence must move forward explicitly")
            if type(complete) is not bool:
                raise FakeBrokerError("Frame completeness must be explicit")
            if synchronized is None:
                synchronized = complete
            if type(synchronized) is not bool or (synchronized and not complete):
                raise FakeBrokerError("An incomplete frame cannot claim synchronization")
            position = self._position_snapshot(self.contract)
            positions_by_contract = {code: self._position_snapshot(code) for code in self.contracts}
            facts = deepcopy(self._pending_facts) if complete else []
            active_children = [
                child for child, order in self._orders.items()
                if order.status == "ALIVE" and order.native_order_id is not None
            ]
            snapshot = {
                "frame_id": frame_id,
                "sequence": sequence,
                "session_id": self.session_id,
                "complete": complete,
                "synchronized": synchronized,
                "sync_orders": active_children,
                "positions": position,
                "positions_by_contract": positions_by_contract,
                "native": facts,
            }
            if broker_order_snapshot_complete is not None:
                snapshot["broker_order_snapshot_complete"] = bool(broker_order_snapshot_complete)
            if absent_orders is not None:
                snapshot["absent_orders"] = list(absent_orders)
            alive_external = [
                {
                    "native_order_id": nid,
                    "contract_id": ext["contract_id"],
                    "direction": ext["direction"],
                    "native_offset": ext["native_offset"],
                    "volume_left": ext["volume_left"],
                    "limit_price": ext["limit_price"],
                }
                for nid, ext in sorted(self._external_orders.items())
                if ext["status"] == "ALIVE" and int(ext["volume_left"]) > 0
            ]
            if alive_external:
                snapshot["non_strategy_orders"] = alive_external
            self._sequence = sequence
            self._inflight = {"id": frame_id, "sequence": sequence}
            self._inflight_fact_count = len(facts)
            self._delivery_cursor = None
            self._delivery_started = False
            self._record(
                "BROKER_SNAPSHOT_PREPARED",
                frame_id=frame_id,
                sequence=sequence,
                native_fact_count=len(facts),
                complete=complete,
                synchronized=synchronized,
                positions=position,
                positions_by_contract=positions_by_contract,
            )
            return deepcopy(snapshot)

    def observe_adapter_event(self, event: dict[str, object]) -> None:
        """Record a Fake Adapter call without inventing a broker response."""
        if not isinstance(event, dict):
            raise FakeBrokerError("Adapter observation must be an object")
        event_type = event.get("event_type")
        request = event.get("request")
        if event_type not in {"OUTBOUND_SEND", "OUTBOUND_CANCEL"} or not isinstance(request, dict):
            raise FakeBrokerError("Expected an observed outbound send or cancel")
        if event.get("adapter_result") not in {"RETURNED", "ERROR"}:
            raise FakeBrokerError("Adapter observation has no explicit call result")

        with self._lock:
            child_id = request.get("child_order_id")
            effect_id = request.get("id")
            if not isinstance(child_id, str) or not child_id or not isinstance(effect_id, str) or not effect_id:
                raise FakeBrokerError("Outbound request lacks child and effect identities")
            if (request.get("account_key") != self.account_key or
                    request.get("provider") != self.provider or
                    (request.get("contract_id") not in self.contracts
                     and request.get("contract_id") not in self._positions_by_contract) or
                    request.get("trading_day") != self.trading_day):
                raise FakeBrokerError("Outbound request is outside this fake account scope")

            if event_type == "OUTBOUND_SEND":
                if request.get("kind") != "SEND":
                    raise FakeBrokerError("Observed send does not contain a SEND effect")
                direction = request.get("direction")
                offset = request.get("native_offset")
                if direction not in {"BUY", "SELL"} or offset not in {
                        "OPEN", "CLOSE", "CLOSETODAY", "CLOSEYESTERDAY"}:
                    raise FakeBrokerError("Fake Broker does not recognize the order side or offset")
                qty = self._quantity(request.get("quantity"), positive=True)
                limit_price = self._price(request.get("limit_price"))
                clean_request = deepcopy(request)
                clean_request["quantity"] = qty
                clean_request["limit_price"] = limit_price
                prior = self._orders.get(child_id)
                if prior is None:
                    self._orders[child_id] = FakeBrokerOrder(
                        request=clean_request,
                        send_effect_id=effect_id,
                        send_adapter_result=str(event["adapter_result"]),
                    )
                elif prior.request != clean_request or prior.send_effect_id != effect_id:
                    raise FakeBrokerError("A child id was reused for a different send request")
                self._record("OUTBOUND_SEND_OBSERVED", child_order_id=child_id,
                             effect_id=effect_id, adapter_result=event["adapter_result"],
                             request=clean_request)
                return

            if request.get("kind") != "CANCEL":
                raise FakeBrokerError("Observed cancel does not contain a CANCEL effect")
            if request.get("external_order"):
                nid = str(request.get("native_order_id") or "")
                ext = self._external_orders.get(nid)
                if ext is None:
                    raise FakeBrokerError("External cancel targets unknown native order id")
                ext.setdefault("cancel_effect_ids", [])
                if effect_id not in ext["cancel_effect_ids"]:
                    ext["cancel_effect_ids"].append(effect_id)
                self._record("OUTBOUND_EXTERNAL_CANCEL_OBSERVED", native_order_id=nid,
                             effect_id=effect_id, adapter_result=event["adapter_result"],
                             broker_state=ext["status"])
                return
            order = self._orders.get(child_id)
            if order is None or order.native_order_id is None:
                raise FakeBrokerError("Cancel request has no previously accepted fake order")
            if request.get("native_order_id") != order.native_order_id:
                raise FakeBrokerError("Cancel request changed the accepted native order identity")
            if effect_id not in order.cancel_effect_ids:
                order.cancel_effect_ids.append(effect_id)
            self._record("OUTBOUND_CANCEL_OBSERVED", child_order_id=child_id,
                         effect_id=effect_id, native_order_id=order.native_order_id,
                         adapter_result=event["adapter_result"], broker_state=order.status)

    def accept_order(self, child_order_id: str, *, native_order_id: str | None = None) -> dict[str, object]:
        """Explicitly accept an observed send and queue an ALIVE order fact."""
        with self._lock:
            order = self._send_order(child_order_id)
            if order.status != "SEND_REQUESTED":
                raise FakeBrokerError("Order acceptance was already decided")
            native_id = native_order_id or f"fake-native-order-{self._next_order_id:06d}"
            self._next_order_id += 1
            self._bind_native_id(child_order_id, order, native_id)
            fact = self._queue_order_fact(order, "ALIVE", 0, allow_accept=True)
            self._record("ORDER_ACCEPTED", child_order_id=child_order_id,
                         native_order_id=native_id, fact=fact)
            return deepcopy(fact)

    def reject_order(self, child_order_id: str, *, native_order_id: str | None = None,
                     native_message: str | None = None,
                     rejection_category: str | None = None,
                     rejection_detail: str | None = None) -> dict[str, object]:
        """Explicitly reject an observed send; a send call alone is not acceptance."""
        with self._lock:
            order = self._send_order(child_order_id)
            if order.status != "SEND_REQUESTED" or order.traded_qty or order.reported_filled_qty:
                raise FakeBrokerError("Only an undecided, unfilled order can be rejected")
            native_id = native_order_id or f"fake-native-order-{self._next_order_id:06d}"
            self._next_order_id += 1
            self._bind_native_id(child_order_id, order, native_id)
            fact = self._queue_order_fact(
                order, "REJECTED", 0,
                native_message=native_message,
                rejection_category=rejection_category,
                rejection_detail=rejection_detail,
            )
            self._record("ORDER_REJECTED", child_order_id=child_order_id,
                         native_order_id=native_id, fact=fact)
            return deepcopy(fact)

    def confirm_absent(self, child_order_id: str) -> None:
        """Record that an undecided send never reached the broker (negative reconciliation)."""
        with self._lock:
            order = self._send_order(child_order_id)
            if order.status != "SEND_REQUESTED" or order.native_order_id is not None or order.traded_qty:
                raise FakeBrokerError("Only an undecided send without native id can be marked absent")
            order.status = "ABSENT"
            self._record("ORDER_ABSENT_CONFIRMED", child_order_id=child_order_id)

    def report_order(self, child_order_id: str, status: str, filled_qty: int) -> dict[str, object]:
        """Queue a native order status independently from trade detail."""
        with self._lock:
            order = self._accepted_order(child_order_id)
            fact = self._queue_order_fact(order, status, filled_qty)
            self._record("ORDER_FACT_CREATED", child_order_id=child_order_id,
                         native_order_id=order.native_order_id, fact=fact)
            return deepcopy(fact)

    def report_trade(self, child_order_id: str, trade_qty: int, price: str | int | Decimal,
                     *, native_trade_id: str | None = None,
                     fill_day: str | None = None) -> dict[str, object]:
        """Queue one unique trade fact and update broker position from that fill."""
        with self._lock:
            order = self._accepted_order(child_order_id)
            qty = self._quantity(trade_qty, positive=True)
            if order.traded_qty + qty > int(order.request["quantity"]):
                raise FakeBrokerError("Trade quantity exceeds the original order")
            next_total = order.traded_qty + qty
            if order.status in {"CANCELLED", "FILLED", "REJECTED"} and next_total > order.reported_filled_qty:
                raise FakeBrokerError("Terminal order needs a matching cumulative update before a late trade")
            if order.status not in {"ALIVE", "CANCELLED", "FILLED"}:
                raise FakeBrokerError("Trade requires an accepted, non-rejected order")
            if fill_day is not None and fill_day != self.trading_day:
                raise FakeBrokerError("Trade fill_day must match current broker trading_day")
            trade_id = native_trade_id or f"fake-native-trade-{self._next_trade_id:06d}"
            if (not isinstance(trade_id, str) or not trade_id or len(trade_id) > 512
                    or not trade_id.isprintable()):
                raise FakeBrokerError("Native trade id must be nonempty, printable and bounded")
            self._next_trade_id += 1
            if trade_id in self._trades:
                raise FakeBrokerError("Native trade id must be unique")
            price_text = self._price(price)
            self._book_position(order, qty)
            fact = self._base_fact(order) | {
                "kind": "TRADE", "native_trade_id": trade_id,
                "quantity": qty, "price": price_text, "fill_day": self.trading_day,
            }
            order.traded_qty = next_total
            self._trades[trade_id] = deepcopy(fact)
            self._enqueue_fact(fact)
            self._record("TRADE_FACT_CREATED", child_order_id=child_order_id,
                         native_order_id=order.native_order_id, fact=fact,
                         positions=self._position_snapshot(str(order.request["contract_id"])))
            return deepcopy(fact)

    def fill(self, child_order_id: str, trade_qty: int, price: str | int | Decimal,
             *, native_trade_id: str | None = None) -> tuple[dict[str, object], dict[str, object]]:
        """Convenience transition: cumulative order update followed by one trade."""
        with self._lock:
            order = self._accepted_order(child_order_id)
            if order.status != "ALIVE":
                raise FakeBrokerError("Use late_fill for a cancelled order")
            qty = self._quantity(trade_qty, positive=True)
            total = order.traded_qty + qty
            if total > int(order.request["quantity"]):
                raise FakeBrokerError("Trade quantity exceeds the original order")
            contract_pos = self._positions_by_contract[str(order.request["contract_id"])]
            before = dict(contract_pos)
            self._book_position(order, qty)
            contract_pos.clear()
            contract_pos.update(before)
            order_fact = self._queue_order_fact(
                order, "FILLED" if total == int(order.request["quantity"]) else "ALIVE",
                max(order.reported_filled_qty, total))
            trade_fact = self.report_trade(
                child_order_id, qty, price, native_trade_id=native_trade_id)
            self._record("ORDER_FILLED_OR_PARTIALLY_FILLED", child_order_id=child_order_id,
                         order_fact=order_fact, trade_fact=trade_fact)
            return deepcopy(order_fact), deepcopy(trade_fact)

    def confirm_cancel(self, child_order_id: str) -> dict[str, object]:
        """Confirm a previously observed cancellation request with terminal facts."""
        with self._lock:
            order = self._accepted_order(child_order_id)
            if not order.cancel_effect_ids:
                raise FakeBrokerError("No outbound cancellation request was observed")
            if order.status != "ALIVE":
                raise FakeBrokerError("Only an ALIVE order can receive a cancel confirmation")
            fact = self._queue_order_fact(order, "CANCELLED", order.reported_filled_qty)
            self._record("CANCEL_CONFIRMED", child_order_id=child_order_id,
                         native_order_id=order.native_order_id, fact=fact)
            return deepcopy(fact)

    def late_fill(self, child_order_id: str, trade_qty: int, price: str | int | Decimal,
                  *, native_trade_id: str | None = None) -> tuple[dict[str, object], dict[str, object]]:
        """Model a trade arriving after cancellation, with its cumulative correction."""
        with self._lock:
            order = self._accepted_order(child_order_id)
            if order.status != "CANCELLED":
                raise FakeBrokerError("Late fill requires a broker-confirmed CANCELLED order")
            qty = self._quantity(trade_qty, positive=True)
            total = order.traded_qty + qty
            if total > int(order.request["quantity"]):
                raise FakeBrokerError("Late trade quantity exceeds the original order")
            contract_pos = self._positions_by_contract[str(order.request["contract_id"])]
            before = dict(contract_pos)
            self._book_position(order, qty)
            contract_pos.clear()
            contract_pos.update(before)
            order_fact = self._queue_order_fact(order, "CANCELLED", max(order.reported_filled_qty, total))
            trade_fact = self.report_trade(
                child_order_id, qty, price, native_trade_id=native_trade_id)
            self._record("LATE_TRADE_AFTER_CANCEL", child_order_id=child_order_id,
                         order_fact=order_fact, trade_fact=trade_fact)
            return deepcopy(order_fact), deepcopy(trade_fact)

    def replay_trade_fact(self, native_trade_id: str) -> dict[str, object]:
        """Re-emit an existing fact without changing broker positions."""
        with self._lock:
            fact = self._trades.get(native_trade_id)
            if fact is None:
                raise FakeBrokerError("Cannot replay an unknown native trade")
            self._enqueue_fact(fact)
            self._record("TRADE_FACT_REDELIVERED", native_trade_id=native_trade_id,
                         fact=fact, positions=self._position_snapshot())
            return deepcopy(fact)

    def prepare_frame(self, *, wall_time: str, monotonic_ms: int,
                      last: str | int | Decimal = "1060",
                      bid1: str | int | Decimal | None = None,
                      ask1: str | int | Decimal | None = None,
                      candle_id: str | None = None, complete: bool = True,
                      synchronized: bool | None = None,
                      session_open: str | None = None,
                      session_close: str | None = None,
                      market_session_active: bool | None = None,
                      market_permissions: dict[str, dict] | None = None,
                      include_ticks: bool = True,
                      include_external_orders: bool = False) -> dict[str, object]:
        """Prepare one explicit-time Owner frame; acknowledge it after APPLIED."""
        with self._lock:
            if self._inflight is not None:
                raise FakeBrokerError("A broker frame is already prepared; deliver or resolve it first")
            stamp = self._utc(wall_time)
            if type(monotonic_ms) is not int or monotonic_ms < 0 or monotonic_ms <= self._last_monotonic_ms:
                raise FakeBrokerError("Scenario monotonic time must move forward explicitly")
            if type(complete) is not bool:
                raise FakeBrokerError("Frame completeness must be explicit")
            if synchronized is None:
                synchronized = complete
            if type(synchronized) is not bool or synchronized and not complete:
                raise FakeBrokerError("An incomplete frame cannot claim synchronization")
            if candle_id is not None and not isinstance(candle_id, str):
                raise FakeBrokerError("Candle id must be a string or None")

            last_text = self._price(last)
            bid_text = last_text if bid1 is None else self._price(bid1)
            ask_text = last_text if ask1 is None else self._price(ask1)
            position = self._position_snapshot(self.contract)
            positions_by_contract = {code: self._position_snapshot(code) for code in self.contracts}
            facts = deepcopy(self._pending_facts) if complete else []
            active_children = [child for child, order in self._orders.items()
                               if order.status == "ALIVE" and order.native_order_id is not None]
            sequence = self._sequence + 1
            frame_id = f"fake-broker-round-{sequence}"
            alive_external = [
                {
                    "native_order_id": ext["native_order_id"],
                    "contract_id": ext["contract_id"],
                    "direction": ext["direction"],
                    "native_offset": ext["native_offset"],
                    "volume_left": ext["volume_left"],
                    "limit_price": ext["limit_price"],
                }
                for ext in self._external_orders.values()
                if ext.get("status") == "ALIVE" and int(ext.get("volume_left") or 0) > 0
            ] if include_external_orders else []
            ext_contracts = {item["contract_id"] for item in alive_external}
            open_ts = session_open or f"{self.trading_day}T01:00:00Z"
            close_ts = session_close or f"{self.trading_day}T02:15:00Z"
            tick_list = [{
                "native_time": stamp, "candle_id": candle_id, "last": last_text,
                "day_low": "1020", "day_high": "1088", "bid1": bid_text,
                "ask1": ask_text, "tick_size": "1", "lower_limit": "900",
                "upper_limit": "1200",
            }] if include_ticks else []
            market_rows = []
            for code in self.contracts:
                row = {
                    "contract_id": code,
                    "ticks": list(tick_list),
                    "opening_session": True,
                    "session_open": open_ts,
                    "session_close": close_ts,
                    "long_qty": positions_by_contract[code]["long_qty"],
                    "short_qty": positions_by_contract[code]["short_qty"],
                    "available": "100000", "margin_per_lot": "1000",
                    "external_orders": code in ext_contracts,
                }
                if market_session_active is not None:
                    row["market_session_active"] = bool(market_session_active)
                if market_permissions and code in market_permissions:
                    row["market_permission"] = deepcopy(market_permissions[code])
                if include_external_orders:
                    row["standalone_external_model"] = True
                    row["external_active_orders"] = code in ext_contracts
                row.setdefault("position_known", True)
                market_rows.append(row)
            frame = {
                "id": frame_id,
                "sequence": sequence,
                "session_id": self.session_id,
                "wall_time": stamp,
                "monotonic_ms": monotonic_ms,
                "complete": complete,
                "synchronized": synchronized,
                "sync_orders": active_children,
                "market": market_rows,
                "native": facts,
            }
            if include_external_orders:
                frame["non_strategy_orders"] = alive_external
            self._sequence = sequence
            self._last_monotonic_ms = monotonic_ms
            self._inflight = deepcopy(frame)
            self._inflight_fact_count = len(facts)
            self._delivery_cursor = None
            self._delivery_started = False
            self._record("BROKER_FRAME_PREPARED", frame_id=frame_id,
                         sequence=sequence, native_fact_count=len(facts),
                         complete=complete, synchronized=synchronized,
                         positions=position, positions_by_contract=positions_by_contract)
            return deepcopy(frame)

    def deliver_frame(self, owner_process, **frame_inputs) -> dict[str, object]:
        """Submit one prepared frame and acknowledge it only after Owner APPLIED."""
        with self._lock:
            if self._inflight is None:
                if not frame_inputs:
                    raise FakeBrokerError("Frame inputs are required for a new delivery")
                frame = self.prepare_frame(**frame_inputs)
                self._delivery_cursor = owner_process.event_cursor
            else:
                if frame_inputs:
                    raise FakeBrokerError("Resume the prepared delivery without changing its frame")
                frame = deepcopy(self._inflight)
                if self._delivery_cursor is None:
                    self._delivery_cursor = owner_process.event_cursor
            cursor = self._delivery_cursor
            should_send = not self._delivery_started
            self._delivery_started = True

        if should_send:
            owner_process.send_fact_frame(frame)
        for event in owner_process.events[cursor:]:
            if (event.get("event_type") == "FACT_FRAME_REJECTED" and
                    event.get("frame_id") == frame["id"]):
                raise FakeBrokerError(f"Owner rejected broker frame: {event.get('reason_code')}")
        applied = owner_process.wait_for_frame_applied(
            frame["id"], after=cursor)
        self.acknowledge_frame(frame["id"])
        return applied

    def acknowledge_frame(self, frame_id: str) -> None:
        """Commit the fact prefix only after the Owner reports this frame applied."""
        with self._lock:
            if self._inflight is None or self._inflight.get("id") != frame_id:
                raise FakeBrokerError("Applied frame identity differs from the prepared broker frame")
            del self._pending_facts[:self._inflight_fact_count]
            self._record("BROKER_FRAME_APPLIED", frame_id=frame_id,
                         sequence=self._inflight["sequence"],
                         consumed_fact_count=self._inflight_fact_count)
            self._inflight = None
            self._inflight_fact_count = 0
            self._delivery_cursor = None
            self._delivery_started = False

    def _send_order(self, child_order_id: str) -> FakeBrokerOrder:
        order = self._orders.get(child_order_id)
        if order is None:
            raise FakeBrokerError("No matching outbound send was observed")
        return order

    def _accepted_order(self, child_order_id: str) -> FakeBrokerOrder:
        order = self._send_order(child_order_id)
        if order.native_order_id is None or order.status == "SEND_REQUESTED":
            raise FakeBrokerError("Broker has not explicitly accepted or rejected this send")
        return order

    def _bind_native_id(self, child_order_id: str, order: FakeBrokerOrder, native_order_id: str) -> None:
        if (not isinstance(native_order_id, str) or not native_order_id or
                len(native_order_id) > 512 or not native_order_id.isprintable()):
            raise FakeBrokerError("Native order id must be nonempty")
        prior = self._native_orders.get(native_order_id)
        if prior is not None and prior != child_order_id:
            raise FakeBrokerError("Native order id is already bound to another child")
        order.native_order_id = native_order_id
        self._native_orders[native_order_id] = child_order_id

    def _queue_order_fact(self, order: FakeBrokerOrder, status: str,
                          filled_qty: int, *, allow_accept: bool = False,
                          native_message: str | None = None,
                          rejection_category: str | None = None,
                          rejection_detail: str | None = None) -> dict[str, object]:
        if order.native_order_id is None:
            raise FakeBrokerError("Native order status requires an assigned native id")
        if status not in {"ALIVE", "FILLED", "CANCELLED", "REJECTED"}:
            raise FakeBrokerError("Unsupported fake native order status")
        filled = self._quantity(filled_qty)
        original = int(order.request["quantity"])
        if (filled > original or filled < order.traded_qty or
                filled < order.reported_filled_qty):
            raise FakeBrokerError("Cumulative order fill contradicts trade facts")
        if status == "FILLED" and filled != original:
            raise FakeBrokerError("FILLED status requires the full original quantity")
        if status == "REJECTED" and filled:
            raise FakeBrokerError("REJECTED status cannot report fills")
        if status == "ALIVE" and filled == original:
            raise FakeBrokerError("A fully filled order cannot remain ALIVE")
        current = order.status
        if current == "SEND_REQUESTED":
            if status == "ALIVE" and not allow_accept:
                raise FakeBrokerError("Use accept_order to report initial acceptance")
        elif current in {"CANCELLED", "FILLED", "REJECTED"}:
            if status != current:
                raise FakeBrokerError("Terminal broker status cannot change")
            if current != "CANCELLED" and filled != order.reported_filled_qty:
                raise FakeBrokerError("Only CANCELLED may receive a cumulative late-fill correction")
            if filled < order.reported_filled_qty:
                raise FakeBrokerError("Terminal cumulative fill cannot move backward")
        elif status == "REJECTED" and order.traded_qty:
            raise FakeBrokerError("A traded order cannot be rejected")

        order.status = status
        order.reported_filled_qty = filled
        fact = self._base_fact(order) | {"kind": "ORDER", "status": status, "filled_qty": filled}
        if native_message is not None:
            fact["native_message"] = native_message
        if rejection_category is not None:
            fact["rejection_category"] = rejection_category
        if rejection_detail is not None:
            fact["rejection_detail"] = rejection_detail
        self._enqueue_fact(fact)
        return fact

    def _base_fact(self, order: FakeBrokerOrder) -> dict[str, object]:
        if order.native_order_id is None:
            raise FakeBrokerError("Native fact requires a broker order identity")
        request = order.request
        return {
            "account_key": self.account_key,
            "provider": self.provider,
            "contract_id": str(request["contract_id"]),
            "direction": request["direction"],
            "native_offset": request["native_offset"],
            "child_order_id": request["child_order_id"],
            "native_order_id": order.native_order_id,
            "trading_day": self.trading_day,
        }

    def _book_position(self, order: FakeBrokerOrder, qty: int) -> None:
        request = order.request
        contract_pos = self._positions_by_contract[str(request["contract_id"])]
        offset = request["native_offset"]
        direction = request["direction"]
        if offset == "OPEN":
            side = "long" if direction == "BUY" else "short"
            contract_pos[f"{side}_today"] += qty
            return
        side = "short" if direction == "BUY" else "long"
        if offset == "CLOSETODAY":
            key = f"{side}_today"
            if contract_pos[key] < qty:
                raise FakeBrokerError("Close fill exceeds same-day broker position")
            contract_pos[key] -= qty
            return
        if offset == "CLOSEYESTERDAY" or (
                offset == "CLOSE" and str(request["contract_id"]).split(".")[0] in {"SHFE", "INE"}):
            key = f"{side}_historical"
            if contract_pos[key] < qty:
                raise FakeBrokerError("Close fill exceeds historical broker position")
            contract_pos[key] -= qty
            return
        today_key, historical_key = f"{side}_today", f"{side}_historical"
        available = contract_pos[today_key] + contract_pos[historical_key]
        if available < qty:
            raise FakeBrokerError("Close fill exceeds broker position")
        from_today = min(qty, contract_pos[today_key])
        contract_pos[today_key] -= from_today
        contract_pos[historical_key] -= qty - from_today

    def _position_snapshot(self, contract_id: str | None = None) -> dict[str, int]:
        code = contract_id or self.contract
        values = dict(self._positions_by_contract[code])
        values["long_qty"] = values["long_today"] + values["long_historical"]
        values["short_qty"] = values["short_today"] + values["short_historical"]
        return values

    @staticmethod
    def _quantity(value: object, *, positive: bool = False) -> int:
        try:
            return quantity(value, positive=positive)
        except TraderError as error:
            raise FakeBrokerError("Invalid fake broker quantity") from error

    @staticmethod
    def _price(value: str | int | Decimal) -> str:
        if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
            raise FakeBrokerError("Fake broker prices must be exact decimal values")
        try:
            parsed = Decimal(str(value))
            result = decimal_text(parsed)
            decimal_value(result, positive=True)
        except (InvalidOperation, TraderError) as error:
            raise FakeBrokerError("Fake broker price is not a positive canonical decimal") from error
        return result

    @staticmethod
    def _utc(value: str) -> str:
        if not isinstance(value, str):
            raise FakeBrokerError("Scenario wall time must be explicit ISO UTC text")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as error:
            raise FakeBrokerError("Scenario wall time must be valid ISO UTC text") from error
        if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
            raise FakeBrokerError("Scenario wall time must carry a UTC offset")
        return parsed.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _record(self, event_type: str, **fields) -> None:
        self._trace_seq += 1
        event = {"run_id": self.run_id, "source": "QA_FAKE_BROKER",
                 "broker_event_seq": self._trace_seq, "event_type": event_type, **fields}
        self._events.append(deepcopy(event))
        if self._trace_path is not None:
            self._trace_path.parent.mkdir(parents=True, exist_ok=True)
            with self._trace_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False, separators=(",", ":"),
                                        default=str, allow_nan=False) + "\n")
