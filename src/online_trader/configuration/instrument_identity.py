"""Unified futures instrument identity registry and contract code parser."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import re
from types import MappingProxyType

from online_trader.errors import TraderError


CHINA_TIME = timezone(timedelta(hours=8))

# Data facts from DSV SYMBOL_ALIAS, gui.py 3060-3130; source fingerprint in
# docs/parameter-workspace-contract.md. These aliases are not a contract catalog.
_GROUPS = (
    ('SHFE', 'cu', '铜', 'CU'), ('SHFE', 'al', '铝', 'AL'), ('SHFE', 'zn', '锌', 'ZN'),
    ('SHFE', 'pb', '铅', 'PB'), ('SHFE', 'ni', '镍', 'NI'), ('SHFE', 'sn', '锡', 'SN'),
    ('SHFE', 'au', '黄金', 'AU'), ('SHFE', 'ag', '白银', 'AG'), ('SHFE', 'rb', '螺纹钢', '螺纹', 'RB'),
    ('SHFE', 'hc', '热卷', 'HC'), ('SHFE', 'bu', '沥青', 'BU'), ('SHFE', 'fu', '燃料油', 'FU'),
    ('SHFE', 'ru', '橡胶', 'RU'), ('SHFE', 'sp', '纸浆', 'SP'), ('SHFE', 'ss', '不锈钢', 'SS'),
    ('SHFE', 'ao', '氧化铝', 'AO'), ('DCE', 'a', '豆一', 'A'), ('DCE', 'b', '豆二', 'B'),
    ('DCE', 'm', '豆粕', 'M'), ('DCE', 'y', '豆油', 'Y'), ('DCE', 'p', '棕榈油', '棕榈', 'P'),
    ('DCE', 'c', '玉米', 'C'), ('DCE', 'cs', '淀粉', 'CS'), ('DCE', 'jd', '鸡蛋', 'JD'),
    ('DCE', 'lh', '生猪', 'LH'), ('DCE', 'l', '塑料', 'L'), ('DCE', 'v', 'PVC', 'V'),
    ('DCE', 'pp', '聚丙烯', 'PP'), ('DCE', 'eg', '乙二醇', 'EG'), ('DCE', 'eb', '苯乙烯', 'EB'),
    ('DCE', 'pg', '液化石油气', 'PG'), ('DCE', 'j', '焦炭', 'J'), ('DCE', 'jm', '焦煤', 'JM'),
    ('DCE', 'i', '铁矿石', 'I'), ('DCE', 'lg', '原木', 'LG'),
    ('CZCE', 'TA', 'PTA', '精对苯二甲酸', 'TA'), ('CZCE', 'OI', '菜油', '菜籽油', 'OI'),
    ('CZCE', 'SR', '白糖', 'SR'), ('CZCE', 'CF', '棉花', 'CF'), ('CZCE', 'CY', '棉纱', 'CY'),
    ('CZCE', 'MA', '甲醇', 'MA'), ('CZCE', 'FG', '玻璃', 'FG'), ('CZCE', 'SA', '纯碱', 'SA'),
    ('CZCE', 'ZC', '动力煤', 'ZC'), ('CZCE', 'RM', '菜粕', 'RM'), ('CZCE', 'AP', '苹果', 'AP'),
    ('CZCE', 'CJ', '红枣', 'CJ'), ('CZCE', 'PK', '花生', 'PK'), ('CZCE', 'SF', '硅铁', 'SF'),
    ('CZCE', 'SM', '锰硅', 'SM'), ('CZCE', 'UR', '尿素', 'UR'), ('CZCE', 'PF', '短纤', 'PF'),
    ('CZCE', 'SH', '烧碱', 'SH'), ('CZCE', 'PX', '对二甲苯', 'PX'),
    ('CFFEX', 'IF', '沪深300', 'IF'), ('CFFEX', 'IH', '上证50', 'IH'),
    ('CFFEX', 'IC', '中证500', 'IC'), ('CFFEX', 'IM', '中证1000', 'IM'),
    ('CFFEX', 'T', '十年国债', 'T'), ('CFFEX', 'TF', '五年国债', 'TF'),
    ('CFFEX', 'TS', '二年国债', 'TS'), ('CFFEX', 'TL', '三十国债', 'TL'),
    ('INE', 'sc', '原油', 'SC'), ('INE', 'nr', '20号胶', 'NR'), ('INE', 'lu', '低硫燃油', 'LU'),
    ('INE', 'bc', '国际铜', 'BC'), ('INE', 'ec', '集运指数', 'EC'),
    ('GFEX', 'si', '工业硅', 'SI'), ('GFEX', 'lc', '碳酸锂', 'LC'), ('GFEX', 'ps', '多晶硅', 'PS'),
)

# Extended domestic futures varieties legally listed across China's 6 futures
# exchanges (SHFE / DCE / CZCE / CFFEX / INE / GFEX), kept separate from the
# original 144-entry DSV static alias baseline (_GROUPS / ALIASES).
_EXTENDED_GROUPS = (
    # SHFE (上期所)
    ('SHFE', 'wr', '线材', 'WR'),
    ('SHFE', 'br', '丁二烯橡胶', '合成橡胶', 'BR'),
    ('SHFE', 'ad', '铸造铝合金', '铝合金', 'AD'),
    ('SHFE', 'op', '胶版印刷纸', '胶版纸', 'OP'),
    ('SHFE', 'cm', '瓦楞原纸', 'CM'),
    # DCE (大商所)
    ('DCE', 'rr', '粳米', 'RR'),
    ('DCE', 'fb', '纤维板', 'FB'),
    ('DCE', 'bb', '胶合板', 'BB'),
    ('DCE', 'bz', '纯苯', 'BZ'),
    # CZCE (郑商所)
    ('CZCE', 'PR', '瓶片', 'PR'),
    ('CZCE', 'PL', '丙烯', 'PL'),
    ('CZCE', 'SO', '葵花籽油', 'SO'),
    ('CZCE', 'RS', '菜籽', '油菜籽', 'RS'),
    ('CZCE', 'WH', '强麦', 'WH'),
    ('CZCE', 'PM', '普麦', 'PM'),
    ('CZCE', 'RI', '早籼稻', 'RI'),
    ('CZCE', 'JR', '粳稻', 'JR'),
    ('CZCE', 'LR', '晚籼稻', 'LR'),
    # GFEX (广期所)
    ('GFEX', 'pt', '铂', 'PT'),
    ('GFEX', 'pd', '钯', 'PD'),
    ('GFEX', 'li', '氢氧化锂', 'LI'),
)

_EXTRA_ALIASES = (
    ('SHFE', 'hc', '热轧卷板'),
    ('SHFE', 'ru', '天然橡胶'),
    ('SHFE', 'bu', '石油沥青'),
    ('DCE', 'cs', '玉米淀粉'),
    ('DCE', 'l', '聚乙烯'),
    ('DCE', 'v', '聚氯乙烯'),
    ('CZCE', 'RM', '菜籽粕'),
    ('INE', 'lu', '低硫燃料油'),
    ('INE', 'ec', '集运欧线', '欧线'),
    ('CFFEX', 'T', '10年国债', '10年期国债'),
    ('CFFEX', 'TF', '5年国债', '5年期国债'),
    ('CFFEX', 'TS', '2年国债', '2年期国债'),
    ('CFFEX', 'TL', '30年国债', '30年期国债'),
)

_ALL_GROUPS = _GROUPS + _EXTENDED_GROUPS
EXCHANGES = frozenset(row[0] for row in _ALL_GROUPS)
_UPPERCASE_PRODUCT_EXCHANGES = frozenset({'CFFEX', 'CZCE'})
ALIASES = MappingProxyType(
    {name.casefold(): (exchange, product) for exchange, product, *names in _GROUPS for name in names}
)
ALL_ALIASES = MappingProxyType(
    {name.casefold(): (exchange, product) for exchange, product, *names in _ALL_GROUPS for name in names}
    | {name.casefold(): (exchange, product) for exchange, product, *names in _EXTRA_ALIASES for name in names}
)
PRODUCT_NAMES = MappingProxyType({f'{exchange}.{product}': names[0] for exchange, product, *names in _ALL_GROUPS})
PRODUCT_EXCHANGES = MappingProxyType({product.upper(): exchange for exchange, product in ALL_ALIASES.values()})

_QUALIFIED_CONTRACT = re.compile(r'([A-Za-z]{2,8})\.([A-Za-z]{1,16})([0-9]{3,4})\Z')


@dataclass(frozen=True)
class ParsedContract:
    """Normalized identity and delivery year-month for a futures contract."""

    exchange: str
    product: str
    year: int
    month: int
    code: str


def normalize_product(exchange: str, raw_product: str) -> str:
    """Normalize a futures product code according to its exchange casing rule."""
    return raw_product.upper() if exchange in _UPPERCASE_PRODUCT_EXCHANGES else raw_product.lower()


def _infer_czce_year(y_digit: int, reference: date) -> int:
    base = (reference.year // 10) * 10 + y_digit
    candidates = (base - 10, base, base + 10)
    return min(candidates, key=lambda candidate: (abs(candidate - reference.year), candidate < reference.year))


def resolve_delivery_ym(exchange: str, digits: str, *, today: date | None = None) -> tuple[int, int] | None:
    """Validate exchange-specific YYMM/YMM month digits and return ``(year, month)``."""
    if not digits.isascii() or not digits.isdecimal():
        return None
    month = int(digits[-2:])
    if not 1 <= month <= 12:
        return None
    reference = today or datetime.now(CHINA_TIME).date()
    if exchange == 'CZCE':
        if len(digits) == 3:
            return _infer_czce_year(int(digits[0]), reference), month
        if len(digits) == 4:
            explicit_year = 2000 + int(digits[:2])
            # Refuse 4-digit CZCE years that would silently shift decade when folded to YMM.
            if explicit_year != _infer_czce_year(int(digits[1]), reference):
                return None
            return explicit_year, month
        return None
    if len(digits) != 4:
        return None
    return 2000 + int(digits[:2]), month


def _format_contract(exchange: str, product: str, digits: str) -> str:
    month_code = digits[-3:] if exchange == 'CZCE' and len(digits) == 4 else digits
    return f'{exchange}.{product}{month_code}'


def parse_contract(code: str, *, today: date | None = None) -> ParsedContract | None:
    """Parse an exchange-qualified futures contract code using exchange month rules."""
    if not isinstance(code, str):
        return None
    match = _QUALIFIED_CONTRACT.fullmatch(code)
    if match is None:
        return None
    exchange = match.group(1).upper()
    if exchange not in EXCHANGES:
        return None
    raw_product, digits = match.group(2), match.group(3)
    ym = resolve_delivery_ym(exchange, digits, today=today)
    if ym is None:
        return None
    product = normalize_product(exchange, raw_product)
    expected_exchange = PRODUCT_EXCHANGES.get(product.upper())
    if expected_exchange is not None and expected_exchange != exchange:
        return None
    year, month = ym
    return ParsedContract(
        exchange=exchange,
        product=product,
        year=year,
        month=month,
        code=_format_contract(exchange, product, digits),
    )


def future_product(code: str) -> tuple[str, str] | None:
    """Return the normalized ``(exchange, product)`` pair of a valid futures contract."""
    parsed = parse_contract(code)
    return (parsed.exchange, parsed.product) if parsed is not None else None


def contract_delivery_ym(code: str, *, today: date | None = None) -> tuple[int, int] | None:
    """Return ``(year, month)`` for a valid dated futures contract, or ``None``."""
    parsed = parse_contract(code, today=today)
    return (parsed.year, parsed.month) if parsed is not None else None


def is_contract_expired(code: str, *, today: date | None = None) -> bool:
    """Return ``True`` when ``code`` is an invalid or past-delivery futures contract."""
    reference = today or datetime.now(CHINA_TIME).date()
    ym = contract_delivery_ym(code, today=reference)
    if ym is None:
        return True
    year, month = ym
    if (year, month) < (reference.year, reference.month):
        return True
    if year > reference.year + 2:
        return True
    return False


def filter_active_contracts(contracts: object, *, today: date | None = None) -> list[str]:
    """Return deduplicated, syntactically valid, non-expired dated futures contracts."""
    if not contracts:
        return []
    reference = today or datetime.now(CHINA_TIME).date()
    return sorted({
        code for code in contracts
        if isinstance(code, str) and not is_contract_expired(code, today=reference)
    })


def resolve_contract(value: str, *, today: date | None = None) -> str:
    """Resolve a DSV alias or exchange-qualified code with explicit month; never infer main."""
    if type(value) is not str:
        raise TraderError('E_SYMBOL_CODE', 'Expected an explicit contract code')
    exchange_raw, dot, tail = value.partition('.')
    code = tail if dot else value
    # Chinese aliases can contain digits (20号胶, 沪深300), so try each explicit
    # suffix length against the complete alias rather than splitting at first digit.
    matches: set[str] = set()
    for size in (3, 4):
        alias, month = code[:-size], code[-size:]
        resolved = ALL_ALIASES.get(alias.casefold())
        if resolved is None:
            continue
        exchange, product = resolved
        if dot and exchange_raw.upper() != exchange:
            continue
        if resolve_delivery_ym(exchange, month, today=today) is None:
            continue
        matches.add(_format_contract(exchange, product, month))
    if len(matches) == 1:
        return matches.pop()
    # Future products remain possible only with a fully qualified, explicit code.
    if dot:
        parsed = parse_contract(value, today=today)
        if parsed is not None and parsed.product.casefold() not in ALL_ALIASES:
            return parsed.code
    raise TraderError('E_SYMBOL_CODE', 'Use an exchange-qualified contract or a DSV alias with an explicit month')


def validate_configured_contract(value: str, *, today: date | None = None) -> str:
    """Resolve and validate that a configured contract is not expired or outside valid horizon."""
    code = resolve_contract(value, today=today)
    if is_contract_expired(code, today=today):
        raise TraderError('E_SYMBOL_EXPIRED', f'Contract {code} is expired or outside valid delivery horizon')
    return code
