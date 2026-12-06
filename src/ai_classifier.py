"""AI text classifier for operational customer notes.

Supports:
1. Google Gemini API (REST via urllib, Structured JSON output)
2. OpenAI-compatible API (REST via urllib, JSON object output)
3. Offline Rule-based Fallback when no API key is configured or API fails
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import inspect
import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any

DEFAULT_BATCH_SIZE = 50
DEFAULT_MAX_WORKERS = 5
DEFAULT_REQUEST_TIMEOUT = 45.0
DEFAULT_MAX_RETRIES = 1
DEFAULT_TOTAL_TIMEOUT = 90.0
_RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}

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
        "Phân loại ghi chú đơn hàng TMĐT. "
        f"`ai_category` chọn 1 trong [{cats}]. "
        "`ai_priority` chọn [\"High\",\"Medium\",\"Low\"]. "
        "`ai_action` gợi ý hành động (<15 từ tiếng Việt). "
        "Trả về JSON `{\"results\":[{\"id\",\"ai_category\",\"ai_priority\",\"ai_action\"}]}`.\n"
        f"Input:{json.dumps(items, ensure_ascii=False, separators=(',', ':'))}"
    )


def _parse_json_results(raw_text: str) -> list[dict[str, Any]]:
    """Parse LLM JSON text into a list of result dicts, tolerating code fences."""
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2 and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    parsed = json.loads(cleaned)
    if isinstance(parsed, dict):
        items = parsed.get("results", [])
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise ValueError("Phản hồi JSON từ AI không đúng cấu trúc.")

    if not isinstance(items, list):
        raise ValueError("Trường `results` không phải danh sách.")
    return [item for item in items if isinstance(item, dict)]


def _thinking_config_for_model(model_name: str) -> dict[str, Any]:
    """Select minimal-latency thinkingConfig compatible with the Gemini model generation."""
    match = re.search(r"gemini-(\d+)(?:\.(\d+))?", model_name.lower())
    if match and int(match.group(1)) >= 3:
        return {"thinkingLevel": "MINIMAL"}
    return {"thinkingBudget": 0}


def _extract_gemini_text(body: dict[str, Any]) -> str:
    """Extract the non-thought text payload from a Gemini generateContent response."""
    parts = body["candidates"][0]["content"]["parts"]
    for part in parts:
        if isinstance(part, dict) and not part.get("thought") and "text" in part:
            return str(part["text"])
    return str(parts[0]["text"])


def _call_gemini_api(
    items: list[dict[str, str]],
    api_key: str,
    model: str = "",
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
    disable_thinking: bool = True,
) -> list[dict[str, Any]]:
    resolved_model = model or os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{resolved_model}:generateContent?key={api_key}"
    )

    def _send(thinking_cfg: dict[str, Any] | None) -> dict[str, Any]:
        gen_config: dict[str, Any] = {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        }
        if thinking_cfg is not None:
            gen_config["thinkingConfig"] = thinking_cfg
        payload = {
            "contents": [{"parts": [{"text": _build_batch_prompt(items)}]}],
            "generationConfig": gen_config,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    initial_cfg = _thinking_config_for_model(resolved_model) if disable_thinking else None
    try:
        body = _send(initial_cfg)
    except urllib.error.HTTPError as exc:
        if initial_cfg is not None and exc.code == 400:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="ignore").lower()
            finally:
                exc.close()
            if "thinking" in err_body:
                if initial_cfg.get("thinkingLevel") == "MINIMAL" and "minimal" in err_body:
                    try:
                        body = _send({"thinkingLevel": "LOW"})
                    except urllib.error.HTTPError as exc2:
                        if exc2.code == 400:
                            exc2.close()
                            body = _send(None)
                        else:
                            raise
                else:
                    body = _send(None)
            else:
                raise
        else:
            raise

    text = _extract_gemini_text(body)
    return _parse_json_results(text)


def _call_openai_api(
    items: list[dict[str, str]],
    api_key: str,
    model: str = "",
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> list[dict[str, Any]]:
    resolved_model = model or os.getenv("OPENAI_MODEL", "gpt-4o-mini")
    url = "https://api.openai.com/v1/chat/completions"
    payload = {
        "model": resolved_model,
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
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    text = body["choices"][0]["message"]["content"]
    return _parse_json_results(text)


def _normalize_llm_item(item: dict[str, Any]) -> dict[str, str]:
    cat = str(item.get("ai_category", "")).strip()
    prio = str(item.get("ai_priority", "Medium")).strip()
    act = str(item.get("ai_action", "")).strip()
    if cat not in CATEGORIES:
        cat = "Ghi chú bình thường"
    if prio not in ("High", "Medium", "Low"):
        prio = "Medium"
    return {
        "ai_category": cat,
        "ai_priority": prio,
        "ai_action": act or "Kiểm tra và xử lý theo quy trình",
    }


def _is_timeout_error(exc: Exception) -> bool:
    return isinstance(exc, TimeoutError) or (
        isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)
    )


def _split_chunk_concurrently(
    chunk: list[dict[str, str]],
    provider: str,
    api_key: str,
    model: str,
    timeout: float,
    fatal_event: threading.Event,
    deadline: float | None,
) -> list[dict[str, Any]]:
    """Split a timed-out chunk in half and run both sub-chunks concurrently."""
    mid = len(chunk) // 2
    halves = [chunk[:mid], chunk[mid:]]
    combined: list[dict[str, Any]] = []
    sub_exec = ThreadPoolExecutor(max_workers=2)
    try:
        futures = [
            sub_exec.submit(
                _classify_chunk_with_retry,
                sub_chunk,
                provider,
                api_key,
                model,
                timeout,
                0,
                fatal_event,
                deadline,
            )
            for sub_chunk in halves
        ]
        wait_timeout = max(0.05, deadline - time.monotonic()) if deadline is not None else None
        for fut in as_completed(futures, timeout=wait_timeout):
            combined.extend(fut.result())
        return combined
    finally:
        sub_exec.shutdown(wait=False, cancel_futures=True)


def _classify_chunk_with_retry(
    chunk: list[dict[str, str]],
    provider: str,
    api_key: str,
    model: str,
    timeout: float,
    max_retries: int,
    fatal_event: threading.Event,
    deadline: float | None,
) -> list[dict[str, Any]]:
    """Call the configured LLM provider for a single chunk with bounded retries and deadline."""
    caller = _call_openai_api if provider == "openai" else _call_gemini_api
    last_exc: Exception | None = None
    side_effect = getattr(caller, "side_effect", None)
    target_fn = side_effect if callable(side_effect) else caller
    sig_params = inspect.signature(target_fn).parameters

    for attempt in range(max_retries + 1):
        if fatal_event.is_set():
            raise RuntimeError("Đã dừng gọi API do lỗi xác thực hoặc cấu hình không hợp lệ.")
        effective_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise TimeoutError("Đã hết ngân sách thời gian xử lý AI.")
            effective_timeout = min(timeout, remaining)
        try:
            kwargs: dict[str, Any] = {}
            if "timeout" in sig_params:
                kwargs["timeout"] = effective_timeout
            if model and "model" in sig_params:
                kwargs["model"] = model
            results = caller(chunk, api_key, **kwargs)
            if not results:
                raise ValueError("AI trả về danh sách kết quả rỗng.")
            return results
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in _RETRYABLE_HTTP_CODES:
                fatal_event.set()
                raise
            exc.close()
        except (TimeoutError, urllib.error.URLError) as exc:
            if _is_timeout_error(exc):
                can_split = (
                    len(chunk) >= 8
                    and not fatal_event.is_set()
                    and (deadline is None or (deadline - time.monotonic()) > 1.0)
                )
                if can_split:
                    return _split_chunk_concurrently(
                        chunk,
                        provider,
                        api_key,
                        model,
                        timeout,
                        fatal_event,
                        deadline,
                    )
                raise
            last_exc = exc
        except (KeyError, ValueError, TypeError) as exc:
            last_exc = exc

        if attempt < max_retries and not fatal_event.is_set():
            delay = min(2.0, (0.5 * (2 ** attempt)) + random.uniform(0.0, 0.2))
            if deadline is not None and (time.monotonic() + delay) >= deadline:
                break
            time.sleep(delay)

    assert last_exc is not None
    raise last_exc


def enrich_with_ai_classification(
    rows: list[dict[str, Any]],
    provider: str = "auto",
    api_key: str = "",
    model: str = "",
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_workers: int = DEFAULT_MAX_WORKERS,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Classify customer notes using chunked concurrent LLM calls with safe offline fallback."""
    resolved_provider = provider.strip().lower() if provider else "auto"
    key = api_key.strip()
    requested_model = model.strip()

    if not key:
        if resolved_provider in ("auto", "gemini") and os.getenv("GEMINI_API_KEY"):
            resolved_provider = "gemini"
            key = os.getenv("GEMINI_API_KEY", "").strip()
        elif resolved_provider in ("auto", "openai") and os.getenv("OPENAI_API_KEY"):
            resolved_provider = "openai"
            key = os.getenv("OPENAI_API_KEY", "").strip()
    elif resolved_provider == "auto":
        resolved_provider = "openai" if key.startswith("sk-") else "gemini"

    resolved_model_name = requested_model or (
        os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        if resolved_provider == "openai"
        else os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
    )

    # Deduplicate non-empty notes (case-insensitive) so identical notes are classified once
    unique_items: list[dict[str, str]] = []
    norm_to_id: dict[str, str] = {}
    id_to_norm: dict[str, str] = {}
    for row in rows:
        note = str(row.get("customer_note", "")).strip()
        if not note:
            continue
        norm_key = note.lower()
        if norm_key not in norm_to_id:
            uid = str(len(unique_items))
            norm_to_id[norm_key] = uid
            id_to_norm[uid] = norm_key
            unique_items.append({"id": uid, "note": note})

    note_result_map: dict[str, dict[str, str]] = {}
    ai_mode = "offline_fallback"
    ai_error = ""
    batches_total = 0
    batches_succeeded = 0
    batches_failed = 0

    if key and unique_items and resolved_provider != "offline":
        base_mode = "openai_api" if resolved_provider == "openai" else "gemini_api"
        effective_batch_size = max(1, batch_size)
        chunks = [
            unique_items[i : i + effective_batch_size]
            for i in range(0, len(unique_items), effective_batch_size)
        ]
        batches_total = len(chunks)
        worker_count = min(max(1, max_workers), batches_total)
        fatal_event = threading.Event()
        deadline = (time.monotonic() + total_timeout) if total_timeout > 0 else None
        errors: list[str] = []

        executor = ThreadPoolExecutor(max_workers=worker_count)
        try:
            future_to_chunk = {
                executor.submit(
                    _classify_chunk_with_retry,
                    chunk,
                    resolved_provider,
                    key,
                    requested_model,
                    timeout,
                    max(0, max_retries),
                    fatal_event,
                    deadline,
                ): chunk
                for chunk in chunks
            }
            try:
                wait_timeout = max(0.05, total_timeout) if total_timeout > 0 else None
                for future in as_completed(future_to_chunk, timeout=wait_timeout):
                    chunk = future_to_chunk[future]
                    chunk_ids = {item["id"] for item in chunk}
                    try:
                        results = future.result()
                        matched_in_chunk = 0
                        for item in results:
                            rid = str(item.get("id", "")).strip()
                            if rid in chunk_ids and rid in id_to_norm:
                                note_result_map[id_to_norm[rid]] = _normalize_llm_item(item)
                                matched_in_chunk += 1
                        if matched_in_chunk == 0:
                            raise ValueError("AI không trả về ID khớp với batch đã gửi.")
                        batches_succeeded += 1
                    except Exception as exc:
                        batches_failed += 1
                        if len(errors) < 3:
                            errors.append(f"{type(exc).__name__}: {exc}")
                        if isinstance(exc, urllib.error.HTTPError):
                            exc.close()
            except TimeoutError:
                fatal_event.set()
                batches_failed = batches_total - batches_succeeded
                if len(errors) < 3:
                    errors.append(f"TimeoutError: Vượt quá thời gian tổng {total_timeout:.0f}s")
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        if batches_succeeded == batches_total:
            ai_mode = base_mode
        elif batches_succeeded > 0:
            ai_mode = f"{base_mode}_partial"
            ai_error = f"[{resolved_provider} / {resolved_model_name}] {batches_failed}/{batches_total} batch lỗi ({errors[0]})"
        else:
            ai_mode = "offline_fallback"
            ai_error = f"[{resolved_provider} / {resolved_model_name}] API fallback ({errors[0] if errors else 'Unknown error'})"

    category_counts: dict[str, int] = {}
    priority_counts = {"High": 0, "Medium": 0, "Low": 0}

    for row in rows:
        note = str(row.get("customer_note", "")).strip()
        res = note_result_map.get(note.lower()) if note else None
        if res is None:
            res = _classify_offline(note)

        row["ai_category"] = res["ai_category"]
        row["ai_priority"] = res["ai_priority"]
        row["ai_action"] = res["ai_action"]

        category_counts[res["ai_category"]] = category_counts.get(res["ai_category"], 0) + 1
        priority_counts[res["ai_priority"]] = priority_counts.get(res["ai_priority"], 0) + 1

    meta = {
        "ai_mode": ai_mode,
        "ai_error": ai_error,
        "unique_notes_count": len(unique_items),
        "batches_total": batches_total,
        "batches_succeeded": batches_succeeded,
        "batches_failed": batches_failed,
        "category_counts": category_counts,
        "priority_counts": priority_counts,
    }
    return rows, meta
