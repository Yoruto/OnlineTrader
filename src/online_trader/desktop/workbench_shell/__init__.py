"""Shell-level coordinators extracted from WorkbenchWindow (M09).

Modules here belong to the Workbench shell layer and must never be imported from
``online_trader.desktop.workbench_ui``.
"""

from online_trader.desktop.workbench_shell.commands import WorkbenchCommandsCoordinator
from online_trader.desktop.workbench_shell.maintenance import (
    RuntimeShutdownWorker,
    WorkbenchMaintenanceCoordinator,
)

__all__ = ['RuntimeShutdownWorker', 'WorkbenchCommandsCoordinator', 'WorkbenchMaintenanceCoordinator']
