"""Finite, market-only SDK metadata acquisition after the user clicks Start.

The selected account supplies its TQ market credentials. An explicit local
TqSim is used only because TqApi requires an account object: this reader never
logs into SimNow/KQ trading or sends/cancels an order. Its calendar is SDK market
metadata, not cabinet-day reconciliation; the execution owner still performs
its own synchronization. No SDK import or credential read occurs on import.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from importlib.metadata import PackageNotFoundError, version
import re
import time
from typing import TYPE_CHECKING

from online_trader.domain.values import decimal_text, identifier
from online_trader.errors import TraderError
from online_trader.configuration.dsv import MAX_SYMBOLS
from online_trader.configuration.instrument_identity import parse_contract
from online_trader.configuration.rollover import expiry_date, filter_active_contracts, future_product
from online_trader.gateway.tqkq import number
from online_trader.scheduling.calendar import TradingCalendar
from online_trader.scheduling.clock import NS_PER_SECOND, quote_age_quality, quote_timestamp, sdk_deadline, source_age_ns, utc_text

if TYPE_CHECKING:
    from online_trader.accounts import StoredSimNowCredential


BEIJING = timezone(timedelta(hours=8))
POST_CLOSE_ROLLOVER_SECONDS = 20 * 3600  # 20:00:00 Beijing time
SDK_VERSION = '3.10.5'
OFFSET_MAX_QUOTE_AGE_NS = 15 * NS_PER_SECOND
OFFSET_MAX_QUOTE_LEAD_NS = 15 * NS_PER_SECOND
_CLOCK = re.compile(r'(\d{2}):([0-5]\d):([0-5]\d)\Z')


def _error(message, code='E_STARTUP_METADATA'):
    raise TraderError(code, message) from None


class OffsetQuoteTimeError(TraderError):
    def __init__(self, quality):
        self.quality = quality
        super().__init__('E_OFFSET_QUOTE_TIME', '振幅报价时间未通过核对。')


def _utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _get(value, key, default=None):
    return value.get(key, default) if hasattr(value, 'get') else getattr(value, key, default)


def _sdk_factory(auth, *, deadline, account=None):
    try:
        if version('tqsdk') != SDK_VERSION:
            _error('启动需要已核验的行情组件。', 'E_DEPENDENCY')
    except PackageNotFoundError:
        _error('未找到启动所需行情组件。', 'E_DEPENDENCY')
    from contextlib import redirect_stderr, redirect_stdout
    import io

    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        from tqsdk import TqApi, TqAuth, TqSim

    class ReadOnlyApi(TqApi):
        def wait_update(self, deadline=None, **kwargs):
            remaining = self._metadata_deadline - time.monotonic()
            if remaining <= 0:
                return False
            limit = time.time() + remaining
            return super().wait_update(deadline=min(deadline, limit) if deadline is not None else limit, **kwargs)

        def insert_order(self, *args, **kwargs):
            _error('只读连接不能下单。', 'E_READ_ONLY')

        def cancel_order(self, *args, **kwargs):
            _error('只读连接不能撤单。', 'E_READ_ONLY')

    # Set the deadline before TqApi's synchronous initialization starts.
    api = ReadOnlyApi.__new__(ReadOnlyApi)
    api._metadata_deadline = deadline
    try:
        ReadOnlyApi.__init__(api, account=TqSim() if account is None else account,
                             auth=TqAuth(auth['username'], auth['password']),
                             debug=False, web_gui=False, disable_print=True)
    except BaseException:
        # Some SDK setup failures happen before its own cleanup try/finally.
        try:
            api.close()
        except Exception:
            pass
        raise
    return api


def _periods(value, *, night):
    if not isinstance(value, (list, tuple)) or len(value) > 12 or (not value and not night):
        _error('行情服务尚未提供完整交易时段。', 'E_CALENDAR_INCOMPLETE')
    result = []
    for pair in value:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            _error('行情交易时段格式不完整。', 'E_CALENDAR_INCOMPLETE')
        seconds = []
        for clock in pair:
            match = _CLOCK.fullmatch(clock) if type(clock) is str else None
            if match is None:
                _error('行情交易时段格式不完整。', 'E_CALENDAR_INCOMPLETE')
            hours, minutes, secs = map(int, match.groups())
            if not (18 <= hours < 48 if night else 0 <= hours < 24):
                _error('行情交易时段超出支持范围。', 'E_CALENDAR_INCOMPLETE')
            seconds.append(hours * 3600 + minutes * 60 + secs)
        if seconds[0] >= seconds[1] or (result and seconds[0] < result[-1][1]):
            _error('行情交易时段不连续或重叠。', 'E_CALENDAR_INCOMPLETE')
        result.append(tuple(seconds))
    return result


def _calendar_dates(raw, start, end):
    records = raw.to_dict('records') if hasattr(raw, 'to_dict') else raw
    if not isinstance(records, list):
        _error('交易日历数据未就绪。', 'E_CALENDAR_INCOMPLETE')
    result = {}
    for row in records:
        value = row.get('date') if isinstance(row, dict) else None
        if isinstance(value, datetime):
            value = value.date()
        if type(value) is str:
            try:
                value = date.fromisoformat(value)
            except ValueError:
                value = None
        if type(value) is not date or type(row.get('trading')) is not bool or value in result:
            _error('交易日历数据不完整。', 'E_CALENDAR_INCOMPLETE')
        result[value] = row['trading']
    expected = {start + timedelta(days=i) for i in range((end - start).days + 1)}
    if set(result) != expected:
        _error('行情日历没有覆盖所需日期。', 'E_CALENDAR_INCOMPLETE')
    return result


def day_rollover_cutoff(trading_day, *, day_close_seconds=0):
    """Return the Beijing-time rollover boundary for a trading day (at least 20:00)."""
    return datetime.combine(trading_day, datetime.min.time(), BEIJING) + timedelta(
        seconds=max(int(day_close_seconds or 0), POST_CLOSE_ROLLOVER_SECONDS)
    )


def build_metadata(calendar_dates, quote_records, contracts, *, now, provider):
    """Build only one supported cabinet-day plan from explicit SDK evidence.

    SDK date flags do not state special holiday-night arrangements. Rather than
    invent those, a weekday holiday gap is rejected. Ordinary consecutive days
    and Friday-to-Monday night sessions use the source's actual trading dates.
    """
    if now.tzinfo is None:
        _error('启动时间必须包含时区。')
    local = now.astimezone(BEIJING)
    instruments, schedules, invalid = {}, {}, []
    for code in contracts:
        quote = quote_records[code]
        if _get(quote, 'expired') is not False:
            invalid.append(f'{code}（已到期或状态尚未确认）')
            continue
        if _get(quote, 'ins_class') != 'FUTURE':
            invalid.append(f'{code}（不是已确认的期货合约）')
            continue
        if _get(quote, 'instrument_id') != code:
            invalid.append(f'{code}（行情返回的合约身份不符）')
            continue
        try:
            multiplier = Decimal(str(_get(quote, 'volume_multiple')))
        except InvalidOperation:
            multiplier = Decimal('NaN')
        if not multiplier.is_finite() or not 0 < multiplier <= 1_000_000_000 or multiplier != multiplier.to_integral_value():
            invalid.append(f'{code}（合约乘数尚未确认）')
            continue
        periods = _get(quote, 'trading_time')
        day = _periods(_get(periods, 'day'), night=False)
        night = _periods(_get(periods, 'night'), night=True)
        instruments[code] = {'multiplier': decimal_text(multiplier)}
        schedules[code] = {'day': day, 'night': night}
    if invalid:
        detail = '、'.join(invalid)
        _error(f'以下合约校验未通过：{detail}。请在“策略参数”中修改或移除后再启动。', 'E_INVALID_CONTRACT')
    days = sorted(day for day, trading in calendar_dates.items() if trading)
    candidates = [day for day in days if any(
        day_rollover_cutoff(day, day_close_seconds=periods['day'][-1][1]) > local
        for periods in schedules.values())]
    if not candidates:
        _error('未取得下一交易日的完整日历。', 'E_CALENDAR_INCOMPLETE')
    target = candidates[0]
    prior = next((day for day in reversed(days) if day < target), None)
    if prior is None:
        _error('未取得上一完整交易日。', 'E_CALENDAR_INCOMPLETE')
    gap = [prior + timedelta(days=i) for i in range(1, (target - prior).days)]
    holiday_gap = any(day.weekday() < 5 and not calendar_dates[day] for day in gap)
    if holiday_gap and local.date() < target and any(schedules[code]['night'] for code in contracts):
        _error('节假日前后的夜盘安排尚未确认，请等待完整交易时段资料。', 'E_CALENDAR_INCOMPLETE')
    session_kinds = (('day', target),) if holiday_gap else (('night', prior), ('day', target))
    rows, opened, closed = [], [], []
    for code in contracts:
        sessions = []
        for kind, actual in session_kinds:
            periods = schedules[code][kind]
            midnight = datetime.combine(actual, datetime.min.time(), BEIJING)
            for index, (start, end) in enumerate(periods):
                begin = midnight + timedelta(seconds=start)
                finish = midnight + timedelta(seconds=end)
                sessions.append({'session_id': f'{target.isoformat()}-{kind}-{index}',
                                 'trading_day': target.isoformat(), 'open_utc': _utc(begin),
                                 'close_utc': _utc(finish), 'is_opening_session': index == 0,
                                 'force_close_at_end': index == len(periods) - 1})
                opened.append(begin - timedelta(seconds=300) if index == 0 else begin)
                closed.append(finish)
        rows.append({'contract_id': code, 'sessions': sessions})
    rollover_end = day_rollover_cutoff(target)
    coverage_end = max(max(closed), rollover_end) + timedelta(seconds=1)
    calendar = {'schema_version': 'TRADING_CALENDAR/1', 'calendar_id': 'desktop-sdk-' + target.isoformat(),
                'calendar_version': f'tqsdk-{SDK_VERSION}', 'complete': True,
                'coverage_from_utc': _utc(min([local, *opened])),
                'coverage_to_utc': _utc(coverage_end), 'contracts': rows}
    TradingCalendar.from_record(calendar)
    return {'provider': provider, 'trading_day': target.isoformat(), 'last_completed_day': prior.isoformat(),
            'calendar': calendar, 'instruments': instruments, 'observed_at_utc': _utc(now),
            'source': f'TqSdk {SDK_VERSION} get_trading_calendar + quote.trading_time; market metadata, not cabinet reconciliation'}


def read_metadata(credential_reference, contracts, *, now=None, timeout_seconds=60, sdk_factory=None, quote_preview=False):
    """Read market metadata and close its session before returning.

    ``timeout_seconds`` bounds SDK update waits. The SDK's synchronous account
    authentication and calendar HTTP requests have their own 30-second timeouts
    and may overrun that update budget; elapsed time is checked before accepting
    metadata. No result obtained after the budget is accepted.
    A caller requiring a hard process deadline must supervise this child process.
    """
    if not isinstance(contracts, (list, tuple)) or not 1 <= len(contracts) <= MAX_SYMBOLS or len(set(contracts)) != len(contracts):
        _error('启动品种列表无效。')
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        _error('启动时间必须包含时区。')
    today = instant.astimezone(BEIJING).date()
    for code in contracts:
        identifier(code)
        parsed = parse_contract(code, today=today)
        if parsed is None or parsed.code != code:
            _error('启动需要明确的期货合约代码。')

    def read(api, deadline, provider):
        quotes = {}
        for code in contracts:
            try:
                quotes[code] = api.get_quote(code)
            except TraderError:
                raise
            except TimeoutError:
                _error(f'读取合约 {code} 行情资料超时，请检查行情连接后重试。', 'E_STARTUP_METADATA_TIMEOUT')
            except (ConnectionError, OSError):
                _error(f'读取合约 {code} 行情资料时连接失败，请检查行情网络后重试。', 'E_STARTUP_METADATA')
            except Exception:
                if time.monotonic() >= deadline:
                    _error('读取启动资料超时，请检查行情连接。', 'E_STARTUP_METADATA_TIMEOUT')
                _error(f'合约 {code} 不存在或无法识别，请在“策略参数”中检查合约代码。', 'E_INVALID_CONTRACT')
        if quote_preview:
            return quote_reference(api, quotes, deadline)
        local_day = instant.astimezone(BEIJING).date()
        start, end = local_day - timedelta(days=20), local_day + timedelta(days=20)
        raw = api.get_trading_calendar(start, end)
        if time.monotonic() >= deadline:
            _error('读取启动资料超时，请检查行情连接。', 'E_STARTUP_METADATA_TIMEOUT')
        dates = _calendar_dates(raw, start, end)
        return build_metadata(dates, quotes, contracts, now=instant, provider=provider)

    return _read_market(credential_reference, read, timeout_seconds=timeout_seconds, sdk_factory=sdk_factory)


def _read_market(credential_reference, read, *, timeout_seconds, sdk_factory):
    from online_trader.accounts import StoredCredential, StoredSimNowCredential
    if type(credential_reference) not in (StoredCredential, StoredSimNowCredential):
        _error('行情查询需要所选账号的本地凭据引用。', 'E_CREDENTIALS')
    if type(timeout_seconds) not in (int, float) or not 1 <= timeout_seconds <= 180:
        _error('启动资料等待期限无效。')
    store = credential_reference.store
    row = store.get(credential_reference.account_id)
    if store.read()['selected_id'] != row['account_id']:
        _error('所选账号已经改变，请重新启动。', 'E_SCOPE')
    secrets = credential_reference.resolve()
    auth = ({'username': secrets['kq_username'], 'password': secrets['kq_password']}
            if row['provider'] == 'TQ_SIMNOW' else secrets)
    deadline = time.monotonic() + timeout_seconds
    api = None
    try:
        api = (sdk_factory or _sdk_factory)(auth, deadline=deadline)
        if time.monotonic() >= deadline:
            _error('读取启动资料超时，请检查行情连接。', 'E_STARTUP_METADATA_TIMEOUT')
        result = read(api, deadline, row['provider'])
        if time.monotonic() >= deadline:
            _error('读取行情资料超时，请检查行情连接。', 'E_STARTUP_METADATA_TIMEOUT')
        if store.read()['selected_id'] != row['account_id']:
            _error('所选账号已经改变，请重新查询。', 'E_SCOPE')
        return result
    except TraderError:
        raise
    except Exception as exc:
        error = TraderError('E_STARTUP_METADATA', '读取行情资料失败，请检查行情连接。')
        error.cause_type = type(exc).__name__
        error.cause_detail = f'{type(exc).__name__}: {exc}'
        raise error from None
    finally:
        secrets = auth = None
        if api is not None:
            try:
                api.close()
            except Exception:
                _error('行情资料连接未正常关闭，启动已停止。', 'E_STARTUP_METADATA_CLOSE')


def read_startup_metadata(store, account_id, contracts, **kwargs):
    return read_metadata(store.credential_reference(account_id), contracts, **kwargs)


def read_contract_catalog(store, account_id, *, timeout_seconds=30, sdk_factory=None):
    """Query active (non-expired) FUTURE contracts using the selected market identity."""
    def read(api, deadline, provider):
        try:
            raw_quotes = api.query_quotes(ins_class='FUTURE', expired=False)
        except TypeError:
            raw_quotes = api.query_quotes(ins_class='FUTURE')
        contracts = filter_active_contracts(raw_quotes)
        if len(contracts) > 20_000:
            _error('返回的期货合约目录超过可读取范围。', 'E_CONTRACT_CATALOG')
        return contracts

    return _read_market(store.credential_reference(account_id), read, timeout_seconds=timeout_seconds,
                        sdk_factory=sdk_factory)


def quote_reference(api, quotes, deadline):
    """Sample the selected and main contracts on the market-only connection."""
    main_refs, resolved = {}, {}
    for code in quotes:
        product = future_product(code)
        if product is not None:
            if product not in main_refs:
                main_refs[product] = api.get_quote(f'KQ.m@{product[0]}.{product[1]}')
            resolved[code] = main_refs[product]

    def wait(ready, seconds):
        end = min(deadline, time.monotonic() + seconds)
        while not ready() and time.monotonic() < end:
            api.wait_update(deadline=time.time()+min(0.3, max(0, end-time.monotonic())))

    def has_price(quote):
        value = number(_get(quote, 'last_price'))
        return value is not None and Decimal(value) > 0

    wait(lambda: all(has_price(quote) for quote in quotes.values()), 5)
    main_quotes = {}
    for code, reference in resolved.items():
        main = _get(reference, 'underlying_symbol')
        if isinstance(main,str) and future_product(main) == future_product(code):
            main_quotes[code] = (main, api.get_quote(main))
    wait(lambda: all(expiry_date(_get(quote,'expire_datetime')) is not None for _,quote in main_quotes.values()), 4)
    rows = []
    for code, quote in quotes.items():
        main, main_quote = main_quotes.get(code, (None, {}))
        expires = expiry_date(_get(main_quote,'expire_datetime'))
        fields = {name:number(_get(quote, source)) for name,source in (
            ('last','last_price'),('margin','margin'),('volume_multiple','volume_multiple'),
        ('commission','commission'),('price_tick','price_tick'))}
        rows.append(fields | {'contract_id':code, 'source_time_utc':_get(quote,'datetime'),
            'main_contract':main,'main_expiry_date':expires.isoformat() if expires else None,
            'main_last':number(_get(main_quote,'last_price')), 'ready':has_price(quote)})
    if time.monotonic() >= deadline:
        _error('读取行情超时。', 'E_STARTUP_METADATA_TIMEOUT')
    return rows


def read_market_trading_days(credential_reference: 'StoredSimNowCredential', start: date, end: date) -> tuple[str, ...]:
    """Fetch trading dates through the existing read-only market connection."""
    def read(api, _deadline, _provider):
        dates = _calendar_dates(api.get_trading_calendar(start, end), start, end)
        return tuple(day.isoformat() for day, trading in sorted(dates.items()) if trading)

    return _read_market(credential_reference, read, timeout_seconds=45, sdk_factory=None)


def read_offset_inputs(credential_reference, profile, formula, *, as_of_date=None, now=None,
                       timeout_seconds=45, sdk_factory=None):
    """Read DSV calculation inputs from the existing market-only SDK path."""
    from online_trader.configuration.offsets import formula_source
    from online_trader.gateway.daily_facts import native_daily_rows

    settings = profile.to_record()['settings']
    symbols = settings['symbols']
    if not symbols:
        _error('请先在策略参数里添加合约。', 'E_OFFSET')
    series = {symbol['code']: formula_source(formula, symbol['name'], symbol['code'])[1] for symbol in symbols}

    def read(api, deadline, provider):
        quotes = {code: api.get_quote(code) for code in series}
        current = now or datetime.now(timezone.utc)
        day = current.astimezone(BEIJING).date()
        start, end = day - timedelta(days=20), day + timedelta(days=20)
        dates = _calendar_dates(api.get_trading_calendar(start, end), start, end)
        metadata = build_metadata(dates, quotes, list(series), now=current, provider=provider)
        cutoff, last = metadata['trading_day'], metadata['last_completed_day']
        if as_of_date and cutoff != as_of_date:
            _error('填写的截止交易日与当前行情交易日不一致。', 'E_OFFSET_DAY')
        calendar = TradingCalendar.from_record(metadata['calendar'])
        if not all(calendar.query(code, _utc(current))['is_trading'] for code in series):
            _error('所选合约不在共同交易时段。', 'E_OFFSET_SESSION')
        serials = {identity: api.get_kline_serial(identity, 86400, data_length=120)
                   for identity in sorted(set(series.values()))}
        quality = {}
        rejected = {}
        missing_daily = False
        while time.monotonic() < deadline:
            ranges = {}
            rejected = {}
            missing_daily = False
            instant = now or datetime.now(timezone.utc)
            for code, quote in quotes.items():
                period = calendar.query(code, _utc(instant))
                if not period['is_trading'] or period['trading_day'] != cutoff:
                    _error('行情取数未在同一交易时段完成。', 'E_OFFSET_SESSION')
                raw_time = _get(quote, 'datetime')
                if not raw_time:
                    rejected[code] = {'reason': 'QUOTE_UNAVAILABLE', 'source_age_raw_ns': None}
                    continue
                try:
                    source = quote_timestamp(raw_time, BEIJING)
                except (OverflowError, ValueError):
                    rejected[code] = {'reason': 'QUOTE_TIMESTAMP_INVALID', 'source_age_raw_ns': None}
                    continue
                age = source_age_ns(instant, source, raw_time)
                age_quality, reason = quote_age_quality(age)
                quality[code] = {'source_time_raw': raw_time, 'source_time_utc': utc_text(source),
                                 'source_age_raw_ns': str(age), 'age_quality': age_quality, 'reason': reason}
                source_period = calendar.query(code, utc_text(source))
                reject_reason = None
                if source_period['session'] != period['session']:
                    reject_reason = 'QUOTE_SESSION_MISMATCH'
                elif age > OFFSET_MAX_QUOTE_AGE_NS:
                    reject_reason = 'QUOTE_TOO_OLD'
                elif age < -OFFSET_MAX_QUOTE_LEAD_NS:
                    reject_reason = 'QUOTE_TOO_FAR_AHEAD'
                if reject_reason:
                    rejected[code] = quality[code] | {'reason': reject_reason}
                    continue
                high = number(_get(quote, 'highest'))
                low = number(_get(quote, 'lowest'))
                if high is not None and low is not None and 0 < Decimal(low) <= Decimal(high):
                    ranges[code] = decimal_text(Decimal(high) - Decimal(low))
            if len(ranges) == len(series):
                try:
                    daily, _ = native_daily_rows(api, serials, cutoff, last)
                except TraderError as error:
                    if error.code != 'E_NOT_READY':
                        raise
                    missing_daily = True
                else:
                    return {'as_of_date': cutoff, 'last_completed_day': last,
                            'daily_rows': [row for row in daily if row['date'] < cutoff],
                            'realized_ranges': ranges, 'quote_time_quality': quality}
            api.wait_update(deadline=sdk_deadline(min(.3, max(0, deadline-time.monotonic()))))
        if rejected:
            raise OffsetQuoteTimeError(rejected)
        if missing_daily:
            _error('所需的已完成日线尚未同步。', 'E_OFFSET_DAILY_NOT_READY')
        _error('当前振幅尚未同步，请检查行情后重试。', 'E_OFFSET_INPUTS')

    return _read_market(credential_reference, read, timeout_seconds=timeout_seconds, sdk_factory=sdk_factory)
