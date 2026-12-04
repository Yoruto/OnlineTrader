"""Explicit host protocols for Workbench shell coordinators."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol


class MaintenanceHost(Protocol):
    """Surface of WorkbenchWindow required by WorkbenchMaintenanceCoordinator."""

    pipe_name: str | None
    view: dict[str, Any] | None
    home_issue: str
    receipt_identity: Any
    snapshot_published_ns: int | None
    dashboard: Any
    tables: dict[str, Any]
    cycles: Any
    funds_label: Any
    connection_label: Any
    connection_detail: Any
    kernel_label: Any

    _closing: bool
    _runtime_mode: bool
    _runtime_account: str | None
    _runtime_shutdown_in_progress: bool
    _runtime_shutdown_verified: bool
    _update_restart_in_progress: bool
    _runtime_bootstrap: Any
    _runtime_coordinator: Any
    _runtime_command_bus: Any
    _startup_in_progress: bool
    _worker: Any
    _strategy_starter: Any
    _session_dialog: Any
    _reports_window: Any
    _boot: Any
    _stale: bool
    _account_key: str | None
    _publication_after_ns: int
    _control_notice: Any
    _last_account_record: dict[str, Any]
    _base_cycle_ids: list[str]
    _pending_focus_contracts: tuple[str, ...]
    _pending_hot_add_profile: Any

    def message_box_cls(self) -> type[Any]: ...
    def reset_account_tables_for_switch(self) -> None: ...
    def _resolve_runtime_root(self) -> Path | None: ...
    def _portable_store_and_account(self) -> tuple[Any, str | None]: ...
    def _attach_runtime_pipe(self, pipe_name: str) -> None: ...
    def _detach_runtime_client(self) -> None: ...
    def published_snapshot_expired(self) -> bool: ...
    def show_home_feedback(self, message: str) -> None: ...
    def send(
        self, operation: str, scope: Mapping[str, Any], parameters: Mapping[str, Any] | None = None,
    ) -> None: ...
    def _inspect_runtime_for_maintenance(self) -> tuple[dict[str, Any] | None, int | None, str | None]: ...
    def _run_runtime_shutdown(
        self, shutdown_fn: Callable[..., tuple[bool, str | None]], *, pid: int | None = None,
        view: Mapping[str, Any] | None = None, title: str, label: str,
    ) -> tuple[bool, str | None]: ...
    def _persist_next_boot_profile(self, store: Any, candidate_profile: Any) -> bool: ...
    def _restart_runtime_with_profile(
        self, store: Any, candidate_profile: Any, *, focus_contracts: Sequence[str] = (),
    ) -> bool: ...


class CommandsHost(Protocol):
    """Surface of WorkbenchWindow required by WorkbenchCommandsCoordinator."""

    pipe_name: str | None
    view: dict[str, Any] | None
    selected_account: Any
    paired_launcher: Any
    receipt_identity: Any
    dashboard: Any
    tables: dict[str, Any]
    cycles: Any
    notice_label: Any

    _stale: bool
    _boot: Any
    _control_notice: str | None
    _base_cycle_ids: list[str]
    _runtime_command_bus: Any
    _diagnostic_sink: Any
    _diagnostic_account_pseudonym: Any

    def message_box_cls(self) -> type[Any]: ...
    def input_dialog_cls(self) -> type[Any]: ...
    def file_dialog_cls(self) -> type[Any]: ...
    def format_display_cell(self, key: str, value: Any) -> str: ...
    def published_snapshot_expired(self) -> bool: ...
    def show_home_feedback(self, message: str) -> None: ...
    def cancel_timed_start(self) -> None: ...
    def open_session(self) -> None: ...
    def _start_job(self, action: str, args: Any = None, **kwargs: Any) -> None: ...
    def policy(self, kind: str) -> str: ...
    def send(self, operation: str, scope: Mapping[str, Any], parameters: Mapping[str, Any]) -> None: ...
    def _action(self, callback: Callable[[], None]) -> None: ...
    def _command_binding(self) -> tuple[Any, ...]: ...
    def arm(self) -> None: ...
    def _target_execution_core(self) -> bool: ...
    def _cycle_target_revision(self, row: Mapping[str, Any]) -> str | None: ...
    def _manual_close_params(
        self, cycle_id: str, quantity: int, row: Mapping[str, Any], *, include_price_mode: bool = True,
    ) -> dict[str, Any]: ...
    def _request_close_positions(self, *, after: str | None = None, bulk: bool = False) -> None: ...
    def _review_close_positions(self, request: tuple[Any, ...], page: Mapping[str, Any]) -> None: ...
    def _confirm_manual_close_all(self, cycles: Sequence[Mapping[str, Any]]) -> None: ...
    def cancel_manual_children(self, ids: Sequence[str]) -> None: ...
