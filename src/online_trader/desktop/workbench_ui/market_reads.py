"""Own one Workbench market-data read and deliver its result on the GUI thread."""

from collections.abc import Callable, Sequence
from typing import Literal

from PySide6.QtCore import QObject, QThread, Signal, Slot

from online_trader.accounts import AccountStore
from online_trader.configuration.dsv import DsvProfile
from online_trader.errors import TraderError


class QuoteReferenceWorker(QThread):
    received = Signal(object)
    failed = Signal(str)

    def __init__(self, store, account_id, codes, parent, *, catalog=False, offset_query=None):
        super().__init__(parent)
        self.store, self.account_id, self.codes = store, account_id, codes
        self.catalog = catalog
        self.offset_query = offset_query
        self.last_error_type: str | None = None
        self.last_error_detail: str | None = None

    def run(self):
        from online_trader.runtime.startup_metadata import read_contract_catalog, read_startup_metadata

        try:
            if self.offset_query is not None:
                from online_trader.runtime.startup_environment import fetch_offset_inputs

                result = fetch_offset_inputs(self.store, self.account_id, *self.offset_query)
            elif self.catalog:
                result = read_contract_catalog(self.store, self.account_id)
            else:
                result = read_startup_metadata(self.store, self.account_id, self.codes, quote_preview=True)
        except (TraderError, OSError, ValueError) as error:
            self.last_error_type = getattr(error, 'cause_type', None) or type(error).__name__
            self.last_error_detail = getattr(error, 'cause_detail', None) or f'{type(error).__name__}: {error}'
            if not self.isInterruptionRequested():
                self.failed.emit(getattr(error, 'code', 'E_STARTUP_METADATA'))
        else:
            if not self.isInterruptionRequested():
                self.received.emit(result)

ReadKind = Literal['reference', 'catalog', 'offset']
OffsetQuery = tuple[DsvProfile, str, str]


class MarketReads(QObject):
    def __init__(
        self,
        parent: QObject,
        *,
        current_account_id: Callable[[], str | None],
        is_closing: Callable[[], bool],
        on_busy: Callable[[bool], None],
        on_result: Callable[[ReadKind, object], None],
        on_error: Callable[[ReadKind, str], None],
        on_finished: Callable[[], None],
    ) -> None:
        super().__init__(parent)
        self._current_account_id = current_account_id
        self._is_closing = is_closing
        self._on_busy = on_busy
        self._on_result = on_result
        self._on_error = on_error
        self._on_finished = on_finished
        self._worker: QuoteReferenceWorker | None = None
        self._kind: ReadKind = 'reference'
        self._accept_result = False
        self.last_error_type: str | None = None
        self.last_error_detail: str | None = None

    @property
    def worker(self) -> QuoteReferenceWorker | None:
        """Compatibility handle for desktop tools observing an existing read."""
        return self._worker

    @property
    def busy(self) -> bool:
        return self._worker is not None

    @property
    def active_kind(self) -> ReadKind | None:
        """Kind of the in-flight read, or None when idle."""
        return self._kind if self._worker is not None else None

    def start(
        self,
        *,
        store: AccountStore,
        account_id: str,
        codes: Sequence[str] = (),
        catalog: bool = False,
        offset_query: OffsetQuery | None = None,
    ) -> None:
        if self._worker is not None or self._is_closing():
            raise TraderError('E_BUSY', '当前行情读取尚未结束')
        self._kind = 'offset' if offset_query is not None else 'catalog' if catalog else 'reference'
        self.last_error_type = None
        self.last_error_detail = None
        worker = QuoteReferenceWorker(store, account_id, codes, self, catalog=catalog, offset_query=offset_query)
        self._worker = worker
        self._accept_result = True
        self._on_busy(True)
        worker.received.connect(self._received)
        worker.failed.connect(self._failed)
        worker.finished.connect(self._finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def cancel(self) -> bool:
        self._accept_result = False
        worker = self._worker
        if worker is None or not worker.isRunning():
            return False
        worker.requestInterruption()
        return True

    def cancel_for_account_reset(self) -> bool:
        was_offset_read = self.busy and self._kind == 'offset'
        self.cancel()
        return was_offset_read

    def _can_deliver(self) -> bool:
        worker = self._worker
        return (
            worker is not None
            and self._accept_result
            and not self._is_closing()
            and worker.account_id == self._current_account_id()
        )

    @Slot(object)
    def _received(self, result: object) -> None:
        if self._can_deliver():
            self._on_result(self._kind, result)

    @Slot(str)
    def _failed(self, code: str) -> None:
        if self._can_deliver():
            worker = self._worker
            self.last_error_type = getattr(worker, 'last_error_type', None)
            self.last_error_detail = getattr(worker, 'last_error_detail', None)
            self._on_error(self._kind, code)

    @Slot()
    def _finished(self) -> None:
        self._worker = None
        self._accept_result = False
        self._on_busy(False)
        self._on_finished()
