"""Minimal native timestamp and integer fact helpers for Standalone Runtime."""

from __future__ import annotations

from datetime import datetime
import math

from online_trader.errors import TraderError


def utc(moment: datetime) -> str:
    return moment.isoformat(timespec='microseconds').replace('+00:00', 'Z')


def native_integer(value: object, *, minimum: int = 0) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value != int(value)
        or value < minimum
    ):
        raise TraderError('E_FACT_BARRIER', 'Native integer fact is missing or invalid')
    return int(value)
