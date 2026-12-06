"""End-to-end automation pipeline orchestrating cleaning, QC, AI tagging, and reporting."""

from __future__ import annotations

import os
import time
from typing import Any

from src.ai_classifier import enrich_with_ai_classification
from src.cleaner import clean_dataset
from src.io_handler import read_table_bytes, read_table_file, to_csv_bytes, to_xlsx_bytes
from src.quality_checker import evaluate_quality, load_master_catalog

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_MASTER_PATH = os.path.join(BASE_DIR, "data", "master_products.csv")

EXTRA_REPORT_COLS = [
    "qc_status",
    "qc_notes",
    "ai_category",
    "ai_priority",
    "ai_action",
]


def run_pipeline_from_table(
    raw_headers: list[str],
    raw_rows: list[dict[str, str]],
    master_catalog: dict[str, dict[str, Any]] | None = None,
    ai_provider: str = "auto",
    api_key: str = "",
    ai_model: str = "",
) -> dict[str, Any]:
    """Execute the full clean -> quality check -> AI classify pipeline."""
    t0 = time.perf_counter()

    if master_catalog is None and os.path.exists(DEFAULT_MASTER_PATH):
        master_catalog = load_master_catalog(DEFAULT_MASTER_PATH)

    cleaned_headers, cleaned_rows, clean_stats = clean_dataset(raw_headers, raw_rows)
    qc_rows, qc_counts = evaluate_quality(cleaned_rows, master_catalog=master_catalog)
    final_rows, ai_meta = enrich_with_ai_classification(
        qc_rows,
        provider=ai_provider,
        api_key=api_key,
        model=ai_model,
    )

    output_headers = list(cleaned_headers)
    for col in EXTRA_REPORT_COLS:
        if col not in output_headers:
            output_headers.append(col)

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    total_raw = clean_stats["raw_row_count"]
    # Estimate ~45 seconds per row if a human manually cleans, cross-checks, and classifies
    manual_minutes_est = round((total_raw * 45) / 60, 1)

    ai_batches = {
        "unique_notes": ai_meta.get("unique_notes_count", 0),
        "total": ai_meta.get("batches_total", 0),
        "succeeded": ai_meta.get("batches_succeeded", 0),
        "failed": ai_meta.get("batches_failed", 0),
    }

    summary = {
        "raw_row_count": total_raw,
        "final_row_count": clean_stats["dedup_row_count"],
        "duplicates_removed": clean_stats["duplicates_removed"],
        "cells_auto_fixed": clean_stats["cells_auto_fixed"],
        "qc_counts": qc_counts,
        "ai_mode": ai_meta["ai_mode"],
        "ai_error": ai_meta["ai_error"],
        "ai_batches": ai_batches,
        "category_counts": ai_meta["category_counts"],
        "priority_counts": ai_meta["priority_counts"],
        "elapsed_ms": elapsed_ms,
        "estimated_manual_minutes": manual_minutes_est,
    }

    ai_status_note = ai_meta["ai_error"]
    if not ai_status_note:
        if ai_batches["total"] > 0:
            ai_status_note = (
                f"Hoạt động bình thường ({ai_batches['unique_notes']} ghi chú duy nhất, "
                f"{ai_batches['succeeded']}/{ai_batches['total']} batch)"
            )
        else:
            ai_status_note = "Hoạt động bình thường"

    summary_sheet_rows = [
        {"Chỉ số (Metric)": "Tổng số dòng đầu vào", "Giá trị (Value)": total_raw, "Ghi chú (Note)": "Dữ liệu thô trước khi xử lý", "highlight": True},
        {"Chỉ số (Metric)": "Số dòng sau khử trùng lặp", "Giá trị (Value)": clean_stats["dedup_row_count"], "Ghi chú (Note)": f"Đã loại {clean_stats['duplicates_removed']} dòng trùng"},
        {"Chỉ số (Metric)": "Số ô tự động chuẩn hóa", "Giá trị (Value)": clean_stats["cells_auto_fixed"], "Ghi chú (Note)": "Ngày, SĐT, Email, Tên KH, Tiền tệ"},
        {"Chỉ số (Metric)": "Đạt chuẩn (OK)", "Giá trị (Value)": qc_counts["OK"], "Ghi chú (Note)": "Không cần chỉnh sửa"},
        {"Chỉ số (Metric)": "Đã tự làm sạch (AUTO_FIXED)", "Giá trị (Value)": qc_counts["AUTO_FIXED"], "Ghi chú (Note)": "Chuẩn hóa tự động thành công"},
        {"Chỉ số (Metric)": "Cần người kiểm tra (NEEDS_REVIEW)", "Giá trị (Value)": qc_counts["NEEDS_REVIEW"], "Ghi chú (Note)": "Có lỗi nghiệp vụ hoặc lệch giá gốc", "highlight": True},
        {"Chỉ số (Metric)": "Chế độ phân loại AI", "Giá trị (Value)": ai_meta["ai_mode"], "Ghi chú (Note)": ai_status_note},
        {"Chỉ số (Metric)": "Ưu tiên High / Medium / Low", "Giá trị (Value)": f"{ai_meta['priority_counts']['High']} / {ai_meta['priority_counts']['Medium']} / {ai_meta['priority_counts']['Low']}", "Ghi chú (Note)": "Phân bổ mức độ xử lý CSKH"},
        {"Chỉ số (Metric)": "Thời gian xử lý của Tool", "Giá trị (Value)": f"{elapsed_ms} ms", "Ghi chú (Note)": f"Ước tính tiết kiệm ~{manual_minutes_est} phút làm tay", "highlight": True},
    ]

    return {
        "headers": output_headers,
        "rows": final_rows,
        "summary": summary,
        "summary_sheet_rows": summary_sheet_rows,
    }


def run_pipeline_from_file(
    input_path: str,
    master_path: str | None = None,
    ai_provider: str = "auto",
    api_key: str = "",
    ai_model: str = "",
) -> dict[str, Any]:
    """Run pipeline from a local CSV or XLSX path."""
    headers, rows = read_table_file(input_path)
    catalog = load_master_catalog(master_path) if master_path else None
    return run_pipeline_from_table(
        headers,
        rows,
        master_catalog=catalog,
        ai_provider=ai_provider,
        api_key=api_key,
        ai_model=ai_model,
    )


def run_pipeline_from_bytes(
    filename: str,
    data: bytes,
    master_catalog: dict[str, dict[str, Any]] | None = None,
    ai_provider: str = "auto",
    api_key: str = "",
    ai_model: str = "",
) -> dict[str, Any]:
    """Run pipeline from uploaded file bytes."""
    headers, rows = read_table_bytes(filename, data)
    return run_pipeline_from_table(
        headers,
        rows,
        master_catalog=master_catalog,
        ai_provider=ai_provider,
        api_key=api_key,
        ai_model=ai_model,
    )


def export_outputs(result: dict[str, Any], out_dir: str, base_name: str = "cleaned_report") -> tuple[str, str]:
    """Write both CSV and styled XLSX reports to disk."""
    os.makedirs(out_dir, exist_ok=True)
    csv_path = os.path.join(out_dir, f"{base_name}.csv")
    xlsx_path = os.path.join(out_dir, f"{base_name}.xlsx")

    with open(csv_path, "wb") as f:
        f.write(to_csv_bytes(result["headers"], result["rows"]))
    with open(xlsx_path, "wb") as f:
        f.write(
            to_xlsx_bytes(
                result["headers"],
                result["rows"],
                summary_rows=result["summary_sheet_rows"],
            )
        )
    return csv_path, xlsx_path
