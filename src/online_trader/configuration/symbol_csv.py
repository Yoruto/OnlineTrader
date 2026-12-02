"""Whole-batch DSV symbol CSV previews; no live contract discovery or activation."""

import csv
from decimal import Decimal, InvalidOperation
from io import StringIO
from pathlib import Path
import re

from online_trader.configuration.dsv import DsvProfile, MAX_SYMBOLS
from online_trader.configuration.files import publish_new_bytes
from online_trader.configuration.instrument_identity import (
    ALIASES,
    ALL_ALIASES,
    EXCHANGES,
    PRODUCT_NAMES,
    filter_active_contracts,
    future_product,
    resolve_contract,
    validate_configured_contract,
)
from online_trader.domain.values import decimal_text
from online_trader.errors import TraderError


MAX_CSV_BYTES = 262_144
FIELDS = ("name", "code", "open_offset", "stop_offset", "profit_offset", "order_volume",
          "half_close_ratio", "hysteresis_points", "code_new")
HEADERS = ("品种名", "合约代码", "开仓偏移", "止损偏移", "止盈偏移", "下单手数", "半仓比例", "滞回点", "候选换月合约")
_HEADERS = dict(zip(HEADERS, FIELDS)) | {key: key for key in FIELDS} | {"半仓%": "half_close_ratio", "hyst_pts": "hysteresis_points"}
_REQUIRED = frozenset(FIELDS[:5])
_DECIMALS = frozenset({"open_offset", "stop_offset", "profit_offset", "half_close_ratio", "hysteresis_points"})
_NUMBER = re.compile(r"(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,12})?\Z")


class SymbolCsvError(TraderError):
    def __init__(self, line, field, reason):
        self.line, self.field, self.reason = line, field, reason
        # Fixed field/reason identifiers only: do not echo untrusted cell contents.
        super().__init__("E_SYMBOL_CSV", f"CSV line {line}, field {field}: {reason}")


def match_contract_catalog(value, contracts, *, limit=100, today=None):
    """Filter an already-discovered futures catalog by code, product alias or Chinese name."""
    if type(value) is not str or not isinstance(contracts, (list, tuple)):
        return []

    term = value.strip().casefold()
    if not term:
        return []
    exchange_part, dot, tail = term.partition('.')
    raw_prefix = (tail if dot else term).rstrip('0123456789')
    num_part = (tail if dot else term)[len(raw_prefix):]
    alias = ALL_ALIASES.get(raw_prefix)
    if dot and alias is not None and exchange_part.upper() != alias[0]:
        alias = None
    matches = []
    for code in filter_active_contracts(contracts, today=today):
        product = future_product(code)
        if product is None:
            continue
        symbol = '.'.join(product)
        name = PRODUCT_NAMES.get(symbol, '').casefold()
        suffix = code[len(symbol):]
        if (term in code.casefold() or term in name
                or (alias == product and (not num_part or suffix.startswith(num_part) or suffix.endswith(num_part)))):
            matches.append(code)
        if len(matches) >= limit:
            break
    return matches


def suggest_contracts(value, contracts=None, *, limit=6, today=None):
    """Return up to ``limit`` matching contracts from an available catalog; never invent offline months."""
    if type(value) is not str or limit <= 0 or contracts is None:
        return [], False
    matched = match_contract_catalog(value, sorted(dict.fromkeys(contracts)), limit=limit, today=today)
    return matched, bool(matched)


def _number(value, line, field):
    if not _NUMBER.fullmatch(value):
        raise SymbolCsvError(line, field, "expected_nonnegative_decimal")
    try:
        return decimal_text(Decimal(value))
    except (TraderError, InvalidOperation):
        raise SymbolCsvError(line, field, "invalid_decimal") from None


def import_symbols(raw, profile, *, mode="replace", escaped_names=True, today=None):
    """Return a complete immutable preview or fail with a physical CSV line.

    Replace changes the list; merge updates matching codes and appends new ones.
    A missing legacy code_new column preserves that field on existing contracts.
    """
    if not isinstance(profile, DsvProfile) or type(mode) is not str or mode not in {"replace", "merge"}:
        raise TraderError("E_SYMBOL_CSV", "Expected validated preview and an explicit import mode")
    try:
        if type(raw) not in {str, bytes}:
            raise SymbolCsvError(1, "file", "expected_utf8_csv")
        text = raw.decode("utf-8-sig", "strict") if type(raw) is bytes else raw.removeprefix("\ufeff")
        if len(text.encode("utf-8")) > MAX_CSV_BYTES:
            raise SymbolCsvError(1, "file", "size_limit")
        reader = csv.reader(StringIO(text, newline=""), strict=True)
        header = next(reader, None)
        if not header:
            raise SymbolCsvError(1, "header", "missing_header")
        fields = [_HEADERS.get(value.strip()) for value in header]
        if None in fields or len(set(fields)) != len(fields) or not _REQUIRED <= set(fields):
            raise SymbolCsvError(1, "header", "unknown_duplicate_or_missing_columns")
        base = profile.to_record()
        existing = {row["code"]: row for row in base["settings"]["symbols"]}
        rows, seen = [], set()
        for cells in reader:
            line = reader.line_num
            if len(cells) != len(fields):
                raise SymbolCsvError(line, "row", "column_count")
            if len(rows) >= MAX_SYMBOLS:
                raise SymbolCsvError(line, "row", "symbol_limit")
            values = dict(zip(fields, cells))
            row = {}
            for field in ("name", "code"):
                value = values[field] if field == "name" else values[field].strip()
                if field == "name":
                    # A reversible apostrophe escape protects CSV opened in Excel.
                    rest = value[1:]
                    if escaped_names and value.startswith("'") and (rest[:1] in {"=", "+", "-", "@", "'"}
                            or rest != rest.strip()): value = rest
                    row[field] = value
                else:
                    try:
                        row[field] = validate_configured_contract(value, today=today)
                    except TraderError as error:
                        reason = "unresolved_explicit_contract" if error.code == "E_SYMBOL_CODE" else "expired_contract"
                        raise SymbolCsvError(line, field, reason) from None
            if row["code"] in seen:
                raise SymbolCsvError(line, "code", "duplicate_contract")
            seen.add(row["code"])
            for field in _DECIMALS:
                default = "0.5" if field == "half_close_ratio" else "0"
                row[field] = _number(values.get(field, default).strip(), line, field)
            volume = values.get("order_volume", "自动").strip()
            if volume == "自动": row["order_volume"] = 0
            elif re.fullmatch(r"0|[1-9][0-9]{0,9}", volume): row["order_volume"] = int(volume)
            else: raise SymbolCsvError(line, "order_volume", "expected_integer_or_auto")
            if "code_new" in values:
                if values["code_new"].strip():
                    try:
                        row["code_new"] = validate_configured_contract(values["code_new"].strip(), today=today)
                    except TraderError as error:
                        reason = "unresolved_explicit_contract" if error.code == "E_SYMBOL_CODE" else "expired_contract"
                        raise SymbolCsvError(line, "code_new", reason) from None
            elif row["code"] in existing and "code_new" in existing[row["code"]]:
                row["code_new"] = existing[row["code"]]["code_new"]
            # Validate each row in the existing complete profile for precise errors.
            trial = profile.to_record(); trial["settings"]["symbols"] = [row]
            try: row = DsvProfile.from_record(trial).to_record()["settings"]["symbols"][0]
            except TraderError: raise SymbolCsvError(line, "row", "invalid_symbol_values") from None
            rows.append(row)
        if not rows:
            raise SymbolCsvError(reader.line_num, "row", "empty_symbol_list")
        if mode == "merge":
            merged = dict(existing)
            merged.update({row["code"]: row for row in rows})
            rows = list(merged.values())
        if len(rows) > MAX_SYMBOLS:
            raise SymbolCsvError(reader.line_num, "row", "symbol_limit")
        base["settings"]["symbols"] = rows
        return DsvProfile.from_record(base)
    except (UnicodeError, csv.Error):
        raise SymbolCsvError(locals().get("reader").line_num if "reader" in locals() else 1, "file", "malformed_utf8_csv") from None


def load_symbols(path, profile, *, mode="replace", today=None):
    try:
        with Path(path).open("rb") as stream: raw = stream.read(MAX_CSV_BYTES + 1)
    except OSError as error:
        raise TraderError("E_SYMBOL_CSV_IO", "Cannot read the selected symbol CSV") from error
    return import_symbols(raw, profile, mode=mode, today=today)


def export_symbols(profile, path):
    if not isinstance(profile, DsvProfile):
        raise TraderError("E_SYMBOL_CSV", "Expected a validated parameter profile")
    stream = StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\r\n")
    writer.writerow(HEADERS)
    for row in profile.to_record()["settings"]["symbols"]:
        name = row["name"]
        if name[0] in "=+-@'" or name != name.strip(): name = "'" + name
        writer.writerow([name, row["code"], *(row[k] for k in FIELDS[2:5]), row["order_volume"],
                         row["half_close_ratio"], row["hysteresis_points"], row.get("code_new", "")])
    return publish_new_bytes(stream.getvalue().encode("utf-8-sig"), path)
