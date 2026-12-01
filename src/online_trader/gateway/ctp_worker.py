"""Dedicated read-only CTP MdApi worker subprocess (no trading permissions).

This worker strictly handles market-data subscription only:
- Imports only ``thostmduserapi`` (never imports ``thosttraderapi`` or creates a CTP TraderApi).
- Never imports order execution, Journal, or ControlServer modules.
- Communicates with the parent Owner strictly via bounded JSON lines on stdin/stdout.
- Copies all ``CThostFtdcDepthMarketDataField`` values immediately inside
  ``OnRtnDepthMarketData`` before returning to native C++ code.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable

from online_trader.gateway.ctp_market import _IPC_PROTOCOL_VERSION, probe_ctp_md_binding


_BEIJING = timezone(timedelta(hours=8))
_DATE_RE = re.compile(r'^(\d{4})(\d{2})(\d{2})$')
_TIME_RE = re.compile(r'^(\d{2}):(\d{2}):(\d{2})$')
_EMIT_LOCK = threading.Lock()


def _emit(payload: dict[str, Any]) -> None:
    line = json.dumps(payload, separators=(',', ':')) + '\n'
    with _EMIT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _schedule_exit_watchdog(timeout_seconds: float = 0.4) -> threading.Timer:
    timer = threading.Timer(timeout_seconds, os._exit, args=(0,))
    timer.daemon = True
    timer.start()
    return timer


def _as_text(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, bytes):
        for enc in ('utf-8', 'gbk'):
            try:
                return value.decode(enc).strip()
            except UnicodeDecodeError:
                continue
        return value.decode('utf-8', errors='replace').strip()
    return str(value).strip()


def _bare_instrument(contract_id: str) -> str:
    text = str(contract_id).strip()
    if '.' in text:
        return text.split('.', 1)[1].strip()
    return text


def _format_trading_day(raw_day: str) -> str | None:
    text = raw_day.strip()
    if not text:
        return None
    match = _DATE_RE.match(text)
    if match:
        return f'{match.group(1)}-{match.group(2)}-{match.group(3)}'
    return text


def ctp_time_to_utc_z(
    action_day: str,
    trading_day: str,
    update_time: str,
    update_millisec: int | None,
) -> str | None:
    """Convert explicit CTP Beijing date/time fields to canonical UTC 'Z' without fabricating dates."""
    time_match = _TIME_RE.match(update_time.strip())
    if not time_match:
        return None
    hour, minute, second = int(time_match.group(1)), int(time_match.group(2)), int(time_match.group(3))
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None
    ms = 0 if update_millisec is None else int(update_millisec)
    if not (0 <= ms <= 999):
        ms = 0

    date_str = action_day.strip()
    if not _DATE_RE.match(date_str):
        # Only fall back to TradingDay during standard daytime hours when ActionDay is absent.
        if 8 <= hour < 16 and _DATE_RE.match(trading_day.strip()):
            date_str = trading_day.strip()
        else:
            return None
    date_match = _DATE_RE.match(date_str)
    if not date_match:
        return None
    year, month, day = int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3))
    try:
        dt_bj = datetime(year, month, day, hour, minute, second, ms * 1000, tzinfo=_BEIJING)
    except ValueError:
        return None
    return dt_bj.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _copy_depth_payload(depth: Any) -> dict[str, Any]:
    """Immediately copy primitive fields from a CTP CThostFtdcDepthMarketDataField pointer."""
    return {
        'InstrumentID': _as_text(getattr(depth, 'InstrumentID', '')),
        'ExchangeID': _as_text(getattr(depth, 'ExchangeID', '')),
        'ActionDay': _as_text(getattr(depth, 'ActionDay', '')),
        'TradingDay': _as_text(getattr(depth, 'TradingDay', '')),
        'UpdateTime': _as_text(getattr(depth, 'UpdateTime', '')),
        'UpdateMillisec': getattr(depth, 'UpdateMillisec', None),
        'LastPrice': getattr(depth, 'LastPrice', None),
        'HighestPrice': getattr(depth, 'HighestPrice', None),
        'LowestPrice': getattr(depth, 'LowestPrice', None),
        'BidPrice1': getattr(depth, 'BidPrice1', None),
        'AskPrice1': getattr(depth, 'AskPrice1', None),
        'BidVolume1': getattr(depth, 'BidVolume1', None),
        'AskVolume1': getattr(depth, 'AskVolume1', None),
        'LowerLimitPrice': getattr(depth, 'LowerLimitPrice', None),
        'UpperLimitPrice': getattr(depth, 'UpperLimitPrice', None),
        'Volume': getattr(depth, 'Volume', None),
        'Turnover': getattr(depth, 'Turnover', None),
        'OpenInterest': getattr(depth, 'OpenInterest', None),
    }


def load_ctp_mdapi_module(module_name: str) -> Any:
    """Lazily import only the read-only MdApi submodule (never TraderApi)."""
    if module_name == 'openctp_ctp':
        return importlib.import_module('openctp_ctp.thostmduserapi')
    mod = importlib.import_module(module_name)
    if hasattr(mod, 'CThostFtdcMdApi') and hasattr(mod, 'CThostFtdcMdSpi'):
        return mod
    sub = getattr(mod, 'thostmduserapi', None)
    if sub is not None:
        return sub
    return importlib.import_module(f'{module_name}.thostmduserapi')


class OpenCtpMdDriver:
    """Read-only CTP MdApi SPI host running strictly inside the worker subprocess."""

    def __init__(
        self,
        *,
        mdapi_module: Any,
        boot_id: str,
        worker_epoch: int,
        front_url: str,
        broker_id: str | None = None,
        source_instance: str = 'ctp-md-subprocess',
        emit_fn: Callable[[dict[str, Any]], None] = _emit,
    ) -> None:
        self._mdapi = mdapi_module
        self._boot_id = str(boot_id)
        self._worker_epoch = int(worker_epoch)
        self._front_url = str(front_url).strip()
        self._broker_id = str(broker_id or '').strip()
        self._source_instance = str(source_instance or 'ctp-md-subprocess')
        self._emit = emit_fn

        self._lock = threading.Lock()
        self._req_id = 0
        self._logged_in = False
        self._closed = False
        self._inst_to_contract: dict[str, str] = {}
        self._subscribed_insts: set[str] = set()
        self._flow_dir = tempfile.TemporaryDirectory(prefix='ot-ctp-md-')
        self._api: Any = None
        self._spi: Any = None

    def _emit_state(self, state: str, reason: str | None = None) -> None:
        self._emit({
            'protocol': _IPC_PROTOCOL_VERSION,
            'kind': 'STATE',
            'boot_id': self._boot_id,
            'worker_epoch': self._worker_epoch,
            'state': state,
            'reason': reason,
        })

    def _next_req_id(self) -> int:
        with self._lock:
            self._req_id += 1
            return self._req_id

    def _build_spi(self) -> Any:
        driver = self
        base_cls = self._mdapi.CThostFtdcMdSpi

        class _ReadOnlyMdSpi(base_cls):
            def __init__(self) -> None:
                super().__init__()

            def OnFrontConnected(self) -> None:
                driver._on_front_connected()

            def OnFrontDisconnected(self, nReason: int) -> None:
                driver._on_front_disconnected(nReason)

            def OnRspUserLogin(self, pRspUserLogin: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
                del nRequestID, bIsLast
                driver._on_rsp_user_login(pRspUserLogin, pRspInfo)

            def OnRspSubMarketData(
                self, pSpecificInstrument: Any, pRspInfo: Any, nRequestID: int, bIsLast: bool,
            ) -> None:
                del pSpecificInstrument, nRequestID, bIsLast
                driver._on_rsp_sub_market_data(pRspInfo)

            def OnRspError(self, pRspInfo: Any, nRequestID: int, bIsLast: bool) -> None:
                del nRequestID, bIsLast
                driver._on_rsp_error(pRspInfo)

            def OnRtnDepthMarketData(self, pDepthMarketData: Any) -> None:
                driver._on_rtn_depth_market_data(pDepthMarketData)

        return _ReadOnlyMdSpi()

    def start(self, contracts: Iterable[str]) -> None:
        self._update_contract_map(contracts)
        flow_path = self._flow_dir.name + os.sep
        api = self._mdapi.CThostFtdcMdApi.CreateFtdcMdApi(flow_path)
        spi = self._build_spi()
        self._api = api
        self._spi = spi
        api.RegisterSpi(spi)
        api.RegisterFront(self._front_url)
        self._emit_state('CONNECTING', None)
        api.Init()

    def _update_contract_map(self, contracts: Iterable[str]) -> tuple[list[str], list[str]]:
        new_map: dict[str, str] = {}
        for raw_code in contracts:
            code = str(raw_code).strip()
            if not code:
                continue
            bare = _bare_instrument(code)
            if bare:
                new_map[bare] = code
        with self._lock:
            old_insts = set(self._subscribed_insts)
            self._inst_to_contract = new_map
            new_insts = set(new_map.keys())
            added = sorted(new_insts - old_insts)
            removed = sorted(old_insts - new_insts)
            return added, removed

    def update_subscriptions(self, contracts: Iterable[str]) -> None:
        added, removed = self._update_contract_map(contracts)
        with self._lock:
            if self._closed or not self._logged_in or self._api is None:
                return
            api = self._api
        if removed:
            encoded = [inst.encode('ascii', errors='ignore') for inst in removed]
            api.UnSubscribeMarketData(encoded, len(encoded))
            with self._lock:
                self._subscribed_insts.difference_update(removed)
        if added:
            encoded = [inst.encode('ascii', errors='ignore') for inst in added]
            api.SubscribeMarketData(encoded, len(encoded))
            with self._lock:
                self._subscribed_insts.update(added)

    def _on_front_connected(self) -> None:
        with self._lock:
            if self._closed or self._api is None:
                return
            api = self._api
        self._emit_state('LOGGING_IN', None)
        req = self._mdapi.CThostFtdcReqUserLoginField()
        if self._broker_id:
            req.BrokerID = self._broker_id
        api.ReqUserLogin(req, self._next_req_id())

    def _on_front_disconnected(self, reason: int) -> None:
        with self._lock:
            if self._closed:
                return
            self._logged_in = False
            self._subscribed_insts.clear()
        self._emit_state('RECONNECTING', f'CTP_FRONT_DISCONNECTED:{reason}')

    def _on_rsp_user_login(self, rsp_login: Any, rsp_info: Any) -> None:
        del rsp_login
        error_id = int(getattr(rsp_info, 'ErrorID', 0) or 0) if rsp_info is not None else 0
        if error_id != 0:
            err_msg = _as_text(getattr(rsp_info, 'ErrorMsg', ''))[:160]
            self._emit_state('DEGRADED', f'CTP_MD_LOGIN_FAILED:{error_id}:{err_msg}')
            return
        with self._lock:
            if self._closed or self._api is None:
                return
            self._logged_in = True
            self._subscribed_insts.clear()
            insts = sorted(self._inst_to_contract.keys())
            api = self._api
        self._emit_state('SUBSCRIBING', None)
        if insts:
            encoded = [inst.encode('ascii', errors='ignore') for inst in insts]
            api.SubscribeMarketData(encoded, len(encoded))
            with self._lock:
                self._subscribed_insts.update(insts)
        self._emit_state('WAITING_FIRST_QUOTE', None)

    def _on_rsp_sub_market_data(self, rsp_info: Any) -> None:
        error_id = int(getattr(rsp_info, 'ErrorID', 0) or 0) if rsp_info is not None else 0
        if error_id != 0:
            err_msg = _as_text(getattr(rsp_info, 'ErrorMsg', ''))[:160]
            self._emit_state('DEGRADED', f'CTP_MD_SUB_FAILED:{error_id}:{err_msg}')

    def _on_rsp_error(self, rsp_info: Any) -> None:
        error_id = int(getattr(rsp_info, 'ErrorID', 0) or 0) if rsp_info is not None else 0
        if error_id != 0:
            err_msg = _as_text(getattr(rsp_info, 'ErrorMsg', ''))[:160]
            self._emit_state('DEGRADED', f'CTP_MD_RSP_ERROR:{error_id}:{err_msg}')

    def _on_rtn_depth_market_data(self, depth: Any) -> None:
        if depth is None:
            return
        recv_mono_ns = time.monotonic_ns()
        recv_utc_ns = time.time_ns()
        raw = _copy_depth_payload(depth)
        inst_id = raw['InstrumentID']
        if not inst_id:
            return
        with self._lock:
            if self._closed:
                return
            contract_id = self._inst_to_contract.get(inst_id)
        if contract_id is None:
            return
        source_time_utc = ctp_time_to_utc_z(
            raw['ActionDay'],
            raw['TradingDay'],
            raw['UpdateTime'],
            raw['UpdateMillisec'],
        )
        self._emit({
            'protocol': _IPC_PROTOCOL_VERSION,
            'kind': 'QUOTE',
            'boot_id': self._boot_id,
            'worker_epoch': self._worker_epoch,
            'contract_id': contract_id,
            'source_instance': self._source_instance,
            'received_mono_ns': recv_mono_ns,
            'received_utc_ns': recv_utc_ns,
            'trading_day': _format_trading_day(raw['TradingDay']),
            'source_time_utc': source_time_utc,
            'raw': raw,
        })

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._logged_in = False
            api = self._api
            self._api = None
            self._spi = None
        if api is not None:
            try:
                api.RegisterSpi(None)
            except Exception:
                pass
            try:
                api.Release()
            except Exception:
                pass
        try:
            self._flow_dir.cleanup()
        except OSError:
            pass


def main() -> int:
    boot_id = ''
    worker_epoch = 0
    driver: OpenCtpMdDriver | None = None
    try:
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
                if not probe.available or probe.module_name is None:
                    _emit({
                        'protocol': _IPC_PROTOCOL_VERSION,
                        'kind': 'STATE',
                        'boot_id': boot_id,
                        'worker_epoch': worker_epoch,
                        'state': 'DEGRADED',
                        'reason': probe.reason_code,
                    })
                    return 0
                front_url = str(msg.get('front_url') or '').strip()
                if not front_url:
                    _emit({
                        'protocol': _IPC_PROTOCOL_VERSION,
                        'kind': 'STATE',
                        'boot_id': boot_id,
                        'worker_epoch': worker_epoch,
                        'state': 'DEGRADED',
                        'reason': 'CTP_FRONT_URL_MISSING',
                    })
                    return 0
                try:
                    mdapi_module = load_ctp_mdapi_module(probe.module_name)
                    if not (hasattr(mdapi_module, 'CThostFtdcMdApi') and hasattr(mdapi_module, 'CThostFtdcMdSpi')):
                        raise RuntimeError('MISSING_MDAPI_SYMBOLS')
                    driver = OpenCtpMdDriver(
                        mdapi_module=mdapi_module,
                        boot_id=boot_id,
                        worker_epoch=worker_epoch,
                        front_url=front_url,
                        broker_id=msg.get('broker_id'),
                        source_instance=str(msg.get('front_profile_id') or 'ctp-md-subprocess'),
                    )
                    driver.start(msg.get('contracts') or ())
                except Exception as exc:
                    _emit({
                        'protocol': _IPC_PROTOCOL_VERSION,
                        'kind': 'STATE',
                        'boot_id': boot_id,
                        'worker_epoch': worker_epoch,
                        'state': 'DEGRADED',
                        'reason': f'CTP_SPI_INIT_FAILED:{type(exc).__name__}',
                    })
                    return 0
            elif kind == 'SUBSCRIBE':
                if driver is not None:
                    driver.update_subscriptions(msg.get('contracts') or ())
            elif kind == 'STOP':
                _schedule_exit_watchdog(0.4)
                if driver is not None:
                    driver.close()
                    driver = None
                _emit({
                    'protocol': _IPC_PROTOCOL_VERSION,
                    'kind': 'STATE',
                    'boot_id': boot_id,
                    'worker_epoch': worker_epoch,
                    'state': 'STOPPED',
                    'reason': 'STOP_REQUESTED',
                })
                return 0
    finally:
        if driver is not None:
            _schedule_exit_watchdog(0.4)
            driver.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
