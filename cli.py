"""CLI automation runner for Ops AI Data Cleaner."""

from __future__ import annotations

import argparse
import os

from src.pipeline import DEFAULT_MASTER_PATH, export_outputs, run_pipeline_from_file


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Tool tự động làm sạch dữ liệu Excel/CSV, kiểm tra chất lượng & phân loại AI."
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Đường dẫn file dữ liệu thô (.csv hoặc .xlsx)",
    )
    parser.add_argument(
        "--master",
        default=DEFAULT_MASTER_PATH,
        help="Đường dẫn file danh mục sản phẩm gốc để đối chiếu giá",
    )
    parser.add_argument(
        "--out",
        default="output",
        help="Thư mục xuất file báo cáo (.csv và .xlsx)",
    )
    parser.add_argument(
        "--provider",
        default="auto",
        choices=["auto", "gemini", "openai", "offline"],
        help="Chế độ phân loại AI (mặc định: auto - dùng API key nếu có, không thì fallback)",
    )
    parser.add_argument(
        "--api-key",
        default="",
        help="Gemini hoặc OpenAI API Key (tùy chọn)",
    )
    parser.add_argument(
        "--model",
        default="",
        help="Tên model AI tùy chọn (vd: gemini-2.5-flash-lite, gpt-4o-mini)",
    )
    args = parser.parse_args()

    master_path = args.master if args.master and os.path.exists(args.master) else None
    result = run_pipeline_from_file(
        args.input,
        master_path=master_path,
        ai_provider=args.provider,
        api_key=args.api_key,
        ai_model=args.model,
    )

    base_name = os.path.splitext(os.path.basename(args.input))[0] + "_cleaned"
    csv_path, xlsx_path = export_outputs(result, args.out, base_name=base_name)
    s = result["summary"]

    print("=== KẾT QUẢ XỬ LÝ TỰ ĐỘNG ===")
    print(f"- Tổng dòng đầu vào       : {s['raw_row_count']}")
    print(f"- Trùng lặp đã loại bỏ    : {s['duplicates_removed']}")
    print(f"- Số dòng sau làm sạch    : {s['final_row_count']}")
    print(f"- Số ô tự động chuẩn hóa  : {s['cells_auto_fixed']}")
    print(f"- QC OK / AUTO_FIXED / NEEDS_REVIEW: {s['qc_counts']['OK']} / {s['qc_counts']['AUTO_FIXED']} / {s['qc_counts']['NEEDS_REVIEW']}")
    print(f"- Chế độ AI               : {s['ai_mode']}")
    print(f"- Thời gian chạy          : {s['elapsed_ms']} ms (ước tính tiết kiệm ~{s['estimated_manual_minutes']} phút làm tay)")
    print(f"- Xuất CSV                : {csv_path}")
    print(f"- Xuất Excel (.xlsx)      : {xlsx_path}")


if __name__ == "__main__":
    main()
