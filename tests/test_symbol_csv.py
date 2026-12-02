import csv
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from online_trader.configuration.baseline import load_confirmed_baseline
from online_trader.configuration.dsv import DsvProfile
from online_trader.configuration.symbol_csv import (HEADERS, ALIASES, MAX_CSV_BYTES,
    SymbolCsvError, import_symbols, load_symbols, export_symbols, resolve_contract)
from online_trader.errors import TraderError


def csv_bytes(rows, headers=HEADERS):
    text = StringIO(newline="")
    writer = csv.writer(text); writer.writerow(headers); writer.writerows(rows)
    return text.getvalue().encode("utf-8-sig")


ROW = ["白银", "ag2612", "0", "0", "0", "自动", "0.5", "0", "ag2702"]


class SymbolCsvTests(unittest.TestCase):
    def setUp(self):
        self.profile = load_confirmed_baseline()[0]
        self.original = self.profile.to_record()
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)

    def tearDown(self):
        self.assertEqual(self.profile.to_record(), self.original)
        self.temp.cleanup()

    def invalid(self, rows, *, headers=HEADERS, line=2, field=None):
        with self.assertRaises(SymbolCsvError) as caught:
            import_symbols(csv_bytes(rows, headers), self.profile)
        self.assertEqual(caught.exception.line, line)
        if field: self.assertEqual(caught.exception.field, field)
        return caught.exception

    def test_dsv_eight_column_excel_round_trip_preserves_symbols(self):
        from online_trader.configuration.symbol_xlsx import export_symbol_workbook, load_symbol_workbook

        path = self.root / "品种列表.xlsx"
        export_symbol_workbook(self.profile, path)
        self.assertEqual(load_symbol_workbook(path, self.profile).content_hash, self.profile.content_hash)
        with self.assertRaises(TraderError):
            export_symbol_workbook(self.profile, path)

    def test_excel_cells_with_formulas_do_not_update_the_symbol_preview(self):
        from io import BytesIO
        from zipfile import ZipFile
        from online_trader.configuration.symbol_xlsx import export_symbol_workbook, load_symbol_workbook

        template = self.root / "template.xlsx"
        export_symbol_workbook(self.profile, template)
        sheet_path = "xl/worksheets/sheet1.xml"
        buffer = BytesIO()
        with ZipFile(template) as source, ZipFile(buffer, "w") as modified:
            for name in source.namelist():
                payload = source.read(name)
                if name == sheet_path:
                    payload = payload.replace(b'<c r="C2" t="inlineStr" s="0">', b'<c r="C2" t="inlineStr" s="0"><f>1+1</f>')
                modified.writestr(name, payload)
        path = self.root / "invalid.xlsx"
        path.write_bytes(buffer.getvalue())
        with self.assertRaises(TraderError) as raised:
            load_symbol_workbook(path, self.profile)
        self.assertEqual(raised.exception.code, "E_SYMBOL_XLSX")

    def test_baseline_csv_roundtrip_includes_candidate_zero_and_dormant_values(self):
        target = self.root / "symbols.csv"
        export_symbols(self.profile, target)
        self.assertTrue(target.read_bytes().startswith(b"\xef\xbb\xbf"))
        candidate = load_symbols(target, self.profile)
        self.assertEqual(candidate.content_hash, self.profile.content_hash)
        self.assertEqual(candidate.to_record()["settings"]["symbols"][4]["code_new"], "SHFE.ag2702")

    def test_original_eight_chinese_columns_keep_existing_rollover_candidate(self):
        result = import_symbols(csv_bytes([ROW[:8]], HEADERS[:8]), self.profile)
        silver = result.to_record()["settings"]["symbols"][0]
        self.assertEqual(silver["code_new"], "SHFE.ag2702")
        self.assertEqual(silver["order_volume"], 0)
        self.assertEqual(silver["stop_offset"], "0")

    def test_explicit_empty_candidate_removes_only_preview_candidate(self):
        row = ROW.copy(); row[-1] = ""
        result = import_symbols(csv_bytes([row]), self.profile)
        self.assertNotIn("code_new", result.to_record()["settings"]["symbols"][0])

    def test_minimal_legacy_columns_have_only_documented_dsv_defaults(self):
        result = import_symbols(csv_bytes([ROW[:5]], HEADERS[:5]), self.profile)
        symbol = result.to_record()["settings"]["symbols"][0]
        self.assertEqual([symbol[k] for k in ("order_volume", "half_close_ratio", "hysteresis_points")], [0, "0.5", "0"])

    def test_english_columns_and_hyst_alias_fraction_units(self):
        headers = ["name", "code", "open_offset", "stop_offset", "profit_offset", "order_volume", "半仓%", "hyst_pts", "code_new"]
        row = ROW.copy(); row[6:8] = ["0", "0.125"]
        result = import_symbols(csv_bytes([row], headers), self.profile).to_record()["settings"]["symbols"][0]
        self.assertEqual(result["half_close_ratio"], "0")
        self.assertEqual(result["hysteresis_points"], "0.125")

    def test_merge_retains_order_and_other_sections_and_updates_matching_contract(self):
        row = ROW.copy(); row[2] = "12.123456789012"
        result = import_symbols(csv_bytes([row, ["铜", "cu2701", "10", "5", "20", "2", "0.5", "0", ""]]), self.profile, mode="merge")
        settings = result.to_record()["settings"]
        self.assertEqual(len(settings["symbols"]), 6)
        self.assertEqual(settings["symbols"][4]["open_offset"], "12.123456789012")
        self.assertEqual(settings["symbols"][-1]["code"], "SHFE.cu2701")
        for section in ("trade", "auto_offset", "schedule"): self.assertEqual(settings[section], self.original["settings"][section])

    def test_all_144_static_dsv_aliases_resolve_without_fuzzy_matching(self):
        self.assertEqual(len(ALIASES), 144)
        for alias, (exchange, product) in ALIASES.items():
            with self.subTest(alias=alias):
                if exchange == "CZCE":
                    self.assertEqual(resolve_contract(alias + "701"), f"{exchange}.{product}701")
                else:
                    with self.assertRaises(TraderError):
                        resolve_contract(alias + "701")
                expected_4digit = f"{exchange}.{product}701" if exchange == "CZCE" else f"{exchange}.{product}2701"
                self.assertEqual(resolve_contract(alias + "2701"), expected_4digit)

    def test_exchange_and_product_case_normalization(self):
        self.assertEqual(resolve_contract("shfe.AU2612"), "SHFE.au2612")
        self.assertEqual(resolve_contract("czce.ta701"), "CZCE.TA701")
        self.assertEqual(resolve_contract("PTA2701"), "CZCE.TA701")
        self.assertEqual(resolve_contract("CZCE.TA2701"), "CZCE.TA701")
        self.assertEqual(resolve_contract("沪深3002612"), "CFFEX.IF2612")
        self.assertEqual(resolve_contract("20号胶2612"), "INE.nr2612")

    def test_fully_qualified_future_product_requires_explicit_month(self):
        self.assertEqual(resolve_contract("SHFE.xyz2701"), "SHFE.xyz2701")
        for value in ("xyz2701", "SHFE.xyz", "SHFE.xyz2713"):
            with self.subTest(value=value), self.assertRaises(TraderError): resolve_contract(value)

    def test_main_contract_unknown_alias_and_wrong_exchange_refused(self):
        for value in ("白银", "ag", "ag主连", "KQ.m@SHFE.ag", "DCE.au2612", "UNKNOWN.ag2612", "ag2600", "ag2613", "ag12", "ag202611", "p2601x"):
            with self.subTest(value=value), self.assertRaises(TraderError): resolve_contract(value)

    def test_duplicate_normalized_contract_refuses_whole_batch(self):
        row = ROW.copy(); row[1] = "SHFE.AG2612"
        self.invalid([ROW, row], line=3, field="code")

    def test_later_bad_row_has_physical_line_and_no_partial_result(self):
        row = ROW.copy(); row[1] = "cu2701"; row[2] = "PRIVATE-BAD-VALUE"
        error = self.invalid([ROW, row], line=3, field="open_offset")
        self.assertNotIn("PRIVATE-BAD-VALUE", str(error))

    def test_negative_nan_infinity_scientific_empty_and_signed_zero_refused(self):
        for value in ("-1", "-0", "NaN", "Infinity", "1e3", "", "true", "+1", "1,000", "01", "1.0000000000001"):
            row = ROW.copy(); row[3] = value
            with self.subTest(value=value): self.invalid([row], field="stop_offset")

    def test_large_precise_decimal_does_not_round_through_float(self):
        row = ROW.copy(); row[2] = "123456789012345678.123456789012"
        result = import_symbols(csv_bytes([row]), self.profile).to_record()["settings"]["symbols"][0]
        self.assertEqual(result["open_offset"], row[2])

    def test_fraction_out_of_range_does_not_get_silently_reset(self):
        for value in ("50", "1.001", "-0.5"):
            row = ROW.copy(); row[6] = value
            with self.subTest(value=value): self.invalid([row])

    def test_volume_requires_bounded_integer_or_chinese_auto(self):
        for value in ("1.5", "1.0", "-1", "auto", "", "2147483648", "True"):
            row = ROW.copy(); row[5] = value
            with self.subTest(value=value): self.invalid([row])

    def test_missing_optional_column_differs_from_empty_cell(self):
        row = ROW.copy(); row[7] = ""
        self.invalid([row], field="hysteresis_points")

    def test_header_unknown_duplicate_alias_and_missing_required_refused(self):
        for headers in (list(HEADERS) + ["password"], list(HEADERS) + ["code"], HEADERS[1:]):
            with self.subTest(headers=headers): self.invalid([], headers=headers, line=1, field="header")

    def test_missing_and_extra_cells_and_blank_rows_are_errors(self):
        for row in (ROW[:-1], ROW + ["extra"], []):
            with self.subTest(row=row): self.invalid([row], field="row")

    def test_empty_and_header_only_csv_refused(self):
        for raw in (b"", csv_bytes([])):
            with self.subTest(raw=raw), self.assertRaises(SymbolCsvError): import_symbols(raw, self.profile)

    def test_utf8_size_and_broken_quoting_limits(self):
        for raw in (b"\xff", b"x" * (MAX_CSV_BYTES + 1), csv_bytes([]) + b'"unclosed'):
            with self.subTest(raw=raw[:20]), self.assertRaises(SymbolCsvError): import_symbols(raw, self.profile)

    def test_csv_batch_and_merge_capacity(self):
        rows = [
            ["测试品种", f"SHFE.z{chr(97 + index // 26)}{chr(97 + index % 26)}2701", "1", "1", "1", "0", "0.5", "0", ""]
            for index in range(65)
        ]
        self.invalid(rows, line=66, field="row")
        with self.assertRaises(SymbolCsvError): import_symbols(csv_bytes(rows[:64]), self.profile, mode="merge")

    def test_csv_formula_and_apostrophe_names_roundtrip_safely(self):
        for name in ("=SUM(1,2)", "+formula", "-formula", "@formula", "'name", " 铜 ", "  =formula"):
            record = self.profile.to_record(); record["settings"]["symbols"][0]["name"] = name
            profile = DsvProfile.from_record(record)
            path = self.root / f"{len(list(self.root.iterdir()))}.csv"
            export_symbols(profile, path)
            cells = list(csv.reader(StringIO(path.read_text("utf-8-sig"))))
            self.assertTrue(cells[1][0].startswith("'"))
            self.assertEqual(load_symbols(path, profile).content_hash, profile.content_hash)

    def test_invalid_mode_or_profile_rejected(self):
        for profile, mode in ((None, "replace"), (self.profile, "append"), (self.profile, [])):
            with self.assertRaises(TraderError): import_symbols(csv_bytes([ROW]), profile, mode=mode)

    def test_exclusive_export_never_overwrites(self):
        path = self.root / "symbols.csv"; path.write_bytes(b"preserve")
        with self.assertRaises(TraderError): export_symbols(self.profile, path)
        self.assertEqual(path.read_bytes(), b"preserve")

    def test_export_failure_and_missing_import_leave_no_partial_csv(self):
        path = self.root / "symbols.csv"
        with patch("online_trader.configuration.files.os.link", side_effect=OSError("Injected failure")):
            with self.assertRaises(TraderError): export_symbols(self.profile, path)
        self.assertFalse(path.exists()); self.assertEqual(list(self.root.iterdir()), [])
        with self.assertRaises(TraderError): load_symbols(path, self.profile)

    def test_extended_domestic_futures_and_future_product_normalization(self):
        from online_trader.configuration.instrument_rules import PRODUCT_EXCHANGES
        from online_trader.configuration.symbol_csv import ALL_ALIASES, PRODUCT_NAMES

        cases = (
            ("br2701", "SHFE.br2701", "丁二烯橡胶"),
            ("丁二烯橡胶2701", "SHFE.br2701", "丁二烯橡胶"),
            ("合成橡胶2701", "SHFE.br2701", "丁二烯橡胶"),
            ("ad2701", "SHFE.ad2701", "铸造铝合金"),
            ("op2701", "SHFE.op2701", "胶版印刷纸"),
            ("cm2705", "SHFE.cm2705", "瓦楞原纸"),
            ("wr2701", "SHFE.wr2701", "线材"),
            ("bz2701", "DCE.bz2701", "纯苯"),
            ("rr2701", "DCE.rr2701", "粳米"),
            ("fb2701", "DCE.fb2701", "纤维板"),
            ("bb2701", "DCE.bb2701", "胶合板"),
            ("pr2701", "CZCE.PR701", "瓶片"),
            ("pl2701", "CZCE.PL701", "丙烯"),
            ("so2705", "CZCE.SO705", "葵花籽油"),
            ("rs2701", "CZCE.RS701", "菜籽"),
            ("lr2701", "CZCE.LR701", "晚籼稻"),
            ("pt2706", "GFEX.pt2706", "铂"),
            ("pd2706", "GFEX.pd2706", "钯"),
            ("li2706", "GFEX.li2706", "氢氧化锂"),
            ("热轧卷板2701", "SHFE.hc2701", "热卷"),
            ("集运欧线2704", "INE.ec2704", "集运指数"),
            ("10年期国债2703", "CFFEX.T2703", "十年国债"),
        )
        for raw, expected, expected_name in cases:
            with self.subTest(raw=raw):
                resolved = resolve_contract(raw)
                self.assertEqual(resolved, expected)
                product_key = resolved.rstrip("0123456789")
                self.assertEqual(PRODUCT_NAMES[product_key], expected_name)
                exchange, product = product_key.split(".")
                self.assertEqual(PRODUCT_EXCHANGES[product.upper()], exchange)
        self.assertGreater(len(ALL_ALIASES), len(ALIASES))
        self.assertEqual(resolve_contract("shfe.ZZ2705"), "SHFE.zz2705")
        self.assertEqual(resolve_contract("czce.zz2705"), "CZCE.ZZ705")
        self.assertEqual(resolve_contract("cffex.zz2705"), "CFFEX.ZZ2705")
        for wrong in ("DCE.br2701", "SHFE.pt2706", "CZCE.bz701"):
            with self.subTest(wrong=wrong), self.assertRaises(TraderError):
                resolve_contract(wrong)

    def test_unified_contract_parser_rules_and_cross_module_consistency(self):
        from datetime import date
        from online_trader.configuration.instrument_identity import parse_contract
        from online_trader.configuration.instrument_rules import product_code
        from online_trader.configuration.rollover import contract_delivery_ym, future_product

        ref = date(2026, 12, 2)
        for invalid in ("SHFE.cu701", "GFEX.pt701", "CZCE.TA1701", "cu701", "pt701", "ta1701",
                        "DCE.br2701", "SHFE.pt2706", "CZCE.bz701"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(TraderError):
                    resolve_contract(invalid, today=ref)
                self.assertIsNone(parse_contract(invalid, today=ref))
                self.assertIsNone(future_product(invalid))
                self.assertIsNone(contract_delivery_ym(invalid, today=ref))
                self.assertIsNone(product_code(invalid))

        from online_trader.configuration.instrument_identity import filter_active_contracts, is_contract_expired
        self.assertTrue(is_contract_expired("CZCE.TA101", today=ref))
        self.assertEqual(filter_active_contracts(["CZCE.TA101", "CZCE.TA701"], today=ref), ["CZCE.TA701"])

        self.assertEqual(resolve_contract("CZCE.TA701", today=ref), "CZCE.TA701")
        self.assertEqual(resolve_contract("CZCE.TA2701", today=ref), "CZCE.TA701")
        self.assertEqual(contract_delivery_ym("CZCE.TA701", today=ref), (2027, 1))
        self.assertEqual(contract_delivery_ym("CZCE.TA2701", today=ref), (2027, 1))
        self.assertEqual(future_product("CZCE.TA701"), ("CZCE", "TA"))
        self.assertEqual(product_code("CZCE.TA701"), "TA")

        self.assertEqual(resolve_contract("SHFE.ZZ2705", today=ref), "SHFE.zz2705")
        parsed_unknown = parse_contract("SHFE.ZZ2705", today=ref)
        self.assertIsNotNone(parsed_unknown)
        self.assertEqual(parsed_unknown.code, "SHFE.zz2705")
        self.assertEqual(future_product("SHFE.ZZ2705"), ("SHFE", "zz"))
        self.assertIsNone(product_code("SHFE.ZZ2705"))

    def test_csv_and_xlsx_import_enforce_contract_expiry_and_horizon(self):
        from datetime import date
        from io import BytesIO
        from zipfile import ZipFile
        from online_trader.configuration.symbol_xlsx import export_symbol_workbook, load_symbol_workbook

        ref = date(2026, 12, 2)
        for bad_code in ("CZCE.TA101", "SHFE.cu2501"):
            row = ["白银", bad_code, "100", "15", "60", "自动", "50", "0", ""]
            with self.subTest(field="code", bad_code=bad_code), self.assertRaises(SymbolCsvError) as raised:
                import_symbols(csv_bytes([row]), self.profile, today=ref)
            self.assertEqual((raised.exception.line, raised.exception.field, raised.exception.reason),
                             (2, "code", "expired_contract"))

            row_new = ["白银", "SHFE.ag2701", "100", "15", "60", "自动", "50", "0", bad_code]
            with self.subTest(field="code_new", bad_code=bad_code), self.assertRaises(SymbolCsvError) as raised_new:
                import_symbols(csv_bytes([row_new]), self.profile, today=ref)
            self.assertEqual((raised_new.exception.line, raised_new.exception.field, raised_new.exception.reason),
                             (2, "code_new", "expired_contract"))

        template = self.root / "template_horizon.xlsx"
        export_symbol_workbook(self.profile, template)
        buffer = BytesIO()
        with ZipFile(template) as source, ZipFile(buffer, "w") as modified:
            for name in source.namelist():
                payload = source.read(name)
                if name == "xl/worksheets/sheet1.xml":
                    payload = payload.replace(b"SHFE.ag2612", b"CZCE.TA101", 1)
                modified.writestr(name, payload)
        bad_xlsx = self.root / "expired_horizon.xlsx"
        bad_xlsx.write_bytes(buffer.getvalue())
        with self.assertRaises(SymbolCsvError) as raised_xlsx:
            load_symbol_workbook(bad_xlsx, self.profile, today=ref)
        self.assertEqual((raised_xlsx.exception.line, raised_xlsx.exception.field, raised_xlsx.exception.reason),
                         (6, "code", "expired_contract"))
