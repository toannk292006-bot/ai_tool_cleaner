"""Automated unit and integration tests for Ops AI Data Cleaner."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest

from app import CleanerHTTPHandler
from src.cleaner import clean_dataset, normalize_date, normalize_phone, parse_vnd_number
from src.io_handler import read_xlsx_bytes, to_csv_bytes, to_xlsx_bytes
from src.pipeline import DEFAULT_MASTER_PATH, export_outputs, run_pipeline_from_file
from src.quality_checker import build_master_catalog

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE_CSV = os.path.join(BASE_DIR, "data", "sample_orders_dirty.csv")


class TestCleanerRules(unittest.TestCase):
    def test_rejects_files_without_recognized_headers(self) -> None:
        with self.assertRaisesRegex(ValueError, "Không nhận diện được cột"):
            clean_dataset(["unrelated"], [{"unrelated": "value"}])

    def test_normalize_date_formats_and_invalid(self) -> None:
        self.assertEqual(normalize_date("01/11/2026"), ("2026-11-01", True, True))
        self.assertEqual(normalize_date("2026-11-02"), ("2026-11-02", False, True))
        self.assertEqual(normalize_date("06.11.2026"), ("2026-11-06", True, True))
        # Feb 31 is invalid calendar date
        val, fixed, valid = normalize_date("31/02/2026")
        self.assertEqual(val, "31/02/2026")
        self.assertFalse(fixed)
        self.assertFalse(valid)

    def test_normalize_phone_vn(self) -> None:
        self.assertEqual(normalize_phone("+84 987 654 321"), ("0987654321", True, True))
        self.assertEqual(normalize_phone("0912.345.678"), ("0912345678", True, True))
        self.assertEqual(normalize_phone("84909888777"), ("0909888777", True, True))
        _, _, valid = normalize_phone("12345")
        self.assertFalse(valid)

    def test_parse_vnd_number(self) -> None:
        self.assertEqual(parse_vnd_number("1.850.000đ")[0], 1850000)
        self.assertEqual(parse_vnd_number("1290k")[0], 1290000)
        self.assertEqual(parse_vnd_number("1,850,000")[0], 1850000)
        self.assertEqual(parse_vnd_number("190.000 VND")[0], 190000)
        self.assertEqual(parse_vnd_number("-1")[0], -1)

    def test_master_catalog_accepts_vietnamese_headers_and_rejects_invalid_schema(self) -> None:
        catalog = build_master_catalog(
            ["Mã SP", "Tên Sản Phẩm", "Đơn Giá"],
            [{"Mã SP": "sp001", "Tên Sản Phẩm": "Sản phẩm", "Đơn Giá": "1.850.000đ"}],
        )
        self.assertEqual(catalog["SP001"]["unit_price"], 1850000)

        with self.assertRaisesRegex(ValueError, "Bảng giá cần có cột"):
            build_master_catalog(["product"], [{"product": "Sản phẩm"}])


class TestCsvExport(unittest.TestCase):
    def test_formula_like_text_is_exported_as_text_without_changing_numbers(self) -> None:
        data = to_csv_bytes(
            ["note", "amount"],
            [{"note": " =HYPERLINK(\"https://example.invalid\")", "amount": -12}],
        ).decode("utf-8-sig")
        self.assertIn("' =HYPERLINK", data)
        self.assertIn("-12", data)


class TestPipelineAndXlsxRoundTrip(unittest.TestCase):
    def test_full_pipeline_on_sample_data(self) -> None:
        result = run_pipeline_from_file(
            SAMPLE_CSV,
            master_path=DEFAULT_MASTER_PATH,
            ai_provider="offline",
        )
        summary = result["summary"]
        rows = result["rows"]

        # 15 raw rows, 1 duplicate (DH1001) removed -> 14 rows
        self.assertEqual(summary["raw_row_count"], 15)
        self.assertEqual(summary["duplicates_removed"], 1)
        self.assertEqual(summary["final_row_count"], 14)

        by_id = {r["order_id"]: r for r in rows}

        # DH1003 has wrong total_amount (2 * 1,290,000 != 2,500,000) and invalid email
        self.assertEqual(by_id["DH1003"]["qc_status"], "NEEDS_REVIEW")
        self.assertIn("Lệch thành tiền", by_id["DH1003"]["qc_notes"])
        self.assertIn("Email sai định dạng", by_id["DH1003"]["qc_notes"])

        # DH1006 has wrong date (31/02/2026) and price mismatch with master catalog
        self.assertEqual(by_id["DH1006"]["qc_status"], "NEEDS_REVIEW")
        self.assertIn("Ngày đặt không hợp lệ", by_id["DH1006"]["qc_notes"])
        self.assertIn("Đơn giá lệch bảng giá gốc", by_id["DH1006"]["qc_notes"])

        # DH1008 has unknown SKU SP999
        self.assertEqual(by_id["DH1008"]["qc_status"], "NEEDS_REVIEW")
        self.assertIn("SP999", by_id["DH1008"]["qc_notes"])

        # DH1009 has negative quantity (-1)
        self.assertEqual(by_id["DH1009"]["qc_status"], "NEEDS_REVIEW")
        self.assertIn("Số lượng bất thường", by_id["DH1009"]["qc_notes"])

        # DH1011 is clean
        self.assertEqual(by_id["DH1011"]["qc_status"], "OK")
        self.assertEqual(by_id["DH1011"]["ai_category"], "Tư vấn / Mua thêm")

        # DH1002 had messy phone/price/name -> auto-fixed & AI flagged High priority
        self.assertEqual(by_id["DH1002"]["qc_status"], "AUTO_FIXED")
        self.assertEqual(by_id["DH1002"]["phone"], "0987654321")
        self.assertEqual(by_id["DH1002"]["unit_price"], 1850000)
        self.assertEqual(by_id["DH1002"]["ai_priority"], "High")

    def test_xlsx_export_and_reimport_round_trip(self) -> None:
        result = run_pipeline_from_file(
            SAMPLE_CSV,
            master_path=DEFAULT_MASTER_PATH,
            ai_provider="offline",
        )
        xlsx_bytes = to_xlsx_bytes(
            result["headers"],
            result["rows"],
            summary_rows=result["summary_sheet_rows"],
        )
        headers, parsed_rows = read_xlsx_bytes(xlsx_bytes)
        self.assertEqual(headers, result["headers"])
        self.assertEqual(len(parsed_rows), len(result["rows"]))
        self.assertEqual(parsed_rows[0]["order_id"], "DH1001")

    def test_cli_export_files(self) -> None:
        result = run_pipeline_from_file(
            SAMPLE_CSV,
            master_path=DEFAULT_MASTER_PATH,
            ai_provider="offline",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path, xlsx_path = export_outputs(result, tmpdir, base_name="test_out")
            self.assertTrue(os.path.exists(csv_path))
            self.assertTrue(os.path.exists(xlsx_path))
            self.assertGreater(os.path.getsize(csv_path), 100)
            self.assertGreater(os.path.getsize(xlsx_path), 500)


class _DummyHandler(CleanerHTTPHandler):
    """Minimal harness to test HTTP handler methods without binding a TCP socket."""

    def __init__(self, method: str, path: str, body: bytes = b"") -> None:
        self.path = path
        self.command = method
        self.headers = {"Content-Length": str(len(body))}
        self.rfile = io.BytesIO(body)
        self.wfile = io.BytesIO()
        self.status_code = 0
        self.resp_headers: dict[str, str] = {}

    def send_response(self, code: int, message: str | None = None) -> None:
        self.status_code = code

    def send_header(self, keyword: str, value: str) -> None:
        self.resp_headers[keyword] = value

    def end_headers(self) -> None:
        pass


class TestWebHandler(unittest.TestCase):
    def test_index_sample_and_download(self) -> None:
        h_index = _DummyHandler("GET", "/")
        h_index.do_GET()
        self.assertEqual(h_index.status_code, 200)
        self.assertIn("Ops AI Data Cleaner", h_index.wfile.getvalue().decode("utf-8"))

        h_sample = _DummyHandler("POST", "/api/sample", b'{"ai_provider":"offline"}')
        h_sample.do_POST()
        self.assertEqual(h_sample.status_code, 200)
        payload = json.loads(h_sample.wfile.getvalue().decode("utf-8"))
        self.assertEqual(payload["summary"]["final_row_count"], 14)

        token = payload["token"]
        h_dl = _DummyHandler("GET", f"/api/download?token={token}&fmt=xlsx")
        h_dl.do_GET()
        self.assertEqual(h_dl.status_code, 200)
        headers, rows = read_xlsx_bytes(h_dl.wfile.getvalue())
        self.assertEqual(headers, payload["headers"])
        self.assertEqual(len(rows), 14)


if __name__ == "__main__":
    unittest.main()
