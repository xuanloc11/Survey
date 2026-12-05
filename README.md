# SurveyForm (SurveyProject)

Hệ thống khảo sát xây dựng bằng **Python/Django**: tạo khảo sát, thêm câu hỏi/lựa chọn, thu thập phản hồi, giới hạn truy cập (mật khẩu/whitelist), giới hạn số lượt, và xuất kết quả **CSV/Excel**.

## Tính năng chính

- **Quản lý khảo sát**: tạo/sửa/xóa mềm, bật/tắt hoạt động, thời gian bắt đầu/kết thúc; giữ, thay hoặc gỡ ảnh tiêu đề ngay trong trình soạn và biểu mẫu chỉnh sửa.
- **Danh sách khảo sát**: tìm kiếm, lọc trạng thái và phân trang; thao tác hiển thị theo quyền.
- **Thùng rác**: chủ khảo sát có thể khôi phục khảo sát đã xóa về trạng thái nháp, giữ nguyên câu hỏi và phản hồi.
- **Câu hỏi**: text / single choice / multiple choice, bắt buộc/không bắt buộc, sắp xếp thứ tự.
- **Soạn câu hỏi**: lưu tự động theo từng câu, hiển thị trạng thái và cho phép thử lại khi lỗi; lựa chọn được quản lý trong đúng câu hỏi.
- **Xem trước**: chủ khảo sát và người chỉnh sửa có thể thử biểu mẫu nháp, kiểm tra câu trả lời mà không lưu phản hồi hoặc tệp thử nghiệm.
- **Gửi phản hồi**: kiểm tra câu bắt buộc và lựa chọn ở server, giữ nội dung đã nhập khi có lỗi, hiển thị lỗi tại từng câu hỏi.
- **Tệp đính kèm**: ảnh/video theo MIME khai báo, tối đa 20 MiB/tệp; lưu phản hồi và tệp cùng giao dịch, dọn tệp đã lưu nếu giao dịch thất bại.
- **Ảnh câu hỏi**: kiểm tra nội dung ảnh hợp lệ và định dạng được hỗ trợ, tối đa 20 MiB; tải lỗi giữ nguyên ảnh cũ, dọn tệp ảnh vừa lưu nếu cập nhật câu hỏi thất bại.
- **Giới hạn truy cập**:
  - **Mật khẩu khảo sát** (hash bằng Django).
  - **Whitelist email**: yêu cầu đăng nhập bằng email có trong danh sách, mỗi dòng một địa chỉ.
    Danh sách mới hoặc đã sửa được kiểm tra định dạng, chuẩn hóa chữ thường và loại email trùng.
    Whitelist không cấp quyền xem hoặc xuất kết quả; các quyền này theo vai trò cộng tác viên.
  - **One response only** (mỗi người/thiết bị chỉ trả lời 1 lần tùy cấu hình).
  - **Max responses**: để trống để không giới hạn hoặc đặt số nguyên từ 1 trở lên; tạm dừng nhận phản hồi khi đạt giới hạn.
- **Chống spam**: Cloudflare Turnstile (áp dụng cho người dùng chưa đăng nhập).
- **Xem lại phản hồi** (nếu bật) hoặc **gửi email xác nhận** (nếu bật).
- **Báo cáo**: lọc theo ngày và tài khoản liên kết, phân trang từng phản hồi; thống kê và file **CSV/Excel** dùng chung bộ lọc.

## Tech stack

- Python + Django 5.x
- PostgreSQL (`psycopg2-binary`), hoặc SQLite cho phát triển cục bộ/kiểm thử
- Export Excel: `openpyxl`
- Captcha verify: `requests`

## Cấu trúc thư mục (phần quan trọng)

- `SurveyProject/`: cấu hình project (settings/urls/wsgi/asgi)
- `surveys/`: app nghiệp vụ
  - `models.py`, `forms.py`, `migrations/`
  - `views/`: tách view theo nhóm
    - `auth.py`, `pages.py`, `survey.py`, `questions.py`, `take.py`, `results.py`, `api.py`, `errors.py`, `utils.py`
  - `urls.py`
- `templates/`: giao diện Django templates
- `static/`: CSS/asset
- `media/`: file upload (ảnh header, avatar, ...)

## Yêu cầu

- Python 3.10+ (khuyến nghị)
- PostgreSQL đã cài và có database, hoặc dùng SQLite có sẵn trong Python

## Cài đặt & chạy dự án

### 1) Tạo môi trường và cài dependencies

```bash
python -m venv .venv
# Windows PowerShell
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

### 2) Cấu hình biến môi trường

Project đọc biến môi trường qua `python-dotenv`. Tạo file `.env` ở thư mục gốc:

```bash
copy env.example .env
```

Sau đó chỉnh các biến trong `.env` (hai file `env.example` và `.env.example` có cùng nội dung).
`DJANGO_SECRET_KEY`, `DJANGO_DEBUG` và `DJANGO_ALLOWED_HOSTS` được đọc trực tiếp từ môi trường hoặc `.env`.
Khi triển khai, đặt khóa bí mật riêng, `DJANGO_DEBUG=False` và danh sách hostname phù hợp.

### 3) Cấu hình database

Mặc định dùng **PostgreSQL**. Tạo database `surveydb` và đặt `DB_ENGINE`, `DB_NAME`, `DB_USER`,
`DB_PASSWORD`, `DB_HOST`, `DB_PORT` trong `.env`; không cần sửa mã nguồn.

Để chạy nhanh bằng **SQLite**, thay hai biến trong `.env`:

```dotenv
DB_ENGINE=django.db.backends.sqlite3
DB_NAME=db.sqlite3
```

Đường dẫn SQLite tương đối được tính từ thư mục gốc dự án. Có thể dùng `DB_ENGINE=sqlite3`
làm tên viết tắt. Nếu `DATABASE_URL` có giá trị, URL này được ưu tiên hơn mọi biến `DB_*`;
URL PostgreSQL mặc định bật SSL, URL SQLite không nhận tùy chọn SSL. Xóa giá trị `DATABASE_URL`
nếu muốn chuyển sang cấu hình cục bộ.

### 4) Migrate database + tạo admin

```bash
python manage.py migrate
python manage.py createsuperuser
```

### 5) Chạy server

```bash
python manage.py runserver
```

- Trang chủ: `http://127.0.0.1:8000/`
- Admin: `http://127.0.0.1:8000/admin/`

## Luồng sử dụng nhanh (không cần UI demo)

1. Đăng nhập → vào **My Surveys**
2. Tạo survey (mặc định tạo dạng nháp) → thêm câu hỏi / lựa chọn
3. Xuất bản survey (bật active) → copy link chia sẻ
4. Người dùng vào link → nhập mật khẩu (nếu có) → làm khảo sát
5. Chủ survey xem **results** hoặc export CSV/Excel
6. Vào **Khảo sát của tôi** để tìm/lọc khảo sát; khảo sát đã xóa nằm trong **Thùng rác** của chủ khảo sát
7. Khôi phục khảo sát về **nháp**, kiểm tra nội dung rồi xuất bản lại khi sẵn sàng

## Kiểm thử

Chạy kiểm thử bằng SQLite trong bộ nhớ để không tác động đến database đang dùng
(Windows PowerShell, sau khi kích hoạt `.venv`):

```powershell
$env:DATABASE_URL = ''
$env:DB_ENGINE = 'sqlite3'
$env:DB_NAME = ':memory:'
python manage.py check
python manage.py test
```

Các biến trên chỉ áp dụng cho phiên terminal hiện tại. Xóa chúng hoặc mở terminal mới
để dùng lại cấu hình `.env`.

Kiểm thử bao phủ danh sách/thùng rác, kiểm tra câu trả lời, captcha giả lập, rollback
khi lưu tệp thất bại, quyền xem kết quả và bộ lọc/xuất dữ liệu theo múi giờ. Sau lỗi gửi,
người trả lời cần chọn lại tệp đính kèm vì trình duyệt
không khôi phục nội dung của trường tải tệp.

## Xem và xuất kết quả

- Bộ lọc ngày bao gồm cả ngày bắt đầu và kết thúc, theo múi giờ của ứng dụng.
- Nhóm người trả lời dựa trên tài khoản liên kết hiện tại. Phản hồi của tài khoản đã xóa thuộc nhóm **Không gắn tài khoản**.
- Danh sách hiển thị 12 phản hồi mỗi trang; thống kê và file xuất gồm tất cả phản hồi khớp bộ lọc.
- File xuất chỉ có các câu hỏi nhận câu trả lời, bỏ qua khối tiêu đề/mô tả/hình ảnh/video.
- Tab **Kết quả** trong trình soạn dùng cùng cách tính với trang kết quả đầy đủ: giữ đáp án đã đổi tên hoặc xóa khỏi lựa chọn hiện tại, gộp nhãn trùng và tính tỷ lệ trên tổng lượt chọn. Mẫu câu trả lời văn bản và tệp hiển thị tối đa 10 mục mới nhất.
- CSV có một BOM UTF-8; nội dung có thể bị bảng tính hiểu là công thức được thêm dấu nháy đơn. Excel lưu tiêu đề và câu trả lời dưới dạng văn bản.

## Lưu nội dung khi soạn khảo sát

Trình soạn hiển thị nội dung đang chờ lưu, đang lưu hoặc đã lưu. Nếu mất kết nối hay
server từ chối nội dung, câu trả lời đang soạn vẫn ở trên trang; kiểm tra lỗi và chọn
thử lại. Trình duyệt cảnh báo khi rời trang có thay đổi chưa lưu. Thao tác xuất bản
và lưu nháp chờ lưu nội dung câu hỏi thành công trước khi tiếp tục.

API kiểm tra JSON và kiểu dữ liệu trước khi ghi. Sắp xếp yêu cầu đủ danh sách câu hỏi
với thứ tự liên tiếp; toàn bộ thay đổi được ghi trong cùng giao dịch. Trình soạn gắn
UUID `request_id` vào mỗi lần thêm/nhân bản câu hỏi; thử lại cùng nội dung và mã thao tác
trả về đúng câu hỏi đã tạo. API trả HTTP 409 nếu mã đã dùng với nội dung khác hoặc
câu hỏi đã bị xóa. Chạy `python manage.py migrate` để tạo bảng lưu mã thao tác trước
khi dùng phiên bản này.

Nút **Xem trước** chờ lưu câu hỏi thành công rồi mở biểu mẫu thử nghiệm. Chế độ này
chỉ dành cho chủ khảo sát và người chỉnh sửa, kể cả khi khảo sát chưa xuất bản hoặc
đã hết hạn/đủ phản hồi. Nút **Kiểm tra câu trả lời** chạy cùng quy tắc kiểm tra dữ liệu
như biểu mẫu thật nhưng không lưu phản hồi, tệp, trạng thái đã tham gia hoặc gửi email.
Mật khẩu, whitelist, lịch mở và captcha không được thử trong chế độ này; dùng đường
link chia sẻ khi cần kiểm tra điều kiện truy cập thực tế.

## Ghi chú cấu hình

### Email (Resend SMTP)

Trong `SurveyProject/settings.py` đang dùng:

- `EMAIL_HOST = smtp.resend.com`
- `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` lấy từ `.env`

### Cloudflare Turnstile

Biến môi trường:

- `CLOUDFLARE_TURNSTILE_SITE_KEY`
- `CLOUDFLARE_TURNSTILE_SECRET_KEY`

Nếu không cấu hình, phần captcha có thể không hoạt động đúng cho user ẩn danh.

## Tài liệu

- Báo cáo: `docs/BaoCao_HeThong_KhaoSat_HCMUTE_Survey.docx`
