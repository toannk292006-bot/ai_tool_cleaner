"""Data cleaning and standardization rules for operational CSV/Excel tables."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from typing import Any

# Canonical schema mapping for common Vietnamese & English operational columns
COLUMN_ALIASES: dict[str, str] = {
    "ma don": "order_id",
    "ma don hang": "order_id",
    "order id": "order_id",
    "order_id": "order_id",
    "id": "order_id",
    "ngay dat": "order_date",
    "ngay tao": "order_date",
    "order date": "order_date",
    "order_date": "order_date",
    "date": "order_date",
    "ten khach hang": "customer_name",
    "khach hang": "customer_name",
    "customer name": "customer_name",
    "customer_name": "customer_name",
    "so dien thoai": "phone",
    "sdt": "phone",
    "dien thoai": "phone",
    "phone": "phone",
    "email": "email",
    "mail": "email",
    "ma sp": "sku",
    "ma san pham": "sku",
    "sku": "sku",
    "product code": "sku",
    "ten san pham": "product_name",
    "san pham": "product_name",
    "product name": "product_name",
    "product_name": "product_name",
    "so luong": "quantity",
    "sl": "quantity",
    "quantity": "quantity",
    "qty": "quantity",
    "don gia": "unit_price",
    "gia": "unit_price",
    "unit price": "unit_price",
    "unit_price": "unit_price",
    "thanh tien": "total_amount",
    "tong tien": "total_amount",
    "total amount": "total_amount",
    "total_amount": "total_amount",
    "total": "total_amount",
    "ghi chu khach hang": "customer_note",
    "ghi chu": "customer_note",
    "noi dung": "customer_note",
    "mo ta": "customer_note",
    "note": "customer_note",
    "customer note": "customer_note",
    "customer_note": "customer_note",
}

EMAIL_RE = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$")


def _strip_accents(text: str) -> str:
    """Remove Vietnamese diacritics for flexible header matching."""
    text = text.replace("đ", "d").replace("Đ", "D")
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def normalize_header(raw_header: str) -> str:
    """Map raw column header to canonical snake_case name."""
    cleaned = re.sub(r"[_-]+", " ", _strip_accents(str(raw_header)).strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    if cleaned in COLUMN_ALIASES:
        return COLUMN_ALIASES[cleaned]
    fallback = re.sub(r"[^a-z0-9]+", "_", cleaned).strip("_")
    return fallback or "unknown_col"


def clean_text(value: Any) -> str:
    """Trim outer spaces and collapse internal multiple spaces."""
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def normalize_person_name(value: Any) -> tuple[str, bool]:
    """Normalize customer names to Title Case while detecting fixes."""
    raw = clean_text(value)
    if not raw:
        return "", False
    normalized = " ".join(part.capitalize() for part in raw.split(" "))
    changed = normalized != str(value).strip() or str(value) != raw
    return normalized, changed


def normalize_date(value: Any) -> tuple[str, bool, bool]:
    """Parse common date formats into YYYY-MM-DD.

    Returns (normalized_str, was_fixed, is_valid).
    """
    raw = clean_text(value)
    if not raw:
        return "", False, False

    formats = [
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%Y/%m/%d",
        "%d.%m.%Y",
        "%d/%m/%y",
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(raw, fmt)
            iso = dt.strftime("%Y-%m-%d")
            return iso, (iso != str(value).strip() or str(value) != raw), True
        except ValueError:
            continue

    return raw, False, False


def normalize_phone(value: Any) -> tuple[str, bool, bool]:
    """Normalize Vietnamese phone numbers (e.g. +84 / 84 / dots -> 0xxxxxxxxx).

    Returns (normalized_phone, was_fixed, is_valid).
    """
    raw = clean_text(value)
    if not raw:
        return "", False, False

    digits = re.sub(r"[^\d+]", "", raw)
    if digits.startswith("+84"):
        digits = "0" + digits[3:]
    elif digits.startswith("84") and len(digits) >= 10:
        digits = "0" + digits[2:]

    is_valid = bool(re.fullmatch(r"0\d{9,10}", digits))
    was_fixed = digits != str(value).strip()
    return digits, was_fixed, is_valid


def normalize_email(value: Any) -> tuple[str, bool, bool]:
    """Lowercase and validate email format.

    Returns (normalized_email, was_fixed, is_valid_or_empty).
    """
    raw = clean_text(value)
    if not raw:
        return "", False, True
    lowered = raw.lower()
    is_valid = bool(EMAIL_RE.match(lowered))
    was_fixed = lowered != str(value)
    return lowered, was_fixed, is_valid


def parse_vnd_number(value: Any) -> tuple[int | float | None, bool]:
    """Parse messy Vietnamese currency or numeric strings (e.g. '1.850.000đ', '1290k', '1,850,000').

    Returns (number_or_none, was_transformed).
    """
    if value is None:
        return None, False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value, False

    raw = clean_text(value)
    if not raw:
        return None, False

    low = raw.lower().replace("vnd", "").replace("vnđ", "").replace("đ", "").replace("d", "").strip()
    multiplier = 1
    if low.endswith("k"):
        multiplier = 1000
        low = low[:-1].strip()

    # Keep leading minus sign if present
    sign = -1 if low.startswith("-") else 1
    low = low.lstrip("+-").strip()

    # Handle thousand separators like 1.850.000 or 1,850,000
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", low):
        digits_only = re.sub(r"[.,]", "", low)
        val = sign * int(digits_only) * multiplier
        return val, (str(val) != str(value).strip())

    # Standard numeric string
    compact = low.replace(",", "").replace(" ", "")
    try:
        num = float(compact)
        val: int | float = int(num) if num.is_integer() else round(num, 2)
        val = sign * val * multiplier
        return val, (str(val) != str(value).strip())
    except ValueError:
        return None, False


def clean_dataset(
    raw_headers: list[str],
    raw_rows: list[dict[str, str]],
) -> tuple[list[str], list[dict[str, Any]], dict[str, Any]]:
    """Standardize headers, normalize fields, and remove duplicate rows."""
    if not raw_headers:
        raise ValueError("File không có hàng tiêu đề hoặc không có dữ liệu.")

    recognized_fields = set(COLUMN_ALIASES.values())
    if not any(normalize_header(header) in recognized_fields for header in raw_headers):
        raise ValueError(
            "Không nhận diện được cột dữ liệu đơn hàng. "
            "Hãy kiểm tra tên cột, ví dụ Mã Đơn, Ngày Đặt, Mã SP hoặc Ghi Chú."
        )

    mapped_headers: list[str] = []
    seen_header_counts: dict[str, int] = {}
    for h in raw_headers:
        canon = normalize_header(h)
        if canon in seen_header_counts:
            seen_header_counts[canon] += 1
            canon = f"{canon}_{seen_header_counts[canon]}"
        else:
            seen_header_counts[canon] = 1
        mapped_headers.append(canon)

    cleaned_rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    duplicates_removed = 0
    cells_auto_fixed = 0

    for row_num, raw in enumerate(raw_rows, start=1):
        norm_row: dict[str, Any] = {}
        for orig_h, canon_h in zip(raw_headers, mapped_headers):
            norm_row[canon_h] = raw.get(orig_h, "")

        # Track per-row cleaning metadata
        auto_fixes: list[str] = []
        field_flags: dict[str, bool] = {
            "date_valid": True,
            "phone_valid": True,
            "email_valid": True,
        }

        if "order_id" in norm_row:
            oid = clean_text(norm_row["order_id"]).upper()
            if oid != str(norm_row["order_id"]):
                cells_auto_fixed += 1
            norm_row["order_id"] = oid

        if "order_date" in norm_row:
            dt_str, fixed, valid = normalize_date(norm_row["order_date"])
            norm_row["order_date"] = dt_str
            field_flags["date_valid"] = valid or not clean_text(dt_str)
            if fixed:
                cells_auto_fixed += 1
                auto_fixes.append("Chuẩn hóa ngày đặt")

        if "customer_name" in norm_row:
            name_str, fixed = normalize_person_name(norm_row["customer_name"])
            norm_row["customer_name"] = name_str
            if fixed:
                cells_auto_fixed += 1
                auto_fixes.append("Chuẩn hóa tên KH")

        if "phone" in norm_row:
            phone_str, fixed, valid = normalize_phone(norm_row["phone"])
            norm_row["phone"] = phone_str
            field_flags["phone_valid"] = valid or not clean_text(phone_str)
            if fixed:
                cells_auto_fixed += 1
                auto_fixes.append("Chuẩn hóa SĐT")

        if "email" in norm_row:
            email_str, fixed, valid = normalize_email(norm_row["email"])
            norm_row["email"] = email_str
            field_flags["email_valid"] = valid
            if fixed:
                cells_auto_fixed += 1
                auto_fixes.append("Chuẩn hóa Email")

        if "sku" in norm_row:
            sku_clean = clean_text(norm_row["sku"]).upper()
            if sku_clean != str(norm_row["sku"]):
                cells_auto_fixed += 1
            norm_row["sku"] = sku_clean

        if "product_name" in norm_row:
            norm_row["product_name"] = clean_text(norm_row["product_name"])

        if "customer_note" in norm_row:
            norm_row["customer_note"] = clean_text(norm_row["customer_note"])

        for num_col, label in (
            ("quantity", "Chuẩn hóa số lượng"),
            ("unit_price", "Chuẩn hóa đơn giá"),
            ("total_amount", "Chuẩn hóa thành tiền"),
        ):
            if num_col in norm_row:
                parsed, fixed = parse_vnd_number(norm_row[num_col])
                if parsed is not None:
                    norm_row[num_col] = parsed
                if fixed:
                    cells_auto_fixed += 1
                    auto_fixes.append(label)

        # Deduplicate primarily by order_id (if present), else by full normalized row signature
        dedup_key = norm_row.get("order_id") or "|".join(str(norm_row.get(h, "")) for h in mapped_headers)
        if dedup_key and dedup_key in seen_keys:
            duplicates_removed += 1
            continue
        if dedup_key:
            seen_keys.add(dedup_key)

        norm_row["_source_row"] = row_num
        norm_row["_auto_fixes"] = auto_fixes
        norm_row["_field_flags"] = field_flags
        cleaned_rows.append(norm_row)

    stats = {
        "raw_row_count": len(raw_rows),
        "dedup_row_count": len(cleaned_rows),
        "duplicates_removed": duplicates_removed,
        "cells_auto_fixed": cells_auto_fixed,
    }
    return mapped_headers, cleaned_rows, stats
