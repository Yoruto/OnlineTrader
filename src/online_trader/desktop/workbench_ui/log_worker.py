"""Background Runtime log worker publishing immutable snapshots to the GUI thread."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import threading
import time
from types import MappingProxyType

from PySide6.QtCore import QCoreApplication, QObject, QThread, Signal

from online_trader.desktop.runtime_logs import JsonLogTail
from online_trader.desktop.workbench_ui.run_log_source import (
    RunLogBinding,
    RunLogContext,
    RunLogSource,
    WorkbenchLogLine,
)


@dataclass(frozen=True, slots=True)
class LogSnapshot:
    """Immutable log read result published from RunLogWorker to the GUI thread."""

    identity: tuple[str, str] | None
    binding: RunLogBinding | None
    generation: int
    version: int
    run_directory: Path | None
    comparison_path: Path | None
    strategy_reasons: Mapping[tuple[str, str], frozenset[str]]
    executor_lines: tuple[WorkbenchLogLine, ...]
    comparison_product: tuple[WorkbenchLogLine, ...]
    comparison_dsv: tuple[WorkbenchLogLine, ...]
    full_loaded: bool
    source_available: bool


EMPTY_LOG_SNAPSHOT = LogSnapshot(
    identity=None,
    binding=None,
    generation=0,
    version=0,
    run_directory=None,
    comparison_path=None,
    strategy_reasons=MappingProxyType({}),
    executor_lines=(),
    comparison_product=(),
    comparison_dsv=(),
    full_loaded=False,
    source_available=False,
)

_DETACHED_LOG_WORKERS: set[RunLogWorker] = set()


def freeze_log_context(context: RunLogContext | None) -> RunLogContext | None:
    """Copy only scalar identity and path fields so live mutable view dicts never cross threads."""
    if context is None:
        return None
    minimal_view = None
    if context.view is not None:
        config = context.view.get('configuration') or {}
        run_dir = config.get('run_directory') if isinstance(config, Mapping) else None
        minimal_view = MappingProxyType(
            {
                'account_key': context.view.get('account_key'),
                'kernel_boot_id': context.view.get('kernel_boot_id'),
                'configuration': MappingProxyType({'run_directory': run_dir}),
            }
        )
    return RunLogContext(
        view=minimal_view,
        account_id=context.account_id,
        candidates=tuple(context.candidates),
        account_root=context.account_root,
        paired_root=context.paired_root,
        finished=context.finished,
    )


class RunLogWorker(QThread):
    """Dedicated background worker exclusively owning RunLogSource and JsonLogTail caches."""

    snapshot_ready = Signal(object)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._active_context: RunLogContext | None = None
        self._source = RunLogSource(lambda: self._active_context)
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._idle_cond = threading.Condition(self._lock)
        self._pending_reset_gen: int | None = None
        self._pending_clear: tuple[int, RunLogContext | None] | None = None
        self._pending_refresh: tuple[int, RunLogContext | None, bool, bool] | None = None
        self._in_flight = False
        self._stop_requested = False
        self._version = 0
        self._last_emitted_sig: object | None = None

    def request_refresh(
        self,
        generation: int,
        context: RunLogContext | None,
        *,
        include_full_logs: bool = False,
        force: bool = False,
    ) -> None:
        frozen = freeze_log_context(context)
        with self._lock:
            if self._stop_requested:
                return
            existing = self._pending_refresh
            if existing is not None and existing[0] == generation:
                include_full_logs = include_full_logs or existing[2]
                force = force or existing[3]
            self._pending_refresh = (generation, frozen, include_full_logs, force)
            self._cond.notify_all()

    def request_clear(self, generation: int, context: RunLogContext | None) -> None:
        frozen = freeze_log_context(context)
        with self._lock:
            if self._stop_requested:
                return
            self._pending_clear = (generation, frozen)
            if self._pending_refresh is not None and self._pending_refresh[0] <= generation:
                self._pending_refresh = None
            self._cond.notify_all()

    def request_reset(self, generation: int) -> None:
        with self._lock:
            if self._stop_requested:
                return
            self._pending_reset_gen = generation
            self._pending_clear = None
            self._pending_refresh = None
            self._cond.notify_all()

    def inspect_tail(self, path: Path) -> JsonLogTail:
        return self._source.log_tail(path)

    def flush(self, timeout_ms: int = 3000) -> bool:
        end = time.monotonic() + max(0.0, timeout_ms / 1000.0)
        with self._lock:
            while self.isRunning() and (
                self._in_flight
                or self._pending_reset_gen is not None
                or self._pending_clear is not None
                or self._pending_refresh is not None
            ):
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return False
                self._idle_cond.wait(remaining)
        app = QCoreApplication.instance()
        if app is not None:
            app.processEvents()
            app.processEvents()
        return True

    def stop(self, timeout_ms: int = 2000) -> None:
        with self._lock:
            self._stop_requested = True
            self._pending_reset_gen = None
            self._pending_clear = None
            self._pending_refresh = None
            self._cond.notify_all()
        self.requestInterruption()
        if not self.isRunning() or self.wait(timeout_ms):
            return
        # Detach from parent so Qt never destroys a still-running QThread on window close.
        try:
            self.snapshot_ready.disconnect()
        except (RuntimeError, TypeError):
            pass
        self.setParent(None)
        _DETACHED_LOG_WORKERS.add(self)

        def _release_detached(target: RunLogWorker = self) -> None:
            _DETACHED_LOG_WORKERS.discard(target)
            target.deleteLater()

        self.finished.connect(_release_detached)
        if not self.isRunning():
            _release_detached()

    def _emit_snapshot(
        self,
        *,
        generation: int,
        identity: tuple[str, str] | None,
        binding: RunLogBinding | None,
        run_directory: Path | None,
        comparison_path: Path | None,
        strategy_reasons: Mapping[tuple[str, str], frozenset[str]],
        executor_lines: tuple[WorkbenchLogLine, ...],
        comparison_product: tuple[WorkbenchLogLine, ...],
        comparison_dsv: tuple[WorkbenchLogLine, ...],
        full_loaded: bool,
    ) -> None:
        self._version += 1
        snapshot = LogSnapshot(
            identity=identity,
            binding=binding,
            generation=generation,
            version=self._version,
            run_directory=run_directory,
            comparison_path=comparison_path,
            strategy_reasons=strategy_reasons,
            executor_lines=executor_lines,
            comparison_product=comparison_product,
            comparison_dsv=comparison_dsv,
            full_loaded=full_loaded,
            source_available=run_directory is not None,
        )
        self.snapshot_ready.emit(snapshot)

    def _process_reset(self, generation: int) -> None:
        self._active_context = None
        self._source.reset()
        self._last_emitted_sig = None
        self._emit_snapshot(
            generation=generation,
            identity=None,
            binding=None,
            run_directory=None,
            comparison_path=None,
            strategy_reasons=MappingProxyType({}),
            executor_lines=(),
            comparison_product=(),
            comparison_dsv=(),
            full_loaded=False,
        )

    def _process_clear(self, generation: int, context: RunLogContext | None) -> None:
        self._active_context = context
        run = self._source.latest_run()
        if run is not None:
            for path in self._source.log_paths(run):
                self._source.log_tail(path).clear(path)
        binding = self._source.log_binding
        identity = binding[0] if binding is not None else None
        archive = self._source.log_comparison
        self._last_emitted_sig = None
        self._emit_snapshot(
            generation=generation,
            identity=identity,
            binding=binding,
            run_directory=run,
            comparison_path=archive,
            strategy_reasons=MappingProxyType({}),
            executor_lines=(),
            comparison_product=(),
            comparison_dsv=(),
            full_loaded=True,
        )

    def _process_refresh(
        self,
        generation: int,
        context: RunLogContext | None,
        include_full_logs: bool,
        force: bool,
    ) -> None:
        self._active_context = context
        run = self._source.latest_run()
        archive = self._source.log_comparison
        binding = self._source.log_binding
        identity = binding[0] if binding is not None else None
        raw_reasons = self._source.logged_strategy_reasons(run) if run is not None else {}
        if run is not None and (self._source.log_directory is None or not self._source.log_source_matches(run, archive)):
            run = None
            archive = None
            raw_reasons = {}
            force = True
        strategy_reasons = MappingProxyType({k: frozenset(v) for k, v in raw_reasons.items()})

        executor_lines: tuple[WorkbenchLogLine, ...] = ()
        comparison_product: tuple[WorkbenchLogLine, ...] = ()
        comparison_dsv: tuple[WorkbenchLogLine, ...] = ()
        full_loaded = False
        tail_versions: tuple[tuple[str, int], ...] = ()

        if run is not None:
            paths = self._source.log_paths(run)
            if include_full_logs:
                for path in paths:
                    self._source.log_tail(path).read(path)
                executor_lines = tuple(self._source.executor_log(run))
                prod, dsv = self._source.comparison_logs(run)
                comparison_product = tuple(prod)
                comparison_dsv = tuple(dsv)
                full_loaded = True
                if not self._source.log_source_matches(run, archive):
                    self._source.latest_run()
                    run = None
                    archive = None
                    strategy_reasons = MappingProxyType({})
                    executor_lines = ()
                    comparison_product = ()
                    comparison_dsv = ()
                    force = True
            if run is not None:
                tail_versions = tuple((str(p), self._source.log_tail(p).version) for p in paths)

        sig = (
            generation,
            identity,
            None if run is None else str(run),
            None if archive is None else str(archive),
            full_loaded,
            tail_versions,
        )
        if force or sig != self._last_emitted_sig:
            self._last_emitted_sig = sig
            self._emit_snapshot(
                generation=generation,
                identity=identity,
                binding=binding,
                run_directory=run,
                comparison_path=archive,
                strategy_reasons=strategy_reasons,
                executor_lines=executor_lines,
                comparison_product=comparison_product,
                comparison_dsv=comparison_dsv,
                full_loaded=full_loaded,
            )

    def run(self) -> None:
        while not self.isInterruptionRequested():
            with self._lock:
                while (
                    not self._stop_requested
                    and self._pending_reset_gen is None
                    and self._pending_clear is None
                    and self._pending_refresh is None
                ):
                    self._in_flight = False
                    self._idle_cond.notify_all()
                    self._cond.wait()
                if self._stop_requested:
                    self._in_flight = False
                    self._idle_cond.notify_all()
                    return
                self._in_flight = True
                reset_gen = self._pending_reset_gen
                self._pending_reset_gen = None
                clear_req = self._pending_clear
                self._pending_clear = None
                refresh_req = self._pending_refresh
                self._pending_refresh = None

            try:
                if reset_gen is not None:
                    if refresh_req is not None and refresh_req[0] == reset_gen:
                        self._active_context = None
                        self._source.reset()
                        self._last_emitted_sig = None
                    else:
                        self._process_reset(reset_gen)
                if clear_req is not None:
                    self._process_clear(*clear_req)
                if refresh_req is not None:
                    self._process_refresh(*refresh_req)
            except OSError:
                # Degrade safely if a log file disappears or is locked during read.
                pass
            finally:
                with self._lock:
                    if (
                        self._pending_reset_gen is None
                        and self._pending_clear is None
                        and self._pending_refresh is None
                    ):
                        self._in_flight = False
                        self._idle_cond.notify_all()
