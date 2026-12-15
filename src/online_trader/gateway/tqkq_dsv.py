"""Finite DSV TqKq adapter; inherits native binding/callbacks, never a matcher."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import logging
import time

from online_trader.configuration.rollover import CHINA_TIME, expiry_date, future_product, rollover_hint
from online_trader.errors import TraderError
from online_trader.gateway.native_days import (
    ATTRIBUTION_CONFIRMED_OTHER_DAY,
    ATTRIBUTION_CONFIRMED_TODAY,
    ATTRIBUTION_UNCONFIRMED,
    classify_trading_day_attribution,
)
from online_trader.gateway.tq_wait import is_pinned_tq_api
from online_trader.gateway.tqkq import TqKqPort, number
from online_trader.online_scope import DsvSimulationGrant
from online_trader.scheduling.clock import NS_PER_SECOND, quote_age_quality, utc_text

logger = logging.getLogger(__name__)


class TqKqDsvPort(TqKqPort):
    def entry_clock_ready(self):
        try:
            self.clock.now()
        except TraderError as error:
            if error.code != 'E_CLOCK':
                raise
            return False
        return super().entry_clock_ready()

    def strategy_wall_time(self):
        return self.clock.now()

    def _quote_age_acceptable(self, code, now, source, age, check_age):
        if hasattr(self.clock, 'health') and hasattr(self.clock, 'capture'):
            sample = self.clock.capture_live() if hasattr(self.clock, 'capture_live') else self.clock.capture()
            health = self.clock.health(sample)
            quality, reason = quote_age_quality(age, health)
            if quality == 'SOURCE_ANOMALY':
                reference = health.get('reference') or {}
                return self._quote_rejected(code, 'NATIVE_AGE', reason, source_age_ns=str(age),
                                            ntp_offset_ns=reference.get('offset_ns'),
                                            ntp_uncertainty_ns=reference.get('estimated_error_ns'))
        if self.calendar is None or self.grant.manual_workbench:
            return super()._quote_age_acceptable(code, now, source, age, check_age)
        current = self.calendar.query(code, utc_text(now))
        quoted = self.calendar.query(code, utc_text(source))
        if not current['is_trading'] or current['session'] != quoted['session']:
            return self._quote_rejected(code, 'NATIVE_AGE', 'QUOTE_SESSION_MISMATCH',
                                        active=current['is_trading'], calendar_complete=current.get('complete'),
                                        current_session=(current['session'] or {}).get('session_id'),
                                        quote_session=(quoted['session'] or {}).get('session_id'),
                                        reference_utc=utc_text(now), source_age_ns=str(age))
        if not self.grant.permits_day(current['trading_day']):
            return self._quote_rejected(code, 'NATIVE_AGE', 'QUOTE_DAY_OUTSIDE_SCOPE',
                                        trading_day=current['trading_day'])
        if check_age and age > 5 * NS_PER_SECOND:
            return self._quote_rejected(code, 'NATIVE_AGE', 'QUOTE_AGE_LIMIT',
                                        reference_utc=utc_text(now), source_age_ns=str(age),
                                        maximum_age_ns=str(5 * NS_PER_SECOND))
        return True

    def __init__(self,api,account,grant,clock):
        if type(grant) is not DsvSimulationGrant:
            raise TraderError('E_ONLINE_SCOPE','The manual one-shot grant cannot enable DSV execution')
        super().__init__(api,account,grant,clock)
        self.calendar=None
        self.started_at=clock.now()
        self.subscription_ready_at={}
        # Pinned SDK 3.10.4 api.get_tick_serial explicitly caps native history
        # at 10000. Use its supported full window; never synthesize older ticks.
        self.tick_serials={code:api.get_tick_serial(code,data_length=10000) for code in grant.value['contracts']}
        self._tick_backfill_serials={}
        self._tick_backfill_attempts={}
        self._tick_backfill_after={}
        self._tick_backfill_pending=set()
        self._local_order_returns = set()
        self.minute_chart_serials={}
        self.minute_chart_requested=False
        self.minute_chart_sample_at = None
        self.minute_chart_cache = {}
        self._rollover_main = {}
        self._rollover_catalog = {}
        self._rollover_poll_at = None
        self._rollover_task = None

    async def _subscribe_rollover_quotes(self, epoch):
        products = dict.fromkeys(filter(None, map(future_product, self.quotes)))
        for exchange, product in products:
            if epoch != self.source_epoch:
                return
            key = exchange, product
            try:
                self._rollover_main[key] = self.api.get_quote(f"KQ.m@{exchange}.{product}")
            except Exception as error:
                logger.warning("Failed to subscribe rollover main quote for %s.%s: %s", exchange, product, error)
        for exchange, product in products:
            if epoch != self.source_epoch:
                return
            key = exchange, product
            try:
                listed = await asyncio.wait_for(self.api.query_quotes(
                    ins_class="FUTURE", exchange_id=exchange, product_id=product, expired=False), timeout=8)
                if epoch != self.source_epoch:
                    return
                codes = list(dict.fromkeys(code for code in listed if future_product(code) == key))
                if len(codes) <= 64:
                    self._rollover_catalog[key] = dict(zip(codes, self.api.get_quote_list(codes))) if codes else {}
            except Exception as error:
                logger.warning("Failed to refresh rollover catalog for %s.%s: %s", exchange, product, error)
                continue

    def _refresh_rollover_quotes(self):
        if (not self.broker_connected or self.read_only or self.fault or self.calendar is None or
                not all(callable(getattr(self.api, name, None)) for name in
                        ("create_task", "query_quotes", "get_quote_list"))):
            return
        now = time.monotonic()
        if self._rollover_poll_at is not None and now - self._rollover_poll_at < 300:
            return
        if self._rollover_task is not None and not self._rollover_task.done():
            return
        self._rollover_poll_at = now
        task = self._subscribe_rollover_quotes(self.source_epoch)
        try:
            self._rollover_task = self.api.create_task(task)
        except Exception:
            task.close()

    def _rollover_quote_matches_day(self, code, quote, day):
        if day is None or self.calendar is None or self.fault:
            return False
        try:
            stamp = datetime.fromisoformat(quote.datetime)
            stamp = stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=CHINA_TIME)
            now = self.clock.now()
            if stamp > now:
                return False
            at = self.calendar.query(code, stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"))
            return at["complete"] and at["is_trading"] and at["trading_day"] == day
        except (AttributeError, TypeError, ValueError, TraderError):
            return False

    def rollover_market_facts(self, code, day):
        """Read already received contract metadata separately from order and tick maps."""
        product = future_product(code)
        current = self.quotes.get(code)
        if product is None or current is None:
            return {}
        main_quote = self._rollover_main.get(product)
        main = (getattr(main_quote, "underlying_symbol", None)
                if self._rollover_quote_matches_day(code, main_quote, day) else None)
        catalog = self._rollover_catalog.get(product, {})
        activity = {}
        if code in catalog and self._rollover_quote_matches_day(code, current, day):
            for candidate, quote in (catalog | {code: current}).items():
                if not getattr(quote, "expired", False) and self._rollover_quote_matches_day(code, quote, day):
                    fields = (number(getattr(quote, key, None)) for key in ("open_interest", "volume"))
                    activity[candidate] = tuple(Decimal(value) if value is not None else None for value in fields)
        facts = rollover_hint(code, main, activity)
        current_expiry = expiry_date(getattr(current, "expire_datetime", None))
        main_expiry = expiry_date(getattr(current if main == code else catalog.get(main), "expire_datetime", None))
        try:
            today = self.clock.now().astimezone(CHINA_TIME).date().isoformat()
        except TraderError:
            today = None
        return facts | {"as_of_date": today,
                        "expiry_date": current_expiry.isoformat() if current_expiry else None,
                        "main_expiry_date": main_expiry.isoformat() if main_expiry else None}

    async def _subscribe_minute_charts(self):
        # TqSdk's public call waits synchronously for initialization outside its
        # own loop. Inside the SDK loop it returns the chart frame immediately.
        for code in self.tick_serials:
            try:
                self.minute_chart_serials[code] = self.api.get_kline_serial(code, 60, data_length=500)
            except Exception as error:
                logger.warning("Failed to subscribe minute chart serial for %s: %s", code, error)
                continue

    def minute_chart_bars(self):
        from online_trader.gateway.dsv_facts import native_integer
        from online_trader.gateway.tqkq import number
        if (not self.minute_chart_requested and self.broker_connected and
                callable(getattr(self.api,'create_task',None))):
            self.minute_chart_requested=True
            task=self._subscribe_minute_charts()
            try:self.api.create_task(task)
            except Exception:task.close()
        if self.fault:
            self.minute_chart_sample_at = None
            self.minute_chart_cache = {}
            return {}
        now = time.monotonic()
        if self.minute_chart_sample_at is not None and now - self.minute_chart_sample_at < 6:
            return self.minute_chart_cache
        result={}
        for code,serial in self.minute_chart_serials.items():
            try:
                if not self.api.is_serial_ready(serial):continue
                bars={}
                for row in serial.tail(60).to_dict('records'):
                    try:stamp=native_integer(row.get('datetime'),minimum=60_000_000_000)
                    except TraderError:continue
                    opening,high,low,closing=(number(row.get(key)) for key in ('open','high','low','close'))
                    if any(value is None or len(value)>32 for value in (opening,high,low,closing)):continue
                    o,h,l,c=map(Decimal,(opening,high,low,closing))
                    if 0<l<=min(o,c)<=max(o,c)<=h:
                        bars[stamp//60_000_000_000]=[opening,high,low,closing]
                if bars:result[code]=[[minute,*bars[minute]] for minute in sorted(bars)]
            except (AttributeError,TypeError,ValueError,ArithmeticError):
                continue
        self.minute_chart_sample_at = now
        self.minute_chart_cache = result
        return result

    def configure_calendar(self,calendar):
        if calendar.content_hash!=self.grant.value['calendar_hash']:
            raise TraderError('E_ONLINE_SCOPE','The native adapter calendar differs from the strategy grant')
        self.calendar=calendar

    def update_scope(self,grant,calendar):
        if calendar.content_hash!=grant.value['calendar_hash']:
            raise TraderError('E_ONLINE_SCOPE','The native adapter calendar differs from the strategy grant')
        self.grant=grant
        self.calendar=calendar

    def snapshot(self, *, now=None):
        value=super().snapshot(include_day_evidence=True)
        if self.calendar is None:raise TraderError('E_CALENDAR','Explicit strategy calendar is required')
        now=(self.clock.now() if now is None else now).isoformat().replace('+00:00','Z')
        windows=[self.calendar.query(code,now) for code in self.grant.value['contracts']]
        days=set()
        for item in windows:
            day=item['trading_day'] or (item['next_session'] or {}).get('trading_day')
            if day is None and item['complete'] and item['is_trading'] is False:
                # The covered interval after the last session still needs its
                # cabinet day to reconcile terminal orders and verify flatness.
                transition=self.calendar.transition(item['contract_id'],item['coverage_from_utc'],now)
                if transition['complete'] and transition['days']:
                    day=transition['days'][-1]
            days.add(day)
        # Day labels come from explicit current calendar evidence, never from
        # blindly copying the requested grant into a native-current claim.
        value['trading_day']=next(iter(days)) if len(days)==1 else None
        value['complete']=bool(value['complete'] and all(item['complete'] for item in windows)
                               and len(days)==1 and self.grant.permits_day(value['trading_day']))
        value['trading_day_source']='BOUND_EXPLICIT_CALENDAR_AT_VERIFIED_REFERENCE'
        target_day = value['trading_day']
        if getattr(self, '_attribution_warning_day', None) != target_day:
            self._attribution_warning_day = target_day
            self._attribution_warnings = set()
        for section, id_field in (('trades', 'trade_id'), ('orders', 'order_id')):
            value[section], warnings = self._filter_snapshot_for_trading_day(
                value[section], self.calendar, target_day, id_field,
            )
            for record_id, code, reason, missing in warnings:
                key = (section, record_id)
                if key not in self._attribution_warnings:
                    self._attribution_warnings.add(key)
                    logger.warning(
                        'UNCONFIRMED trading day: target=%s section=%s contract=%s record_id=%s reason=%s missing=%s',
                        target_day, section, code, record_id, reason, missing,
                    )
        return value

    @staticmethod
    def _normalize_broker_day(raw_day: object) -> str | None:
        if not isinstance(raw_day, str):
            return None
        text = raw_day.strip()
        if not text:
            return None
        if len(text) == 8 and text.isdigit():
            return f'{text[:4]}-{text[4:6]}-{text[6:8]}'
        return text

    @staticmethod
    def _valid_iso_day(raw_day: str | None) -> str | None:
        if not isinstance(raw_day, str) or len(raw_day) != 10:
            return None
        try:
            parsed = date.fromisoformat(raw_day)
        except ValueError:
            return None
        return raw_day if parsed.isoformat() == raw_day else None

    @staticmethod
    def _calendar_fallback_sessions(calendar) -> list[dict]:
        """Collect explicit session windows across configured contracts for unconfigured account contracts."""
        if calendar is None or not hasattr(calendar, 'to_record'):
            return []
        try:
            record = calendar.to_record()
        except Exception:
            return []
        if not isinstance(record, dict) or record.get('complete') is False:
            return []
        seen: set[tuple[object, ...]] = set()
        windows: list[dict] = []
        for row in record.get('contracts') or ():
            if not isinstance(row, dict):
                continue
            for session in row.get('sessions') or ():
                if not isinstance(session, dict):
                    continue
                key = (
                    session.get('trading_day'),
                    session.get('open_utc'),
                    session.get('close_utc'),
                    bool(session.get('is_opening_session', False)),
                )
                if key not in seen:
                    seen.add(key)
                    windows.append(session)
        return windows

    @staticmethod
    def _infer_order_trading_day(calendar, contract_id: str, stamp: object) -> str | None:
        if calendar is None or not contract_id or stamp is None or type(stamp) is bool:
            return None
        raw = str(stamp).strip() if isinstance(stamp, (int, str)) else ''
        if not raw.isdigit():
            return None
        ns_val = int(raw)
        if not 0 < ns_val <= 9_223_372_036_854_775_807:
            return None
        seconds, nanos = divmod(ns_val, 1_000_000_000)
        at_utc = (
            datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds, microseconds=nanos // 1000)
        ).isoformat().replace('+00:00', 'Z')
        try:
            window = calendar.query(contract_id, at_utc)
        except TraderError:
            return None
        if not window.get('complete') or not window.get('is_trading'):
            return None
        return TqKqDsvPort._valid_iso_day(window.get('trading_day'))

    @staticmethod
    def _classify_attribution_with_fallback(
        calendar,
        code: str,
        *,
        target_day: str,
        source_time_ns: object,
        item_day: str | None,
        fallback_sessions_box: list[list[dict] | None],
    ) -> tuple[str, str]:
        attribution, reason = classify_trading_day_attribution(
            calendar, code, target_trading_day=target_day, source_time_ns=source_time_ns, item_trading_day=item_day,
        )
        if attribution == ATTRIBUTION_UNCONFIRMED and reason == 'CALENDAR_INCOMPLETE':
            if fallback_sessions_box[0] is None:
                fallback_sessions_box[0] = TqKqDsvPort._calendar_fallback_sessions(calendar)
            if fallback_sessions_box[0]:
                attribution, reason = classify_trading_day_attribution(
                    None,
                    code,
                    target_trading_day=target_day,
                    source_time_ns=source_time_ns,
                    item_trading_day=item_day,
                    session_windows=fallback_sessions_box[0],
                )
        return attribution, reason

    @staticmethod
    def _filter_snapshot_for_trading_day(
        rows: list[dict], calendar, target_day: str | None, id_field: str = 'trade_id',
    ) -> tuple[list[dict], list[tuple[str, str, str, str]]]:
        """Resolve snapshot record trading_day once at ingestion without fabricating cross-day orders."""
        if id_field == 'trade_id':
            return TqKqDsvPort._resolve_snapshot_trades(rows, calendar, target_day)
        retained = []
        warnings = []
        fallback_box: list[list[dict] | None] = [None]
        for row in rows:
            fact = row.copy()
            item_day = TqKqDsvPort._normalize_broker_day(fact.pop('item_trading_day', None))
            explicit_day = TqKqDsvPort._valid_iso_day(item_day)
            stamp = fact.pop('insert_date_time', None)
            code = str(fact.get('contract_id') or '')
            if target_day and fact.get('status') == 'FINISHED':
                if explicit_day is not None:
                    if explicit_day != target_day:
                        continue
                    fact['trading_day'] = explicit_day
                    retained.append(fact)
                    continue
                attribution, reason = TqKqDsvPort._classify_attribution_with_fallback(
                    calendar,
                    code,
                    target_day=target_day,
                    source_time_ns=stamp,
                    item_day=item_day,
                    fallback_sessions_box=fallback_box,
                )
                if attribution == ATTRIBUTION_CONFIRMED_OTHER_DAY:
                    continue
                if attribution == ATTRIBUTION_CONFIRMED_TODAY:
                    fact['trading_day'] = target_day
                elif attribution == ATTRIBUTION_UNCONFIRMED:
                    missing = ','.join(
                        field for field, field_value in (('item_trading_day', item_day), ('insert_date_time', stamp))
                        if not field_value or field_value in {'0', 'None'}
                    ) or '-'
                    warnings.append((str(fact.get(id_field)), code, reason, missing))
                retained.append(fact)
                continue
            resolved_day = explicit_day
            if resolved_day is None and fact.get('status') != 'FINISHED':
                resolved_day = TqKqDsvPort._infer_order_trading_day(calendar, code, stamp)
            if resolved_day is not None and (fact.get('status') != 'FINISHED' or not target_day or resolved_day == target_day):
                fact['trading_day'] = resolved_day
                if target_day and resolved_day != target_day:
                    fact['other_trading_day'] = True
            elif resolved_day is None and fact.get('status') != 'FINISHED' and target_day:
                verdict, _reason = TqKqDsvPort._classify_attribution_with_fallback(
                    calendar,
                    code,
                    target_day=target_day,
                    source_time_ns=stamp,
                    item_day=None,
                    fallback_sessions_box=fallback_box,
                )
                if verdict == ATTRIBUTION_CONFIRMED_OTHER_DAY:
                    fact['other_trading_day'] = True
            retained.append(fact)
        return retained, warnings

    @staticmethod
    def _resolve_snapshot_trades(
        rows: list[dict], calendar, target_day: str | None,
    ) -> tuple[list[dict], list[tuple[str, str, str, str]]]:
        """Resolve trade trading_day once at ingestion: prefer native day, never fabricate."""
        retained = []
        warnings = []
        fallback_box: list[list[dict] | None] = [None]
        for row in rows:
            fact = row.copy()
            item_day = TqKqDsvPort._normalize_broker_day(fact.pop('item_trading_day', None))
            explicit_day = TqKqDsvPort._valid_iso_day(item_day)
            stamp = fact.get('source_time_ns')
            code = str(fact.get('contract_id') or '')
            if explicit_day is not None:
                if target_day and explicit_day != target_day:
                    continue
                fact['trading_day'] = explicit_day
                retained.append(fact)
                continue
            if target_day:
                attribution, reason = TqKqDsvPort._classify_attribution_with_fallback(
                    calendar,
                    code,
                    target_day=target_day,
                    source_time_ns=stamp,
                    item_day=item_day,
                    fallback_sessions_box=fallback_box,
                )
                if attribution == ATTRIBUTION_CONFIRMED_OTHER_DAY:
                    continue
                if attribution == ATTRIBUTION_CONFIRMED_TODAY:
                    fact['trading_day'] = target_day
                elif attribution == ATTRIBUTION_UNCONFIRMED:
                    missing = ','.join(
                        field for field, field_value in (('item_trading_day', item_day), ('source_time_ns', stamp))
                        if not field_value or field_value in {'0', 'None'}
                    ) or '-'
                    warnings.append((str(fact.get('trade_id')), code, reason, missing))
            retained.append(fact)
        return retained, warnings

    def poll_updates(self,seconds=0.1):
        epoch=self.source_epoch
        self._refresh_rollover_quotes()
        received = super().poll_updates(seconds)
        if self.source_epoch!=epoch:
            self.started_at=self.clock.now();self.subscription_ready_at.clear()
            self._local_order_returns.clear()
            self.minute_chart_sample_at = None
            self.minute_chart_cache = {}
            if self._rollover_task is not None:
                self._rollover_task.cancel()
                self._rollover_task = None
            self._rollover_poll_at = None
            self._rollover_main.clear()
            self._rollover_catalog.clear()
        trace = getattr(self, '_quote_trace', None)
        if trace is not None and (trace.live_poll or self.last_poll_updated):
            pinned = is_pinned_tq_api(self.api)
            for code, serial in self.tick_serials.items():
                reason = None
                supported = pinned and type(serial).__module__ == 'tqsdk.objs_not_entity'
                try:
                    ready = supported and self.api.is_serial_ready(serial)
                except (AttributeError, KeyError, TypeError, ValueError, TraderError):
                    ready = False
                if self.source_epoch != epoch:
                    reason = 'SDK_SOURCE_EPOCH_CHANGED'
                elif self.fault:
                    reason = 'SDK_CONNECTION_OR_SYNC_UNPROVED'
                elif not supported:
                    reason = 'SDK_SERIAL_CONTRACT_UNVERIFIED'
                elif not ready:
                    reason = 'SDK_SERIAL_NOT_READY'
                trace.sdk_ticks(code, self.source_epoch, serial if ready else None, received[0],
                                updated=self.last_poll_updated, unavailable=reason)
        return received

    def observations(self):
        from online_trader.gateway.native_days import native_day
        observations=super().observations()
        orders=self.api.get_order(account=self.account)
        owner = getattr(getattr(self, 'kernel', None), 'simulation', None)
        proved_observations = []
        for observation in observations:
            item=orders[observation['order_id']]
            stamp=getattr(item,'insert_date_time',None)
            child, code = observation['child_order_id'], observation['contract_id']
            if getattr(item, 'is_error', None) is True:
                observation['rejected'] = True
            if (child in self._local_order_returns and not self.fault
                    and observation['status'] == 'ALIVE' and observation['reported_fill_qty'] == 0
                    and (stamp is None or type(stamp) is int and stamp == 0)
                    and getattr(item, '_this_session', False) is True
                    and not getattr(item, 'exchange_order_id', None)
                    and not observation.get('rejected')):
                # This is the SDK's local insert result. Keep the durable
                # reservation and wait for the original broker order facts.
                continue
            self._local_order_returns.discard(child)
            proved_observations.append(observation)
            try:
                if type(stamp) is not int:raise TraderError('E_FACT_BARRIER','Missing native order time')
                observation['order_day_evidence'] = (owner.native_day_proof(child, code, str(stamp)) if owner
                                                     else native_day(self.calendar, code, str(stamp)))
            except TraderError as error:observation['order_day_error']=error.code
            for fill in observation['fills']:
                try:
                    stamp = fill['source_time_ns']
                    proof = (owner.native_day_proof(child, code, stamp, fill=True) if owner
                             else native_day(self.calendar, code, stamp))
                    fill.update(trading_day=proof['trading_day'],native_day_evidence=proof)
                except TraderError as error:fill['native_day_error']=error.code
        return proved_observations

    def validate_send(self, request):
        del request
        raise TraderError('E_ONLINE_SCOPE', 'Standalone DSV execution must send through DsvSdkAdapter')

    def send(self, request):
        self.validate_send(request)

    def tick_records(self,code,*,after_id=None):
        serial=self.tick_serials[code]
        backfill=self._tick_backfill_serials.get(code)
        if (backfill is not None and self.api.is_serial_ready(backfill)
                and backfill.iloc[-1]['id']>=serial.iloc[-1]['id']):
            serial=self.tick_serials[code]=self._tick_backfill_serials.pop(code)
            after_id = None
        if not self.api.is_serial_ready(serial):
            trace = getattr(self, '_quote_trace', None)
            if trace is not None:
                trace.record('SDK_SERIAL_NOT_READY', contract_id=code, state=(self.source_epoch, after_id),
                             source_epoch=self.source_epoch, after_tick_id=after_id)
            return []
        self.subscription_ready_at.setdefault(code,self.clock.now())
        if after_id is not None:
            if is_pinned_tq_api(self.api) and type(serial).__module__ == 'tqsdk.objs_not_entity':
                # The pinned SDK puts each native ID into its corresponding
                # ascending slot, even when the slot's Tick is still missing.
                # Keep the boundary row so DsvFactFeed can check corrections.
                serial = serial.iloc[serial['id'].searchsorted(after_id):]
            else:
                serial = serial.loc[serial['id'] >= after_id]
        return serial.to_dict('records')

    def incremental_tick_records(self, code, after_id):
        """Include the accepted boundary row to detect corrections and gaps."""
        return self.tick_records(code, after_id=after_id)

    def latest_tick_record(self, code):
        serial = self.tick_serials[code]
        if self.api.is_serial_ready(serial):
            return serial.tail(1).to_dict('records')[0]

    def request_tick_backfill(self,code):
        """Refresh a gapped native serial through a new, bounded SDK request."""
        if not self.broker_connected or code in self._tick_backfill_pending:
            return
        now=time.monotonic()
        attempts=self._tick_backfill_attempts.get(code,0)
        if attempts>=4 or now<self._tick_backfill_after.get(code,0):
            return
        self._tick_backfill_attempts[code]=attempts+1
        self._tick_backfill_after[code]=now+10
        self._tick_backfill_pending.add(code)
        task=self._subscribe_tick_backfill(code,10000-attempts-1)
        try:self.api.create_task(task)
        except Exception:
            task.close()
            self._tick_backfill_pending.discard(code)

    async def _subscribe_tick_backfill(self,code,width):
        try:
            # The pinned SDK caches tick subscriptions by contract and width.
            # A distinct width requests a fresh native window on the same feed.
            self._tick_backfill_serials[code]=self.api.get_tick_serial(code,data_length=width)
        except Exception as error:
            logger.warning("Failed to subscribe tick backfill for %s (width=%s): %s", code, width, error)
        finally:
            self._tick_backfill_pending.discard(code)
