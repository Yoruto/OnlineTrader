"""Bounded JSONL append helper for market latency diagnostics."""

from __future__ import annotations

from pathlib import Path

from online_trader.contracts.codec import canonical_bytes


def append_latency(path: str | Path, row: dict, *, capacity: int = 4 * 1024 * 1024) -> bool:
    """Keep the active and previous diagnostics file within a fixed byte budget."""
    target = Path(path)
    raw = canonical_bytes(row) + b'\n'
    if len(raw) > capacity:
        return False
    if target.exists() and target.stat().st_size + len(raw) > capacity:
        target.replace(target.with_suffix('.previous.jsonl'))
    with target.open('ab') as stream:
        stream.write(raw)
    return True
