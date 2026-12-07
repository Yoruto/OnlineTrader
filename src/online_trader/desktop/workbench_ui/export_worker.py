"""Bounded asynchronous file-export worker for Workbench UI panels."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QCoreApplication, QObject, QThread, Signal

from online_trader.errors import TraderError

_DETACHED_EXPORT_WORKERS: set[ExportTaskWorker] = set()


class ExportTaskWorker(QThread):
    """Execute one pure-Python export callable on a background QThread."""

    succeeded = Signal(object)
    failed = Signal(str, str)

    def __init__(self, task: Callable[[], object], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._task = task

    def run(self) -> None:
        try:
            result = self._task()
        except TraderError as error:
            self.failed.emit(error.code, str(error))
        except OSError as error:
            self.failed.emit('E_EXPORT_IO', str(error))
        except Exception as error:
            self.failed.emit('E_EXPORT_FAILED', str(error))
        else:
            self.succeeded.emit(result)


class AsyncExportManager(QObject):
    """Single-slot background export coordinator with bounded lifetime."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._worker: ExportTaskWorker | None = None
        self._closing = False

    def is_busy(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def submit(
        self,
        task: Callable[[], object],
        *,
        on_success: Callable[[object], None],
        on_error: Callable[[str, str], None],
        on_busy: Callable[[], None] | None = None,
    ) -> bool:
        if self._closing:
            return False
        if self.is_busy():
            if on_busy is not None:
                on_busy()
            return False
        worker = ExportTaskWorker(task, self)
        self._worker = worker

        def _handle_success(result: object) -> None:
            if not self._closing:
                on_success(result)

        def _handle_error(code: str, message: str) -> None:
            if not self._closing:
                on_error(code, message)

        def _cleanup() -> None:
            if self._worker is worker:
                self._worker = None
            worker.deleteLater()

        worker.succeeded.connect(_handle_success)
        worker.failed.connect(_handle_error)
        worker.finished.connect(_cleanup)
        worker.start()
        return True

    def wait_for_idle(self, timeout_ms: int = 5000) -> bool:
        worker = self._worker
        if worker is not None and worker.isRunning():
            if not worker.wait(timeout_ms):
                return False
        app = QCoreApplication.instance()
        if app is not None:
            app.processEvents()
            app.processEvents()
        return True

    def stop(self, timeout_ms: int = 3000) -> None:
        self._closing = True
        worker = self._worker
        self._worker = None
        if worker is None or not worker.isRunning():
            return
        if worker.wait(timeout_ms):
            return
        # Detach from parent so Qt never destroys a still-running QThread on window close.
        worker.setParent(None)
        _DETACHED_EXPORT_WORKERS.add(worker)

        def _release_detached(target: ExportTaskWorker = worker) -> None:
            _DETACHED_EXPORT_WORKERS.discard(target)
            target.deleteLater()

        worker.finished.connect(_release_detached)
        if not worker.isRunning():
            _release_detached()
