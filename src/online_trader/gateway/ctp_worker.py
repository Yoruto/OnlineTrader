"""Dedicated read-only CTP MdApi worker subprocess (no trading permissions).

This worker strictly handles market-data subscription only:
- Never creates a CTP TraderApi.
- Never imports order execution, Journal, or ControlServer modules.
- Communicates with the parent Owner strictly via bounded JSON lines on stdin/stdout.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from online_trader.gateway.ctp_market import _IPC_PROTOCOL_VERSION, probe_ctp_md_binding


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, separators=(',', ':')) + '\n')
    sys.stdout.flush()


def main() -> int:
    boot_id = ''
    worker_epoch = 0
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict) or msg.get('protocol') != _IPC_PROTOCOL_VERSION:
            continue
        kind = msg.get('kind')
        if kind == 'INIT':
            boot_id = str(msg.get('boot_id') or '')
            worker_epoch = int(msg.get('worker_epoch') or 0)
            probe = probe_ctp_md_binding()
            if not probe.available:
                _emit({
                    'protocol': _IPC_PROTOCOL_VERSION,
                    'kind': 'STATE',
                    'boot_id': boot_id,
                    'worker_epoch': worker_epoch,
                    'state': 'DEGRADED',
                    'reason': probe.reason_code,
                })
                return 0
            # P0/P1 skeleton: concrete vendor MdApi SPI wiring plugs in here once
            # the approved Python 3.13 x64 CTP wheel and front profile are pinned.
            _emit({
                'protocol': _IPC_PROTOCOL_VERSION,
                'kind': 'STATE',
                'boot_id': boot_id,
                'worker_epoch': worker_epoch,
                'state': 'DEGRADED',
                'reason': f'CTP_SPI_DRIVER_PENDING:{probe.module_name}',
            })
        elif kind == 'SUBSCRIBE':
            _emit({
                'protocol': _IPC_PROTOCOL_VERSION,
                'kind': 'STATE',
                'boot_id': boot_id,
                'worker_epoch': worker_epoch,
                'state': 'WAITING_FIRST_QUOTE',
                'reason': 'SUBSCRIPTION_ACCEPTED_PENDING_DRIVER',
            })
        elif kind == 'STOP':
            _emit({
                'protocol': _IPC_PROTOCOL_VERSION,
                'kind': 'STATE',
                'boot_id': boot_id,
                'worker_epoch': worker_epoch,
                'state': 'STOPPED',
                'reason': 'STOP_REQUESTED',
            })
            return 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
