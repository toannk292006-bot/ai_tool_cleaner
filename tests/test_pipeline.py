"""Automated unit and integration tests for Ops AI Data Cleaner."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

from app import CleanerHTTPHandler
from src import ai_classifier
from src.cleaner import clean_dataset, normalize_date, normalize_phone, parse_vnd_number
from src.io_handler import read_xlsx_bytes, to_csv_bytes, to_xlsx_bytes
from src.pipeline import DEFAULT_MASTER_PATH, export_outputs, run_pipeline_from_file, run_pipeline_from_table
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

    def test_all_data_folder_files_complete_without_timeout(self) -> None:
        data_dir = os.path.join(BASE_DIR, "data")
        master_files = [
            os.path.join(data_dir, name)
            for name in ("master_products.csv", "master_products_large.csv", "master_products_200.csv")
        ]
        for mf in master_files:
            self.assertTrue(os.path.exists(mf), f"Missing master file: {mf}")

        order_files = sorted(
            os.path.join(data_dir, name)
            for name in os.listdir(data_dir)
            if name.endswith((".csv", ".xlsx")) and not name.startswith("master_products")
        )
        self.assertGreaterEqual(len(order_files), 6)

        def fast_gemini_urlopen(req, timeout=45.0):
            payload = json.loads(req.data.decode("utf-8"))
            self.assertEqual(
                payload["generationConfig"]["thinkingConfig"],
                {"thinkingLevel": "MINIMAL"},
            )
            prompt_text = payload["contents"][0]["parts"][0]["text"]
            input_json = prompt_text.split("Input:", 1)[1]
            items = json.loads(input_json)
            resp_body = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "results": [
                                                {
                                                    "id": item["id"],
                                                    "ai_category": "Hỏi thông tin giao hàng",
                                                    "ai_priority": "Medium",
                                                    "ai_action": "Kiểm tra đơn hàng",
                                                }
                                                for item in items
                                            ]
                                        },
                                        ensure_ascii=False,
                                    )
                                }
                            ]
                        }
                    }
                ]
            }
            return TestAiClassifierBatching._fake_http_response(resp_body)

        master_200 = os.path.join(data_dir, "master_products_200.csv")
        with patch.object(ai_classifier.urllib.request, "urlopen", side_effect=fast_gemini_urlopen):
            for order_path in order_files:
                t0 = time.perf_counter()
                result = run_pipeline_from_file(
                    order_path,
                    master_path=master_200,
                    ai_provider="gemini",
                    api_key="AIza-test",
                )
                csv_bytes = to_csv_bytes(result["headers"], result["rows"])
                xlsx_bytes = to_xlsx_bytes(
                    result["headers"],
                    result["rows"],
                    summary_rows=result["summary_sheet_rows"],
                )
                elapsed = time.perf_counter() - t0
                summary = result["summary"]
                self.assertEqual(summary["ai_mode"], "gemini_api", f"Unexpected fallback for {order_path}: {summary['ai_error']}")
                self.assertEqual(summary["ai_error"], "")
                self.assertGreater(summary["final_row_count"], 0)
                self.assertGreater(len(csv_bytes), 0)
                self.assertGreater(len(xlsx_bytes), 0)
                self.assertLess(elapsed, 10.0, f"{order_path} took too long: {elapsed:.2f}s")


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


class TestAiClassifierBatching(unittest.TestCase):
    def test_1000_rows_deduplicated_chunked_and_concurrent(self) -> None:
        # 1,000 rows with 100 unique notes (each repeated 10 times)
        rows = [{"customer_note": f"Ghi chú đơn số {i % 100}"} for i in range(1000)]
        call_sizes: list[int] = []
        active_calls = 0
        max_concurrent_seen = 0
        lock = threading.Lock()

        def fake_gemini(items: list[dict[str, str]], api_key: str, timeout: float = 30.0):
            nonlocal active_calls, max_concurrent_seen
            with lock:
                call_sizes.append(len(items))
                active_calls += 1
                max_concurrent_seen = max(max_concurrent_seen, active_calls)
            time.sleep(0.04)
            with lock:
                active_calls -= 1
            return [
                {
                    "id": item["id"],
                    "ai_category": "Hỏi thông tin giao hàng",
                    "ai_priority": "Medium",
                    "ai_action": f"Xử lý {item['note']}",
                }
                for item in items
            ]

        with patch.object(ai_classifier, "_call_gemini_api", side_effect=fake_gemini):
            enriched, meta = ai_classifier.enrich_with_ai_classification(
                rows,
                provider="gemini",
                api_key="test-key",
                batch_size=25,
                max_workers=4,
            )

        self.assertEqual(meta["ai_mode"], "gemini_api")
        self.assertEqual(meta["ai_error"], "")
        self.assertEqual(meta["unique_notes_count"], 100)
        self.assertEqual(meta["batches_total"], 4)
        self.assertEqual(meta["batches_succeeded"], 4)
        self.assertEqual(meta["batches_failed"], 0)
        self.assertEqual(sorted(call_sizes), [25, 25, 25, 25])
        self.assertGreaterEqual(max_concurrent_seen, 2)
        self.assertEqual(len(enriched), 1000)
        self.assertTrue(all(r["ai_category"] == "Hỏi thông tin giao hàng" for r in enriched))
        self.assertEqual(enriched[0]["ai_action"], enriched[100]["ai_action"])

    def test_retries_transient_429_and_recovers(self) -> None:
        rows = [{"customer_note": f"Note {i}"} for i in range(5)]
        attempts = 0

        def flaky_openai(items: list[dict[str, str]], api_key: str):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise urllib.error.HTTPError(
                    url="https://api.openai.com/v1/chat/completions",
                    code=429,
                    msg="Too Many Requests",
                    hdrs=None,  # type: ignore[arg-type]
                    fp=io.BytesIO(b""),
                )
            return [
                {
                    "id": item["id"],
                    "ai_category": "Tư vấn / Mua thêm",
                    "ai_priority": "Low",
                    "ai_action": "Tư vấn thêm",
                }
                for item in items
            ]

        with patch.object(ai_classifier, "_call_openai_api", side_effect=flaky_openai), \
             patch.object(ai_classifier.time, "sleep", return_value=None):
            enriched, meta = ai_classifier.enrich_with_ai_classification(
                rows,
                provider="openai",
                api_key="test-key",
                batch_size=10,
                max_retries=2,
            )

        self.assertEqual(attempts, 2)
        self.assertEqual(meta["ai_mode"], "openai_api")
        self.assertTrue(all(r["ai_category"] == "Tư vấn / Mua thêm" for r in enriched))

    def test_non_retryable_401_fails_fast_to_offline(self) -> None:
        rows = [{"customer_note": f"Xuất hóa đơn VAT {i}"} for i in range(6)]
        calls = 0

        def unauthorized_gemini(items: list[dict[str, str]], api_key: str):
            nonlocal calls
            calls += 1
            raise urllib.error.HTTPError(
                url="https://generativelanguage.googleapis.com",
                code=401,
                msg="Unauthorized",
                hdrs=None,  # type: ignore[arg-type]
                fp=io.BytesIO(b""),
            )

        with patch.object(ai_classifier, "_call_gemini_api", side_effect=unauthorized_gemini):
            enriched, meta = ai_classifier.enrich_with_ai_classification(
                rows,
                provider="gemini",
                api_key="bad-key",
                batch_size=3,
                max_workers=1,
                max_retries=2,
            )

        # Should not retry 401 and should stop remaining chunk once fatal_event is set
        self.assertEqual(calls, 1)
        self.assertEqual(meta["ai_mode"], "offline_fallback")
        self.assertIn("401", meta["ai_error"])
        self.assertEqual(enriched[0]["ai_category"], "Yêu cầu hóa đơn / Thay đổi đơn")

    def test_partial_batch_failure_preserves_succeeded_batches(self) -> None:
        rows = [{"customer_note": f"Ghi chú {i}"} for i in range(6)]
        # Make batch 0 fail persistently while batch 1 succeeds
        def partial_gemini(items: list[dict[str, str]], api_key: str):
            if any(item["id"] == "0" for item in items):
                raise TimeoutError("timed out")
            return [
                {
                    "id": item["id"],
                    "ai_category": "Khiếu nại / Lỗi sản phẩm",
                    "ai_priority": "High",
                    "ai_action": "Gọi CSKH ngay",
                }
                for item in items
            ]

        with patch.object(ai_classifier, "_call_gemini_api", side_effect=partial_gemini), \
             patch.object(ai_classifier.time, "sleep", return_value=None):
            enriched, meta = ai_classifier.enrich_with_ai_classification(
                rows,
                provider="gemini",
                api_key="test-key",
                batch_size=3,
                max_workers=2,
                max_retries=1,
            )

        self.assertEqual(meta["ai_mode"], "gemini_api_partial")
        self.assertEqual(meta["batches_total"], 2)
        self.assertEqual(meta["batches_succeeded"], 1)
        self.assertEqual(meta["batches_failed"], 1)
        self.assertIn("1/2 batch lỗi", meta["ai_error"])
        # First 3 rows fell back to offline, last 3 rows got LLM output
        self.assertEqual(enriched[0]["ai_category"], "Ghi chú bình thường")
        self.assertEqual(enriched[3]["ai_category"], "Khiếu nại / Lỗi sản phẩm")

    def test_1000_row_full_pipeline_end_to_end(self) -> None:
        headers = ["order_id", "order_date", "customer_name", "phone", "email", "sku", "quantity", "unit_price", "total_amount", "customer_note"]
        raw_rows = [
            {
                "order_id": f"DH{2000 + i}",
                "order_date": "2026-11-01",
                "customer_name": "Nguyen Van A",
                "phone": "0987654321",
                "email": "a@example.com",
                "sku": "SP001",
                "quantity": "1",
                "unit_price": "1850000",
                "total_amount": "1850000",
                "customer_note": f"Khách hỏi đơn {i}" if i % 2 == 0 else "Xuất hóa đơn VAT",
            }
            for i in range(1000)
        ]

        def fast_gemini(items: list[dict[str, str]], api_key: str):
            return [
                {
                    "id": item["id"],
                    "ai_category": "Yêu cầu hóa đơn / Thay đổi đơn" if "VAT" in item["note"] else "Hỏi thông tin giao hàng",
                    "ai_priority": "Medium",
                    "ai_action": "Xử lý nhanh",
                }
                for item in items
            ]

        with patch.object(ai_classifier, "_call_gemini_api", side_effect=fast_gemini):
            result = run_pipeline_from_table(
                headers,
                raw_rows,
                master_catalog={"SP001": {"product_name": "SP", "unit_price": 1850000}},
                ai_provider="gemini",
                api_key="test-key",
            )

        summary = result["summary"]
        self.assertEqual(summary["final_row_count"], 1000)
        self.assertEqual(summary["ai_mode"], "gemini_api")
        # 500 unique "Khách hỏi đơn X" + 1 unique "Xuất hóa đơn VAT" = 501 unique notes -> 11 batches of 50
        self.assertEqual(summary["ai_batches"]["unique_notes"], 501)
        self.assertEqual(summary["ai_batches"]["total"], 11)
        self.assertEqual(summary["ai_batches"]["succeeded"], 11)

    def test_total_timeout_deadline_cuts_off_slow_calls(self) -> None:
        rows = [{"customer_note": f"Ghi chú chậm {i}"} for i in range(6)]

        def slow_gemini(items: list[dict[str, str]], api_key: str):
            time.sleep(0.5)
            return [
                {
                    "id": item["id"],
                    "ai_category": "Tư vấn / Mua thêm",
                    "ai_priority": "Low",
                    "ai_action": "Xử lý",
                }
                for item in items
            ]

        t0 = time.perf_counter()
        with patch.object(ai_classifier, "_call_gemini_api", side_effect=slow_gemini):
            enriched, meta = ai_classifier.enrich_with_ai_classification(
                rows,
                provider="gemini",
                api_key="test-key",
                batch_size=3,
                max_workers=2,
                total_timeout=0.12,
            )
        elapsed = time.perf_counter() - t0

        self.assertLess(elapsed, 0.4)
        self.assertEqual(meta["ai_mode"], "offline_fallback")
        self.assertIn("Vượt quá thời gian tổng", meta["ai_error"])
        self.assertEqual(len(enriched), 6)

    def test_auto_provider_detects_openai_key_prefix(self) -> None:
        rows = [{"customer_note": "Cần xuất hóa đơn VAT"}]
        called_model = ""

        def fake_openai(items: list[dict[str, str]], api_key: str, model: str = ""):
            nonlocal called_model
            called_model = model
            return [
                {
                    "id": item["id"],
                    "ai_category": "Yêu cầu hóa đơn / Thay đổi đơn",
                    "ai_priority": "Medium",
                    "ai_action": "Xuất VAT",
                }
                for item in items
            ]

        with patch.object(ai_classifier, "_call_openai_api", side_effect=fake_openai):
            enriched, meta = ai_classifier.enrich_with_ai_classification(
                rows,
                provider="auto",
                api_key="sk-test-123",
                model="gpt-4o-mini",
            )

        self.assertEqual(meta["ai_mode"], "openai_api")
        self.assertEqual(called_model, "gpt-4o-mini")
        self.assertEqual(enriched[0]["ai_category"], "Yêu cầu hóa đơn / Thay đổi đơn")

    @staticmethod
    def _fake_http_response(body: dict) -> object:
        class _FakeResp:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def read(self) -> bytes:
                return self._data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return _FakeResp(json.dumps(body).encode("utf-8"))

    def test_gemini_retries_without_thinking_config_if_400_unsupported(self) -> None:
        sent_payloads: list[dict] = []

        def fake_urlopen(req, timeout=20.0):
            payload = json.loads(req.data.decode("utf-8"))
            sent_payloads.append(payload)
            if "thinkingConfig" in payload["generationConfig"]:
                raise urllib.error.HTTPError(
                    url=req.full_url,
                    code=400,
                    msg="Bad Request",
                    hdrs=None,  # type: ignore[arg-type]
                    fp=io.BytesIO(b'{"error":{"message":"Unknown name thinkingConfig"}}'),
                )
            body = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "results": [
                                                {
                                                    "id": "0",
                                                    "ai_category": "Ghi chú bình thường",
                                                    "ai_priority": "Low",
                                                    "ai_action": "Lưu ý đóng gói",
                                                }
                                            ]
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            }
            return self._fake_http_response(body)

        with patch.object(ai_classifier.urllib.request, "urlopen", side_effect=fake_urlopen):
            results = ai_classifier._call_gemini_api(
                [{"id": "0", "note": "Giao giờ hành chính"}],
                "AIza-test",
                model="gemini-2.0-flash",
            )

        self.assertEqual(len(sent_payloads), 2)
        self.assertIn("thinkingConfig", sent_payloads[0]["generationConfig"])
        self.assertNotIn("thinkingConfig", sent_payloads[1]["generationConfig"])
        self.assertEqual(results[0]["ai_category"], "Ghi chú bình thường")

    def test_gemini_3_uses_minimal_thinking_level_and_skips_thought_parts(self) -> None:
        sent_payloads: list[dict] = []

        def fake_urlopen(req, timeout=45.0):
            sent_payloads.append(json.loads(req.data.decode("utf-8")))
            body = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "thinking..."},
                                {
                                    "text": json.dumps(
                                        {
                                            "results": [
                                                {
                                                    "id": "0",
                                                    "ai_category": "Ghi chú bình thường",
                                                    "ai_priority": "Low",
                                                    "ai_action": "Lưu ý đóng gói",
                                                }
                                            ]
                                        }
                                    )
                                },
                            ]
                        }
                    }
                ]
            }
            return self._fake_http_response(body)

        with patch.object(ai_classifier.urllib.request, "urlopen", side_effect=fake_urlopen):
            results = ai_classifier._call_gemini_api(
                [{"id": "0", "note": "Giao giờ hành chính"}],
                "AIza-test",
                model="gemini-3.6-flash",
            )

        self.assertEqual(len(sent_payloads), 1)
        self.assertEqual(
            sent_payloads[0]["generationConfig"]["thinkingConfig"],
            {"thinkingLevel": "MINIMAL"},
        )
        self.assertEqual(results[0]["ai_category"], "Ghi chú bình thường")

    def test_gemini_3_falls_back_from_minimal_to_low_if_400_rejects_minimal(self) -> None:
        sent_payloads: list[dict] = []

        def fake_urlopen(req, timeout=45.0):
            payload = json.loads(req.data.decode("utf-8"))
            sent_payloads.append(payload)
            if payload["generationConfig"].get("thinkingConfig", {}).get("thinkingLevel") == "MINIMAL":
                raise urllib.error.HTTPError(
                    url=req.full_url,
                    code=400,
                    msg="Bad Request",
                    hdrs=None,  # type: ignore[arg-type]
                    fp=io.BytesIO(b'{"error":{"message":"Thinking level MINIMAL is not supported"}}'),
                )
            body = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "results": [
                                                {
                                                    "id": "0",
                                                    "ai_category": "Hỏi thông tin giao hàng",
                                                    "ai_priority": "Medium",
                                                    "ai_action": "Tra mã vận đơn",
                                                }
                                            ]
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            }
            return self._fake_http_response(body)

        with patch.object(ai_classifier.urllib.request, "urlopen", side_effect=fake_urlopen):
            results = ai_classifier._call_gemini_api(
                [{"id": "0", "note": "Khi nào giao tới?"}],
                "AIza-test",
                model="gemini-3.6-pro",
            )

        self.assertEqual(len(sent_payloads), 2)
        self.assertEqual(
            sent_payloads[0]["generationConfig"]["thinkingConfig"],
            {"thinkingLevel": "MINIMAL"},
        )
        self.assertEqual(
            sent_payloads[1]["generationConfig"]["thinkingConfig"],
            {"thinkingLevel": "LOW"},
        )
        self.assertEqual(results[0]["ai_category"], "Hỏi thông tin giao hàng")

    def test_timeout_splits_large_chunk_and_recovers(self) -> None:
        rows = [{"customer_note": f"Ghi chú dài {i}"} for i in range(24)]
        seen_sizes: list[int] = []

        def size_sensitive_gemini(items: list[dict[str, str]], api_key: str, timeout: float = 45.0):
            seen_sizes.append(len(items))
            if len(items) > 12:
                raise TimeoutError("The read operation timed out")
            return [
                {
                    "id": item["id"],
                    "ai_category": "Ghi chú bình thường",
                    "ai_priority": "Low",
                    "ai_action": "Xử lý bình thường",
                }
                for item in items
            ]

        with patch.object(ai_classifier, "_call_gemini_api", side_effect=size_sensitive_gemini):
            enriched, meta = ai_classifier.enrich_with_ai_classification(
                rows,
                provider="gemini",
                api_key="AIza-test",
                batch_size=50,
                total_timeout=10.0,
            )

        self.assertEqual(meta["ai_mode"], "gemini_api")
        self.assertEqual(meta["ai_error"], "")
        self.assertEqual(meta["batches_total"], 1)
        self.assertEqual(meta["batches_succeeded"], 1)
        self.assertEqual(meta["batches_failed"], 0)
        self.assertEqual(sorted(seen_sizes), [12, 12, 24])
        self.assertEqual(len(enriched), 24)
        self.assertTrue(all(r["ai_category"] == "Ghi chú bình thường" for r in enriched))


if __name__ == "__main__":
    unittest.main()
