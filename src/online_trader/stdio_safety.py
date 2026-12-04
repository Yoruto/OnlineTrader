"""Keep background/windowed processes alive when their inherited stdout/stderr handles are missing or broken.

A GUI process started with ``pythonw`` (or whose launcher exited and closed the redirect pipe) can hold a
standard stream that raises ``OSError``/``ValueError`` on write. Third-party imports such as ``tqsdk`` print a
disclaimer to stderr at import time, so a dead handle turned a harmless banner into a failed contract-catalog
read. Standard streams are a best-effort diagnostics channel, never trading state, so output to a dead stream
is dropped instead of raised. The first drop is recorded in ``ResilientStream.failure_type``.
"""

from __future__ import annotations

import os
import sys
from typing import TextIO


class ResilientStream:
    """Proxy that turns write/flush failures on a dead stream into a one-way, recorded no-op."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self.failure_type: str | None = None

    def write(self, text: str) -> int:
        if self.failure_type is not None:
            return len(text)
        try:
            return self._stream.write(text)
        except (OSError, ValueError) as error:
            self.failure_type = type(error).__name__
            return len(text)

    def flush(self) -> None:
        if self.failure_type is not None:
            return
        try:
            self._stream.flush()
        except (OSError, ValueError) as error:
            self.failure_type = type(error).__name__

    def __getattr__(self, name: str) -> object:
        return getattr(self._stream, name)


def _open_null_stream() -> TextIO:
    return open(os.devnull, 'w', encoding='utf-8')  # noqa: SIM115 - lives for the whole process


def install_resilient_stdio() -> None:
    """Replace missing standard streams with a null stream and guard live ones; safe to call repeatedly."""
    for name in ('stdout', 'stderr'):
        stream = getattr(sys, name)
        if isinstance(stream, ResilientStream):
            continue
        setattr(sys, name, ResilientStream(_open_null_stream() if stream is None else stream))
