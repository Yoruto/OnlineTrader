"""Isolated public-pipe fixture for the Standalone target-execution owner.

This module is QA-only.  It accepts in-memory fact frames, owns a disposable
Journal and exposes only the product ControlServer pipe.  It has no credential,
gateway or network input and is excluded from the production wheel.
"""

from pathlib import Path
from queue import Empty, Queue
from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.dsv_runtime.market_health import evaluate_market_health
from online_trader.dsv_runtime.owner_binding import StandaloneOwnerBinding
from online_trader.dsv_runtime.runner import DsvSession
from online_trader.dsv_runtime.standalone_owner import StandaloneDsvOwner
from online_trader.runtime.control_server import ControlServer
from online_trader.runtime.session_storage import RuntimeSessionStorage
from qa.recording_port import RecordingPort


CONTRACT = 'DCE.p2701'
DAY = '2026-11-13'


def profile():
    settings = load_confirmed_baseline()[0].to_settings()
    settings['symbols'] = [settings['symbols'][0] | {
        'code': CONTRACT, 'open_offset': 40, 'stop_offset': 8,
        'profit_offset': 20, 'order_volume': 5,
    }]
    settings['trade'].update(
        continuation_entry=False, no_chase_after_act=False,
        passive_entry_first=False, protect_80_enabled=False,
        trailing_activate_ratio=0,
    )
    return DsvProfile.from_settings(settings)


def frame(sequence, *, complete=True, owned=0, facts=(), price=1060):
    wall = f'2026-11-13T01:10:{sequence:02d}Z'
    return {
        'id': f'qa-round-{sequence}', 'sequence': sequence,
        'session_id': 'qa-session', 'wall_time': wall,
        'monotonic_ms': sequence * 1000, 'complete': bool(complete),
        # A complete cabinet baseline explicitly claims the full active-child
        # set.  The fixture starts flat, so the ordered set is empty.
        'synchronized': bool(complete), 'sync_orders': [],
        'market': [{
            'contract_id': CONTRACT, 'ticks': [{
                'native_time': wall, 'candle_id': 'qa-bar',
                'last': str(price), 'day_low': '1020', 'day_high': '1088',
                'bid1': str(price), 'ask1': str(price), 'tick_size': '1',
                'lower_limit': '900', 'upper_limit': '1200',
            }], 'opening_session': True,
            'session_open': '2026-11-13T01:00:00Z',
            'session_close': '2026-11-13T02:15:00Z',
            'long_qty': owned, 'short_qty': 0,
            'position_known': True,
            'available': '100000', 'margin_per_lot': '1000',
        }], 'native': list(facts),
    }


def order_fact(child, status, filled=0):
    return {
        'kind': 'ORDER', 'child_order_id': child,
        'native_order_id': child + '|qa-native', 'status': status,
        'filled_qty': filled,
    }


class OfflineConnection:
    def __init__(self):
        self.broker_connected = True
        self.read_only = False
        self.closed = False
        self.network_calls = 0

    def complete(self):
        return True

    def close(self):
        self.closed = True


class OfflineAdapter(RecordingPort):
    """Controller port plus the minimum owner-facing adapter contract."""

    def __init__(self, frames, *, profile: DsvProfile | None = None):
        super().__init__()
        self.frames = frames
        self._profile = profile
        self.contracts = (
            [row["code"] for row in profile.to_record()["settings"]["symbols"]]
            if profile is not None
            else []
        )
        self.connection = OfflineConnection()
        self.synchronized = False
        self.dispatch_market = {}
        self._health = {}
        self.market_health = None
        self.metrics = {}
        self._incomplete_count = 0
        self.grant = SimpleNamespace(value={'calendar_hash': 'qa-calendar'})

    def command(self, session, command):
        return session.command(command)

    def _max_quote_age_seconds(self):
        if self._profile is None:
            return 0
        return self._profile.to_record()["settings"]["trade"]["max_quote_age_seconds"]

    def step(self, session, *, trading_day, complete):
        try:
            current = self.frames.get_nowait()
        except Empty:
            return None
        qa_inputs = current.pop("qa_market_health_inputs", None) or {}
        clock_health = current.get("clock_health") or {}
        self._health = dict(clock_health) if isinstance(clock_health, dict) else {}
        gap_ns = qa_inputs.get("sdk_pump_gap_ns")
        sdk_updated = qa_inputs.get("sdk_updated")
        conn_complete = True if qa_inputs.get("connection_complete") is None else bool(qa_inputs["connection_complete"])
        if gap_ns is not None:
            self.metrics["sdk_pump_gap_ns"] = str(int(gap_ns))
        if sdk_updated is not None:
            self.metrics["sdk_updated"] = bool(sdk_updated)

        if not current.pop('complete'):
            self._incomplete_count += 1
            self.synchronized = False
            session.disconnect('QA_INCOMPLETE_BROKER_BASELINE')
            contracts = self.contracts or list(self.dispatch_market.keys())
            if contracts:
                self.market_health = evaluate_market_health(
                    contracts,
                    self.dispatch_market,
                    clock_health=self._health,
                    synchronized=False,
                    connection_complete=False,
                    sdk_pump_gap_ns=gap_ns,
                    sdk_updated=sdk_updated,
                    max_quote_age_seconds=self._max_quote_age_seconds(),
                )
            return {'type': 'DISCONNECTED', 'synchronized': False}

        expected_seq = session.snapshot()['sequence'] + 1
        if self._incomplete_count and current.get('sequence') == expected_seq + self._incomplete_count:
            current['sequence'] = expected_seq

        self.dispatch_market = {row['contract_id']: row for row in current.get('market', ())}
        if getattr(session, '_standalone_convergence', False):
            for row in current.get('market', ()):
                row.setdefault('standalone_external_model', True)
                row.setdefault('position_known', True)
            for um in current.get('unconfigured_markets', ()):
                um.setdefault('standalone_external_model', True)
                um.setdefault('position_known', True)
                self.dispatch_market[um['contract_id']] = um
        contracts = self.contracts or [row['contract_id'] for row in current.get('market', ())]
        max_age = self._max_quote_age_seconds()
        if contracts:
            pre_health = evaluate_market_health(
                contracts,
                self.dispatch_market,
                clock_health=self._health,
                synchronized=bool(current.get("synchronized")),
                connection_complete=conn_complete,
                sdk_pump_gap_ns=gap_ns,
                sdk_updated=sdk_updated,
                max_quote_age_seconds=max_age,
                allow_single_contract_stall=True,
            )
            current["feed_health_status"] = pre_health["status"]
            current["feed_entry_blocked"] = bool(pre_health["feed_entry_blocked"])

        result = session.apply_round(current)
        state = session.snapshot()
        self.synchronized = state['synchronized']
        if contracts:
            self.market_health = evaluate_market_health(
                contracts,
                self.dispatch_market,
                clock_health=self._health,
                synchronized=bool(self.synchronized),
                connection_complete=conn_complete,
                sdk_pump_gap_ns=gap_ns,
                sdk_updated=sdk_updated,
                max_quote_age_seconds=max_age,
                allow_single_contract_stall=True,
            )
        return result


class OfflineTargetRuntime:
    """Run the real target Owner and ControlServer on their owner thread."""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.pipe = 'online-trader-target-qa-' + uuid4().hex
        self.frames = Queue()
        self.calls = Queue()
        self.ready = Event()
        self.stop_event = Event()
        self.failure = None
        self.boot_id = None
        self.ledger = None
        self.owner = None
        self.adapter = None
        self.thread = Thread(target=self._run, name='target-owner-qa', daemon=True)

    def start(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.thread.start()
        if not self.ready.wait(5):
            raise RuntimeError('Offline target owner did not start')
        if self.failure is not None:
            raise self.failure
        return self

    def _run(self):
        try:
            with RuntimeSessionStorage() as storage:
                self.boot_id, self.ledger = storage.boot_id, storage.ledger
                account = 'DEV:target-owner-' + uuid4().hex
                binding = StandaloneOwnerBinding(
                    storage.boot_id, account, 'OFFLINE', object(), object())
                self.adapter = OfflineAdapter(self.frames, profile=profile())
                session = DsvSession(
                    storage.ledger, account_key=account, provider='OFFLINE',
                    trading_day=DAY, profile=profile(), port=self.adapter,
                    _owner_binding=binding)
                session.disconnect('QA_OWNER_CREATED_DISARMED')
                self.owner = StandaloneDsvOwner(
                    session, self.adapter, self.adapter.connection, profile(),
                    binding, configuration_revision='1')
                # One event represents both an explicit QA shutdown and the
                # product FLATTEN_THEN_STOP completion signal.
                self.owner.stop_event = self.stop_event
                server = ControlServer(self.owner, self.pipe)
                self.ready.set()
                server.serve(
                    stop_event=self.stop_event,
                    owner_tick=self._tick,
                    publish_workbench=False)
                self.owner.close()
        except BaseException as error:
            self.failure = error
            self.ready.set()

    def submit(self, value):
        self.frames.put(value)

    def _tick(self):
        self.owner.step(trading_day=DAY, complete=True)
        try:
            callback, result = self.calls.get_nowait()
        except Empty:
            return
        try:
            result.put((True, callback(self.owner)))
        except BaseException as error:
            result.put((False, error))

    def call_owner(self, callback, timeout=5):
        result = Queue(maxsize=1)
        self.calls.put((callback, result))
        ok, value = result.get(timeout=timeout)
        if not ok:
            raise value
        return value

    def close(self):
        self.stop_event.set()
        self.thread.join(10)
        if self.thread.is_alive():
            raise RuntimeError('Offline target owner did not stop')
        if self.failure is not None:
            raise self.failure

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.close()
