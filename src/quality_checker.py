"""Operational data quality checker and master-data cross-validator."""

from __future__ import annotations

from typing import Any

from src.cleaner import clean_text, normalize_header, parse_vnd_number
from src.io_handler import read_table_file


def build_master_catalog(
    headers: list[str],
    rows: list[dict[str, str]],
) -> dict[str, dict[str, Any]]:
    """Build a catalog from canonical or recognized Vietnamese/English headers."""
    normalized_headers = [normalize_header(header) for header in headers]
    if "sku" not in normalized_headers or "unit_price" not in normalized_headers:
        raise ValueError(
            "Bảng giá cần có cột mã sản phẩm (sku) và đơn giá (unit_price)."
        )

    catalog: dict[str, dict[str, Any]] = {}
    for row in rows:
        normalized_row = {
            header: row.get(raw_header, "")
            for raw_header, header in zip(headers, normalized_headers)
        }
        sku = clean_text(normalized_row.get("sku", "")).upper()
        if not sku:
            continue
        price, _ = parse_vnd_number(normalized_row.get("unit_price"))
        catalog[sku] = {
            "product_name": clean_text(normalized_row.get("product_name", "")),
            "unit_price": price,
        }
    return catalog


def load_master_catalog(path: str) -> dict[str, dict[str, Any]]:
    """Load master product catalog (sku -> {product_name, unit_price})."""
    headers, rows = read_table_file(path)
    return build_master_catalog(headers, rows)


def evaluate_quality(
    rows: list[dict[str, Any]],
    master_catalog: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Check business rules, master data consistency, and assign Human-in-the-loop flags.

    Adds `qc_status` ('OK', 'AUTO_FIXED', or 'NEEDS_REVIEW') and `qc_notes`.
    """
    catalog = master_catalog or {}
    counts = {"OK": 0, "AUTO_FIXED": 0, "NEEDS_REVIEW": 0}

    for row in rows:
        issues: list[str] = []
        auto_fixes: list[str] = list(row.pop("_auto_fixes", []))
        flags: dict[str, bool] = dict(row.pop("_field_flags", {}))
        row.pop("_source_row", None)

        # 1. Missing critical fields
        if "order_id" in row and not clean_text(row.get("order_id")):
            issues.append("Thiếu mã đơn")
        if "customer_name" in row and not clean_text(row.get("customer_name")):
            issues.append("Thiếu tên khách hàng")
        if "email" in row and not clean_text(row.get("email")):
            issues.append("Thiếu email")

        # 2. Format validations
        if not flags.get("date_valid", True):
            issues.append(f"Ngày đặt không hợp lệ ({row.get('order_date')})")
        if not flags.get("phone_valid", True):
            issues.append(f"SĐT không hợp lệ ({row.get('phone')})")
        if not flags.get("email_valid", True):
            issues.append(f"Email sai định dạng ({row.get('email')})")

        # 3. Numeric & calculation checks
        qty = row.get("quantity")
        unit_price = row.get("unit_price")
        total = row.get("total_amount")

        if "quantity" in row:
            if not isinstance(qty, (int, float)) or qty <= 0:
                issues.append(f"Số lượng bất thường ({qty})")

        if "unit_price" in row:
            if not isinstance(unit_price, (int, float)) or unit_price < 0:
                issues.append(f"Đơn giá không hợp lệ ({unit_price})")

        if (
            isinstance(qty, (int, float))
            and isinstance(unit_price, (int, float))
            and isinstance(total, (int, float))
            and qty > 0
        ):
            expected_total = qty * unit_price
            if abs(expected_total - total) > 1e-6:
                issues.append(
                    f"Lệch thành tiền (SL*ĐG={int(expected_total):,} ≠ {int(total):,})"
                )

        # 4. Cross-check against Master Product Catalog
        if catalog and "sku" in row:
            sku = clean_text(row.get("sku")).upper()
            if sku not in catalog:
                issues.append(f"Mã SP '{sku}' không có trong danh mục gốc")
            else:
                master_price = catalog[sku].get("unit_price")
                if (
                    isinstance(master_price, (int, float))
                    and isinstance(unit_price, (int, float))
                    and abs(master_price - unit_price) > 1e-6
                ):
                    issues.append(
                        f"Đơn giá lệch bảng giá gốc ({int(unit_price):,} ≠ {int(master_price):,})"
                    )

        if issues:
            status = "NEEDS_REVIEW"
            note_parts = [f"Cần kiểm tra: {'; '.join(issues)}"]
            if auto_fixes:
                note_parts.append(f"Đã tự sửa: {', '.join(dict.fromkeys(auto_fixes))}")
            notes = " | ".join(note_parts)
        elif auto_fixes:
            status = "AUTO_FIXED"
            notes = f"Đã tự làm sạch: {', '.join(dict.fromkeys(auto_fixes))}"
        else:
            status = "OK"
            notes = "Dữ liệu đạt chuẩn"

        row["qc_status"] = status
        row["qc_notes"] = notes
        counts[status] += 1

    return rows, counts
