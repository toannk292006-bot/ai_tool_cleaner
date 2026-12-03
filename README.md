# Ops AI Data Cleaner — Tool Tự động Làm sạch Dữ liệu & Phân loại AI

Công cụ tự động hóa quy trình xử lý file Excel/CSV cho bộ phận vận hành: **chuẩn hóa dữ liệu thô, khử trùng lặp, kiểm tra sai lệch nghiệp vụ (đối chiếu bảng giá gốc), và ứng dụng AI/LLM để phân loại ghi chú khách hàng**, xuất báo cáo Excel 2 sheet có tô màu cảnh báo.

## 1. Bài toán thực tế (Vận hành)
Hằng ngày, nhân viên vận hành nhận nhiều file Excel/CSV đơn hàng từ các nguồn khác nhau (nhập tay, export từ sàn, Zalo/Facebook) với các vấn đề lặp đi lặp lại:
- Tên cột không đồng nhất (`Mã Đơn `, `Đơn Giá`, `Ghi Chú Khách Hàng`...), khoảng trắng thừa, tên khách viết hoa/thường lộn xộn.
- Ngày đặt hàng lẫn lộn (`01/11/2026`, `2026-11-02`, `06.11.2026`, thậm chí ngày sai `31/02/2026`).
- Số điện thoại lẫn `+84`, `84...`, dấu chấm; tiền tệ lẫn `1.850.000đ`, `1290k`, `190.000 VND`.
- Trùng lặp mã đơn hàng, sai phép tính `Số lượng × Đơn giá ≠ Thành tiền`, hoặc áp nhầm giá so với bảng giá gốc (`master_products.csv`).
- Cột ghi chú khách hàng viết tự do, nhân viên phải đọc từng dòng để phân loại ca gấp (đổi trả, khiếu nại, xuất VAT...).

## 2. Kiến trúc giải pháp (`src/`)
Dự án chạy **100% bằng Python Standard Library** (không cần cài thêm thư viện ngoài):
- [`src/io_handler.py`](src/io_handler.py): Đọc/ghi `.csv` (UTF-8 BOM mở chuẩn tiếng Việt trên Excel) và `.xlsx` thuần Python (`zipfile` + XML), xuất file Excel gồm 2 sheet (`Cleaned_Data` có tô màu theo trạng thái QC và `Summary_Report`).
- [`src/cleaner.py`](src/cleaner.py): Chuẩn hóa tiêu đề cột, trim khoảng trắng, chuẩn hóa tên, ngày (`YYYY-MM-DD`), SĐT Việt Nam, email, tiền tệ VND, và khử trùng lặp theo `order_id`.
- [`src/quality_checker.py`](src/quality_checker.py): Kiểm tra logic nghiệp vụ & đối chiếu bảng giá gốc (`master_products.csv`), gắn cờ **Human-in-the-loop** (`OK`, `AUTO_FIXED`, `NEEDS_REVIEW`) kèm lý do chi tiết.
- [`src/ai_classifier.py`](src/ai_classifier.py): Gọi **Google Gemini API** hoặc **OpenAI API** theo batch với `temperature=0.1` và **Structured JSON Output** để phân loại ghi chú + gợi ý hành động; tự động fallback sang bộ phân loại Offline nếu không có API key hoặc mất mạng.
- [`src/pipeline.py`](src/pipeline.py): Điều phối toàn bộ quy trình và đo thời gian xử lý / thời gian ước tính tiết kiệm được.

### Định dạng file và quyền riêng tư
- File dữ liệu cần có hàng tiêu đề với ít nhất một cột nhận diện được, ví dụ `Mã Đơn`, `Ngày Đặt`, `Mã SP` hoặc `Ghi Chú`. Các kiểm tra cho từng trường chỉ chạy khi file có cột tương ứng.
- Bảng giá cần có cột mã sản phẩm (`sku` / `Mã SP`) và đơn giá (`unit_price` / `Đơn Giá`). Tên sản phẩm là tùy chọn.
- Chế độ Gemini/OpenAI gửi ghi chú khách hàng tới nhà cung cấp API để phân loại. Không gửi dữ liệu nhạy cảm nếu chưa được phép; chọn **Offline** để xử lý ghi chú tại máy.
- Báo cáo được sinh trong `output/`; file Excel nguồn riêng và báo cáo được loại khỏi Git theo `.gitignore` để tránh vô tình công khai dữ liệu vận hành.

## 3. Hướng dẫn sử dụng

### Cách 1: Chạy giao diện Web trực quan (Khuyên dùng khi demo phỏng vấn)
```bash
python app.py
```
Sau đó trình duyệt tự mở tại `http://127.0.0.1:8501`.
1. Nhấn **"Chạy thử Dữ liệu Mẫu ngay"** để chạy ngay bộ dữ liệu [`data/sample_orders_dirty.csv`](data/sample_orders_dirty.csv) đối chiếu với [`data/master_products.csv`](data/master_products.csv).
2. Hoặc upload file `.csv` / `.xlsx` của bạn, chọn chế độ **Offline** hoặc nhập **Gemini / OpenAI API Key**.
3. Lọc xem các dòng `NEEDS_REVIEW` (tô đỏ), `AUTO_FIXED` (tô vàng) và tải về file báo cáo `.xlsx` hoặc `.csv`.

### Cách 2: Chạy tự động qua dòng lệnh (CLI Batch Automation)
```bash
python cli.py --input data/sample_orders_dirty.csv --master data/master_products.csv --out output
```
Kết quả sẽ được xuất vào thư mục `output/`.

### Chạy kiểm thử tự động (Unit & Integration Tests)
```bash
python -m unittest discover -s tests -v
```

## 4. Ghi chú trả lời phỏng vấn (Dành cho ứng viên)
- **Tại sao không tin AI 100%?** Trong bài toán nghiệp vụ, LLM chỉ dùng cho phần *dữ liệu phi cấu trúc* (phân loại `Ghi Chú Khách Hàng`), còn phép tính tiền, định dạng ngày/SĐT và đối chiếu giá dùng quy tắc Python tất định (`deterministic`). Quy tắc này có thể kiểm thử, nhưng dữ liệu hoặc định dạng ngoài phạm vi hỗ trợ vẫn cần được con người xác nhận.
- **Xử lý khi AI trả về sai format hoặc lỗi mạng?** Prompt ép `responseMimeType: "application/json"`, validate các nhãn hợp lệ trên server Python, và có cơ chế fallback an toàn để tool không bao giờ bị treo giữa chừng trong lúc vận hành.
- **Human-in-the-loop là gì?** Tool tự động chuẩn hóa một số lỗi định dạng (`AUTO_FIXED`) và gắn cờ `NEEDS_REVIEW` cho các vấn đề được quy tắc phát hiện (sai tiền, lệch giá gốc, thiếu thông tin) để nhân viên xác nhận.
