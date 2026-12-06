"""Zero-dependency Web UI server for Ops AI Data Cleaner."""

from __future__ import annotations

import base64
import json
import os
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Timer
from urllib.parse import parse_qs, urlparse

from src.io_handler import read_table_bytes, to_csv_bytes, to_xlsx_bytes
from src.pipeline import DEFAULT_MASTER_PATH, run_pipeline_from_bytes
from src.quality_checker import build_master_catalog, load_master_catalog

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_INDEX = os.path.join(BASE_DIR, "static", "index.html")
SAMPLE_DATA_PATH = os.path.join(BASE_DIR, "data", "sample_orders_dirty.csv")

# In-memory store for generated downloadable reports (bounded to latest 20 runs)
_DOWNLOAD_CACHE: dict[str, dict[str, object]] = {}
_CACHE_LOCK = Lock()


def _cache_report(result: dict[str, object], base_name: str) -> str:
    token = uuid.uuid4().hex[:12]
    csv_bytes = to_csv_bytes(result["headers"], result["rows"])  # type: ignore[arg-type]
    xlsx_bytes = to_xlsx_bytes(
        result["headers"],  # type: ignore[arg-type]
        result["rows"],  # type: ignore[arg-type]
        summary_rows=result["summary_sheet_rows"],  # type: ignore[arg-type]
    )
    with _CACHE_LOCK:
        if len(_DOWNLOAD_CACHE) >= 20:
            oldest_key = next(iter(_DOWNLOAD_CACHE))
            _DOWNLOAD_CACHE.pop(oldest_key, None)
        _DOWNLOAD_CACHE[token] = {
            "base_name": base_name,
            "csv": csv_bytes,
            "xlsx": xlsx_bytes,
        }
    return token


def _parse_master_from_b64(master_b64: str, master_filename: str) -> dict[str, dict[str, object]] | None:
    if not master_b64:
        return None
    raw_bytes = base64.b64decode(master_b64)
    headers, rows = read_table_bytes(master_filename or "master.csv", raw_bytes)
    return build_master_catalog(headers, rows)


class CleanerHTTPHandler(BaseHTTPRequestHandler):
    """HTTP request handler serving the Web UI and pipeline API."""

    def log_message(self, fmt: str, *args: object) -> None:
        # Keep console logs concise
        pass

    def _send_json(self, payload: dict[str, object], status: int = HTTPStatus.OK) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            with open(STATIC_INDEX, "rb") as f:
                html = f.read()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if parsed.path == "/api/health":
            self._send_json({"status": "ok"})
            return

        if parsed.path == "/api/download":
            qs = parse_qs(parsed.query)
            token = qs.get("token", [""])[0]
            fmt = qs.get("fmt", ["xlsx"])[0].lower()
            with _CACHE_LOCK:
                item = _DOWNLOAD_CACHE.get(token)
            if not item:
                self._send_json({"error": "File hết hạn hoặc không tồn tại."}, status=HTTPStatus.NOT_FOUND)
                return

            base_name = str(item["base_name"])
            if fmt == "csv":
                content = item["csv"]
                ctype = "text/csv; charset=utf-8"
                ext = "csv"
            else:
                content = item["xlsx"]
                ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                ext = "xlsx"

            assert isinstance(content, bytes)
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'attachment; filename="{base_name}_cleaned.{ext}"')
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        content_len = int(self.headers.get("Content-Length", "0"))
        if content_len > 25 * 1024 * 1024:
            self._send_json({"error": "File quá lớn (tối đa 25MB)."}, status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return

        body_bytes = self.rfile.read(content_len) if content_len > 0 else b"{}"
        try:
            payload = json.loads(body_bytes.decode("utf-8"))
        except ValueError:
            self._send_json({"error": "JSON không hợp lệ."}, status=HTTPStatus.BAD_REQUEST)
            return

        ai_provider = str(payload.get("ai_provider", "auto"))
        api_key = str(payload.get("api_key", ""))
        ai_model = str(payload.get("ai_model", ""))

        try:
            if parsed.path == "/api/sample":
                with open(SAMPLE_DATA_PATH, "rb") as f:
                    raw_bytes = f.read()
                filename = "sample_orders_dirty.csv"
                catalog = load_master_catalog(DEFAULT_MASTER_PATH)
                result = run_pipeline_from_bytes(
                    filename,
                    raw_bytes,
                    master_catalog=catalog,
                    ai_provider=ai_provider,
                    api_key=api_key,
                    ai_model=ai_model,
                )
                base_name = "sample_orders"
            elif parsed.path == "/api/process":
                filename = str(payload.get("filename", "uploaded.csv"))
                content_b64 = str(payload.get("content_base64", ""))
                if not content_b64:
                    self._send_json({"error": "Thiếu nội dung file tải lên."}, status=HTTPStatus.BAD_REQUEST)
                    return
                raw_bytes = base64.b64decode(content_b64)
                master_b64 = str(payload.get("master_base64", ""))
                master_name = str(payload.get("master_filename", "master.csv"))
                catalog = _parse_master_from_b64(master_b64, master_name)
                if catalog is None and os.path.exists(DEFAULT_MASTER_PATH):
                    catalog = load_master_catalog(DEFAULT_MASTER_PATH)

                result = run_pipeline_from_bytes(
                    filename,
                    raw_bytes,
                    master_catalog=catalog,
                    ai_provider=ai_provider,
                    api_key=api_key,
                    ai_model=ai_model,
                )
                base_name = os.path.splitext(os.path.basename(filename))[0] or "report"
            else:
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                return

            token = _cache_report(result, base_name)
            self._send_json(
                {
                    "token": token,
                    "filename": filename,
                    "headers": result["headers"],
                    "rows": result["rows"],
                    "summary": result["summary"],
                }
            )
        except ValueError as exc:
            self._send_json(
                {"error": f"Dữ liệu đầu vào không hợp lệ: {exc}"},
                status=HTTPStatus.BAD_REQUEST,
            )
        except Exception as exc:
            self._send_json(
                {"error": f"Không thể xử lý file: {exc}"},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )


def main() -> None:
    host = "127.0.0.1"
    port = int(os.getenv("PORT", "8501"))
    server = ThreadingHTTPServer((host, port), CleanerHTTPHandler)
    url = f"http://{host}:{port}"
    print(f"Ops AI Data Cleaner đang chạy tại: {url}")
    print("Nhấn Ctrl+C để dừng server.")
    if os.getenv("NO_BROWSER") != "1":
        Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã dừng server.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
