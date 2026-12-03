"""AI text classifier for operational customer notes.

Supports:
1. Google Gemini API (REST via urllib, Structured JSON output)
2. OpenAI-compatible API (REST via urllib, JSON object output)
3. Offline Rule-based Fallback when no API key is configured or API fails
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any

CATEGORIES = [
    "Khiếu nại / Lỗi sản phẩm",
    "Yêu cầu đổi trả / Hoàn tiền",
    "Lỗi nhập liệu / Cần kiểm tra",
    "Yêu cầu hóa đơn / Thay đổi đơn",
    "Hỏi thông tin giao hàng",
    "Tư vấn / Mua thêm",
    "Ghi chú bình thường",
]


def _classify_offline(note: str) -> dict[str, str]:
    """Deterministic Vietnamese keyword fallback when running without an LLM API key."""
    text = (note or "").strip().lower()
    if not text:
        return {
            "ai_category": "Không có ghi chú",
            "ai_priority": "Low",
            "ai_action": "Không cần xử lý thêm",
        }

    # Ordered by operational urgency
    if any(k in text for k in ("trả hàng", "hoàn tiền", "đổi gấp", "giao sai màu")):
        return {
            "ai_category": "Yêu cầu đổi trả / Hoàn tiền",
            "ai_priority": "High",
            "ai_action": "Liên hệ khách xác nhận đổi/trả ngay",
        }
    if any(k in text for k in ("bị lỗi", "không nhận", "móp", "thiếu", "bực mình", "gấp lắm")):
        return {
            "ai_category": "Khiếu nại / Lỗi sản phẩm",
            "ai_priority": "High",
            "ai_action": "Ưu tiên CSKH gọi xin lỗi & kiểm tra bảo hành",
        }
    if any(k in text for k in ("nhập nhầm", "nhầm", "check lại", "kiểm tra giúp", "hủy đơn")):
        return {
            "ai_category": "Lỗi nhập liệu / Cần kiểm tra",
            "ai_priority": "High",
            "ai_action": "Đối soát lại số lượng/đơn giá với kế toán",
        }
    if any(k in text for k in ("hóa đơn", "vat", "đổi địa chỉ", "sửa")):
        return {
            "ai_category": "Yêu cầu hóa đơn / Thay đổi đơn",
            "ai_priority": "Medium",
            "ai_action": "Cập nhật thông tin đơn / xuất hóa đơn VAT",
        }
    if any(k in text for k in ("khi nào giao", "bao giờ", "giao tới", "vận chuyển")):
        return {
            "ai_category": "Hỏi thông tin giao hàng",
            "ai_priority": "Medium",
            "ai_action": "Tra mã vận đơn và phản hồi thời gian giao",
        }
    if any(k in text for k in ("mua thêm", "tư vấn", "loại", "báo giá")):
        return {
            "ai_category": "Tư vấn / Mua thêm",
            "ai_priority": "Medium",
            "ai_action": "Chuyển sale tư vấn bán thêm (upsell)",
        }
    return {
        "ai_category": "Ghi chú bình thường",
        "ai_priority": "Low",
        "ai_action": "Lưu ý khi đóng gói & giao hàng",
    }


def _build_batch_prompt(items: list[dict[str, str]]) -> str:
    """Construct a structured prompt asking the LLM to return strict JSON."""
    cats = ", ".join(f'"{c}"' for c in CATEGORIES)
    return (
        "Bạn là trợ lý phân loại yêu cầu vận hành thương mại điện tử.\n"
        "Hãy phân loại từng ghi chú khách hàng dưới đây.\n"
        f"Trường `ai_category` BẮT BUỘC chọn 1 trong các nhãn: [{cats}].\n"
        "Trường `ai_priority` chọn 1 trong: [\"High\", \"Medium\", \"Low\"].\n"
        "Trường `ai_action` viết 1 câu ngắn (< 15 từ tiếng Việt) gợi ý hành động cho nhân viên.\n"
        "Trả về ĐÚNG 1 JSON object có key `results` là mảng các object gồm: "
        "`id`, `ai_category`, `ai_priority`, `ai_action`.\n\n"
        f"Dữ liệu đầu vào:\n{json.dumps(items, ensure_ascii=False)}"
    )


def _call_gemini_api(
    items: list[dict[str, str]],
    api_key: str,
    model: str = "gemini-2.5-flash",
) -> list[dict[str, Any]]:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={api_key}"
    )
    payload = {
        "contents": [{"parts": [{"text": _build_batch_prompt(items)}]}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    text = body["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    return parsed.get("results", []) if isinstance(parsed, dict) else parsed


def _call_openai_api(
    items: list[dict[str, str]],
    api_key: str,
    model: str = "gpt-4o-mini",
) -> list[dict[str, Any]]:
    url = "https://api.openai.com/v1/chat/completions"
    payload = {
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "Always reply with valid JSON only."},
            {"role": "user", "content": _build_batch_prompt(items)},
        ],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    text = body["choices"][0]["message"]["content"]
    parsed = json.loads(text)
    return parsed.get("results", []) if isinstance(parsed, dict) else []


def enrich_with_ai_classification(
    rows: list[dict[str, Any]],
    provider: str = "auto",
    api_key: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Classify customer notes using LLM API (if key provided) with safe offline fallback."""
    resolved_provider = provider.strip().lower() if provider else "auto"
    key = api_key.strip()

    if not key:
        if resolved_provider in ("auto", "gemini") and os.getenv("GEMINI_API_KEY"):
            resolved_provider = "gemini"
            key = os.getenv("GEMINI_API_KEY", "").strip()
        elif resolved_provider in ("auto", "openai") and os.getenv("OPENAI_API_KEY"):
            resolved_provider = "openai"
            key = os.getenv("OPENAI_API_KEY", "").strip()

    # Collect non-empty notes for batched LLM call
    batch_items: list[dict[str, str]] = []
    for idx, row in enumerate(rows):
        note = str(row.get("customer_note", "")).strip()
        if note:
            batch_items.append({"id": str(idx), "note": note})

    llm_map: dict[str, dict[str, str]] = {}
    ai_mode = "offline_fallback"
    ai_error = ""

    if key and batch_items and resolved_provider != "offline":
        try:
            if resolved_provider == "openai":
                results = _call_openai_api(batch_items, key)
                ai_mode = "openai_api"
            else:
                results = _call_gemini_api(batch_items, key)
                ai_mode = "gemini_api"

            for item in results:
                rid = str(item.get("id", ""))
                cat = str(item.get("ai_category", "")).strip()
                prio = str(item.get("ai_priority", "Medium")).strip()
                act = str(item.get("ai_action", "")).strip()
                if cat not in CATEGORIES:
                    cat = "Ghi chú bình thường"
                if prio not in ("High", "Medium", "Low"):
                    prio = "Medium"
                llm_map[rid] = {
                    "ai_category": cat,
                    "ai_priority": prio,
                    "ai_action": act or "Kiểm tra và xử lý theo quy trình",
                }
        except (urllib.error.URLError, urllib.error.HTTPError, KeyError, ValueError, TimeoutError) as exc:
            ai_mode = "offline_fallback"
            ai_error = f"API fallback ({type(exc).__name__}): {exc}"

    category_counts: dict[str, int] = {}
    priority_counts = {"High": 0, "Medium": 0, "Low": 0}

    for idx, row in enumerate(rows):
        note = str(row.get("customer_note", "")).strip()
        if str(idx) in llm_map:
            res = llm_map[str(idx)]
        else:
            res = _classify_offline(note)

        row["ai_category"] = res["ai_category"]
        row["ai_priority"] = res["ai_priority"]
        row["ai_action"] = res["ai_action"]

        category_counts[res["ai_category"]] = category_counts.get(res["ai_category"], 0) + 1
        priority_counts[res["ai_priority"]] = priority_counts.get(res["ai_priority"], 0) + 1

    meta = {
        "ai_mode": ai_mode,
        "ai_error": ai_error,
        "category_counts": category_counts,
        "priority_counts": priority_counts,
    }
    return rows, meta
