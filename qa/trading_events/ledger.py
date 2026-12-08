"""Independent reference AccountLedger & TradingEventTimeline loader for QA (Layer B).

Derives expected margin, commission, average cost, realized PnL, floating PnL, and
available funds solely from account profile rules, broker trade/order facts, and
Layer-1 market prices — never from Runtime internal state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from online_trader.domain.values import decimal_text


@dataclass
class ContractSpecInfo:
    symbol: str
    exchange_id: str
    volume_multiple: Decimal
    margin_rate: Decimal
    open_commission_rate: Decimal
    close_commission_rate: Decimal
    close_today_commission_rate: Decimal
    per_lot_commission: Decimal = Decimal("0")


@dataclass
class SidePositionCost:
    qty: int = 0
    total_cost_value: Decimal = Decimal("0")  # sum(price * qty * mult)

    @property
    def avg_price(self) -> Decimal | None:
        return None


class IndependentAccountLedger:
    """Independent futures account ledger computing margin, fees, avg cost, and PnL."""

    def __init__(
        self,
        *,
        initial_balance: Decimal,
        contract_specs: dict[str, ContractSpecInfo],
    ) -> None:
        self.initial_balance = initial_balance
        self.contract_specs = dict(contract_specs)
        self.realized_pnl = Decimal("0")
        self.total_commission = Decimal("0")
        self.seen_trade_ids: set[str] = set()
        # (symbol, "LONG" | "SHORT") -> {"today": int, "his": int, "cost_notional": Decimal}
        self._buckets: dict[tuple[str, str], dict[str, Any]] = {}
        self.trade_records: list[dict[str, Any]] = []

    def seed_position(
        self,
        symbol: str,
        *,
        side: str,
        today_qty: int = 0,
        historical_qty: int = 0,
        avg_price: Decimal,
    ) -> None:
        spec = self.contract_specs[symbol]
        qty = today_qty + historical_qty
        if qty <= 0:
            return
        self._buckets[(symbol, side)] = {
            "today": today_qty,
            "his": historical_qty,
            "cost_notional": avg_price * Decimal(qty) * spec.volume_multiple,
        }

    def roll_trading_day(self) -> None:
        for b in self._buckets.values():
            b["his"] += b["today"]
            b["today"] = 0

    def apply_trade(
        self,
        *,
        trade_id: str,
        symbol: str,
        direction: str,
        native_offset: str,
        quantity: int,
        price: Decimal,
        trading_day: str,
    ) -> dict[str, Any]:
        """Idempotently record a trade fact and return its financial impact."""
        if trade_id in self.seen_trade_ids:
            return {"duplicate": True, "trade_id": trade_id}
        self.seen_trade_ids.add(trade_id)

        spec = self.contract_specs[symbol]
        qty_d = Decimal(quantity)
        mult = spec.volume_multiple
        notional = price * qty_d * mult

        if native_offset == "OPEN":
            side = "LONG" if direction == "BUY" else "SHORT"
            b = self._buckets.setdefault((symbol, side), {"today": 0, "his": 0, "cost_notional": Decimal("0")})
            b["today"] += quantity
            b["cost_notional"] += notional
            fee = (notional * spec.open_commission_rate) + (spec.per_lot_commission * qty_d)
            pnl = Decimal("0")
        else:
            side = "SHORT" if direction == "BUY" else "LONG"
            b = self._buckets.setdefault((symbol, side), {"today": 0, "his": 0, "cost_notional": Decimal("0")})
            total_held = int(b["today"]) + int(b["his"])
            if total_held > 0 and quantity >= total_held:
                close_cost_notional = b["cost_notional"]
            elif total_held > 0:
                close_cost_notional = (b["cost_notional"] * qty_d) / Decimal(total_held)
            else:
                close_cost_notional = price * qty_d * mult

            # Determine today vs historical consumption & fee rate
            if native_offset == "CLOSETODAY":
                close_today_qty = min(quantity, int(b["today"]))
                close_his_qty = quantity - close_today_qty
            elif native_offset == "CLOSEYESTERDAY" or (
                native_offset == "CLOSE" and spec.exchange_id in {"SHFE", "INE"}
            ):
                close_his_qty = min(quantity, int(b["his"]))
                close_today_qty = quantity - close_his_qty
            else:
                close_today_qty = min(quantity, int(b["today"]))
                close_his_qty = quantity - close_today_qty

            b["today"] = max(0, int(b["today"]) - close_today_qty)
            b["his"] = max(0, int(b["his"]) - close_his_qty)
            b["cost_notional"] = max(Decimal("0"), b["cost_notional"] - close_cost_notional)

            if side == "LONG":
                pnl = (notional - close_cost_notional).quantize(Decimal("0.01"))
            else:
                pnl = (close_cost_notional - notional).quantize(Decimal("0.01"))

            today_notional = price * Decimal(close_today_qty) * mult
            his_notional = price * Decimal(close_his_qty) * mult
            fee = (
                today_notional * spec.close_today_commission_rate
                + his_notional * spec.close_commission_rate
                + spec.per_lot_commission * qty_d
            )

        self.realized_pnl += pnl
        self.total_commission += fee
        rec = {
            "duplicate": False,
            "trade_id": trade_id,
            "symbol": symbol,
            "direction": direction,
            "native_offset": native_offset,
            "quantity": quantity,
            "price": decimal_text(price),
            "trading_day": trading_day,
            "realized_pnl": decimal_text(pnl),
            "commission": decimal_text(fee),
        }
        self.trade_records.append(rec)
        return rec

    def snapshot(
        self,
        *,
        mark_prices: dict[str, Decimal],
        alive_open_orders: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Compute full account snapshot (margin, frozen_margin, floating_pnl, balance, available)."""
        margin = Decimal("0")
        floating_pnl = Decimal("0")
        avg_cost_by_pos: dict[str, str] = {}

        for (sym, side), b in sorted(self._buckets.items()):
            qty = int(b["today"]) + int(b["his"])
            if qty <= 0:
                continue
            spec = self.contract_specs[sym]
            mult = spec.volume_multiple
            avg_px = b["cost_notional"] / (Decimal(qty) * mult)
            avg_cost_by_pos[f"{sym}:{side}"] = decimal_text(avg_px)
            mark = mark_prices.get(sym, avg_px)
            margin += mark * Decimal(qty) * mult * spec.margin_rate
            if side == "LONG":
                floating_pnl += (mark - avg_px) * Decimal(qty) * mult
            else:
                floating_pnl += (avg_px - mark) * Decimal(qty) * mult

        frozen_margin = Decimal("0")
        for ord_item in alive_open_orders or ():
            if ord_item.get("native_offset") != "OPEN":
                continue
            sym = str(ord_item["contract_id"])
            rem = int(ord_item.get("remaining_qty", 0))
            if rem <= 0 or sym not in self.contract_specs:
                continue
            spec = self.contract_specs[sym]
            px = Decimal(str(ord_item["limit_price"]))
            frozen_margin += px * Decimal(rem) * spec.volume_multiple * spec.margin_rate

        balance = self.initial_balance + self.realized_pnl - self.total_commission
        dynamic_equity = balance + floating_pnl
        available = dynamic_equity - margin - frozen_margin
        risk_ratio = ((margin + frozen_margin) / dynamic_equity) if dynamic_equity > 0 else Decimal("1")
        return {
            "initial_balance": decimal_text(self.initial_balance),
            "balance": decimal_text(balance),
            "dynamic_equity": decimal_text(dynamic_equity),
            "realized_pnl": decimal_text(self.realized_pnl),
            "floating_pnl": decimal_text(floating_pnl),
            "total_commission": decimal_text(self.total_commission),
            "margin": decimal_text(margin),
            "frozen_margin": decimal_text(frozen_margin),
            "available": decimal_text(available),
            "risk_ratio": decimal_text(risk_ratio.quantize(Decimal("0.0001"))),
            "avg_cost_by_position": avg_cost_by_pos,
        }


def load_account_profile(path: Path) -> tuple[Decimal, dict[str, ContractSpecInfo], dict[str, Any]]:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    initial_balance = Decimal(str(doc["initial_balance"]))
    specs: dict[str, ContractSpecInfo] = {}
    for sym, raw in (doc.get("contracts") or {}).items():
        specs[sym] = ContractSpecInfo(
            symbol=sym,
            exchange_id=str(raw["exchange_id"]),
            volume_multiple=Decimal(str(raw["volume_multiple"])),
            margin_rate=Decimal(str(raw["margin_rate"])),
            open_commission_rate=Decimal(str(raw["open_commission_rate"])),
            close_commission_rate=Decimal(str(raw["close_commission_rate"])),
            close_today_commission_rate=Decimal(str(raw["close_today_commission_rate"])),
            per_lot_commission=Decimal(str(raw.get("per_lot_commission", "0"))),
        )
    return initial_balance, specs, doc
