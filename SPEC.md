# SPEC — AI Job Hunter

## 1. Mục tiêu

Tìm các vị trí PhD và industry đang tuyển, đánh giá theo profile
người dùng, tạo hồ sơ cho mọi vị trí được shortlist và hiển thị
kết quả trên dashboard localhost.

Phạm vi toàn cầu, ưu tiên EU. Nguồn gồm website trực tiếp của
đại học, trang tuyển dụng, HR profile, LinkedIn và nguồn liên quan.

Đầu ra gồm thông tin job, đánh giá, bộ hồ sơ, phương thức và link
nộp. Không tự động nộp hồ sơ.

## 2. Năm agent cố định

### Discovery / Source Scout

- Gồm hai luồng chạy song song (Producer–Consumer) trong pha Discovery:
  - **SourceFinder**: Tự động tìm kiếm website tuyển dụng của trường đại học, viện nghiên cứu và startup theo từng quốc gia bằng nguồn miễn phí không cần API key mới (ROR API cho đại học/viện nghiên cứu và DuckDuckGo HTML/Lite cho truy vấn PhD/startup), kiểm tra HTTP/khả năng trích xuất và lưu các nguồn hợp lệ vào `output/sources_seeds.json`.
  - **DiscoveryScout**: Quét song song nhiều nguồn (`DEFAULT_EU_SEEDS` + `sources_seeds.json` + nguồn mới do `SourceFinder` đẩy vào) và tải song song các trang chi tiết để tăng tốc độ thu thập.
- Tìm vị trí đang tuyển có thông tin cụ thể và nguồn đối chiếu.
- Ghi vào Excel chung.
- Ngày đầu: 500 vị trí; mỗi ngày sau: 200 vị trí mới.
- Đây là số vị trí trước bước đánh giá phù hợp, không phải
  số nguồn website hay số vị trí shortlist.
- Không tính bản ghi trùng là vị trí mới.
- Nếu không đủ, giữ số đã xác minh và báo thiếu.

### Curator

- Chuẩn hóa danh sách, kiểm soát trùng và trạng thái tuyển dụng.
- Không gộp chỉ vì cùng trường hoặc chức danh tương tự.
- Giữ riêng vị trí khác giáo sư, JD hoặc nhóm tuyển dụng,
  kể cả khi có thể thuộc cùng dự án.
- Vị trí hết hạn/ngừng tuyển vẫn được giữ với trạng thái “đã đóng”.

### Profile & Match Expert

- Đọc toàn bộ tài liệu trong thư mục Profile.
- Tổng hợp ngành, kiến thức cốt lõi, chuyên ngành, điểm mạnh và
  khoảng trống; trình người dùng xác nhận trước lượt tìm đầu.
- Mọi thay đổi profile phải được duyệt trước khi lưu.
- Đánh giá từng JD theo core knowledge và chuyên ngành,
  không chỉ dựa vào keyword hoặc chức danh.
- PhD: dùng tiêu chí đánh giá học thuật/học bổng tương ứng.
- Industry: dùng tiêu chí HR/hiring manager tương ứng.
- Phân biệt tiêu chí được công bố với nhận định của expert.
- Chấm mức phù hợp 0–100%; nhóm ít phù hợp nhất là 0–15%.
  Điểm không phải xác suất được tuyển.
- Expert quyết định shortlist theo từng JD và giải thích lý do;
  không dùng ngưỡng điểm cố định.
- Vị trí không được chọn vẫn giữ trong danh sách cùng điểm.
- JD thiếu thông tin: đánh giá tạm, nêu thông tin thiếu và
  mức độ chưa chắc chắn.

### Writer Mentor

- Tạo bộ hồ sơ cho mọi vị trí được shortlist.
- Dựa trên profile đã xác nhận và yêu cầu thực tế của JD.
- Thể hiện “why me” bằng bằng chứng; không bịa, phóng đại
  hoặc ép profile khớp vị trí.
- Tạo CV, cover letter, answers và tài liệu khác theo yêu cầu JD.
- Theo ngôn ngữ JD yêu cầu; mặc định tiếng Anh.
- Trao đổi và sửa hồ sơ dựa trên phản biện của Reviewer.

### Expert Reviewer

- Đóng vai chuyên gia phù hợp: giáo sư, hiring manager,
  lãnh đạo chuyên môn hoặc tương đương.
- Kiểm tra sự thật, độ phù hợp, lập luận, tính đầy đủ và nhất quán.
- Phản biện Writer bằng bằng chứng; Writer được phản biện lại.
- Quyết định hồ sơ đạt hay còn vấn đề, kèm lý do.

## 3. Luồng xử lý

Thiết lập:
Profile → Expert tổng hợp → Người dùng xác nhận.

Mỗi lượt chạy:
Discovery → Curator → Matcher → Shortlist
→ Writer ↔ Reviewer → Lưu kết quả trên Drive
→ Drive đồng bộ về máy → Dashboard localhost cập nhật.

Các bước dùng chung định danh job để liên kết dữ liệu và hồ sơ.

## 4. Vòng Writer–Reviewer

Một vòng = Writer tạo/sửa hồ sơ → Reviewer đánh giá lại.
Tối đa 30 vòng cho mỗi bộ hồ sơ.

Reviewer xác nhận dừng sớm khi:
- Thông tin có căn cứ, không bịa hoặc phóng đại.
- Hồ sơ thể hiện độ phù hợp và “why me” bằng bằng chứng.
- Đủ tài liệu theo yêu cầu; nội dung nhất quán.
- Không còn lỗi nghiêm trọng hoặc yêu cầu sửa quan trọng
  chưa được xử lý.
- Có kết luận chấp nhận và nêu hạn chế còn lại.

Thiếu dữ kiện chỉ người dùng cung cấp được: tạm dừng bộ hồ sơ
liên quan để hỏi, không tự suy diễn.

Hết 30 vòng mà chưa đạt: lưu bản hiện tại, ghi “chưa đạt”
và liệt kê vấn đề còn lại. Không tiếp tục vượt giới hạn.

Kết luận đạt là đánh giá chất lượng hồ sơ, không bảo đảm trúng tuyển.

## 5. Định dạng dữ liệu

Một file Excel dùng chung:
- All_Jobs: toàn bộ vị trí, nguồn, trạng thái, điểm, lý do
  chọn/loại, mức độ chưa chắc chắn và liên kết hồ sơ.
- Shortlist: các vị trí expert chọn.
- Low_Match: các vị trí được chấm 0–15%.
- Sources: danh sách website nguồn (mặc định và do SourceFinder phát hiện),
  quốc gia, loại nguồn, trạng thái HTTP/trích xuất và số vị trí lấy được.

Shortlist và Low_Match được cập nhật từ All_Jobs, không phải
các danh sách độc lập. Vị trí bị loại có thể nằm ngoài khoảng 0–15%.

Mỗi job shortlist có một thư mục riêng chứa:
- Hồ sơ ứng tuyển theo JD.
- Log trao đổi Writer–Reviewer.
- Kết luận Reviewer và vấn đề còn lại.
- Thông tin job, phương thức và link nộp.

Excel, hồ sơ và tiến độ được lưu trên Google Drive.

Nguồn profile trên máy:
G:\My Drive\AI_Agents(2)\Profile

Colab dùng thư mục Drive tương ứng, không dùng trực tiếp ổ G:.

## 6. API và model

Theo yêu cầu chuyển khỏi TeamSoclo ngày 2026-12-10, notebook chính dùng FCC:
- FCC chạy trong cùng Colab runtime với pipeline, tại http://127.0.0.1:8082/v1.
- Giao thức Chat Completions; không chuyển tiếp Authorization qua redirect.
- NVIDIA mặc định: NVIDIA_NIM_API_KEY, model nvidia_nim/nvidia/nemotron-3-ultra-550b-a55b.
- OpenRouter là lựa chọn tường minh: OPENROUTER_API_KEY, model open_router/openrouter/free.
- Model ID và pin free-claude-code==6.19.58 lấy từ notebook FCC do người dùng cung cấp.
- Ảnh Colab của người dùng xác nhận hai provider trả lời thử thành công;
  chưa xác nhận JSON, chất lượng đánh giá hoặc chạy đủ 500 vị trí.
- Gemini không bắt buộc và không tự dùng/fallback vì người dùng báo lỗi.
- Cả năm role dùng model FCC được chọn; không giữ override model TeamSoclo.
- Chỉ đọc Secret của provider đã chọn sau approval; restart FCC do setup sở hữu
  để nạp key mới. Server không thuộc setup trên cổng 8082 phải được người dùng xử lý.
- Kiểm tra một phản hồi JSON synthetic trước khi đọc Profile/chạy pipeline;
  lỗi phải dừng và không tự đổi model/provider. Không mặc định bật JSON mode
  vì pipeline hiện nhận JSON từ nội dung Chat Completions.
- Giữ mục tiêu 500 vị trí lần đầu / 200 vị trí mới các lần sau, approval,
  xác nhận Profile, checkpoint và resume. Không xoá lịch sử để ép về lượt đầu.
- Cấu hình TeamSoclo legacy trong thư viện được giữ để tương thích;
  notebook FCC không yêu cầu TEAMSOCLO_API_KEY.

Không ghi giá trị key vào code, Excel, log hoặc tài liệu.

Tên model là ID theo danh sách của dịch vụ.
Không tự giả định model khác hoặc đổi provider khi xảy ra lỗi. Endpoint FCC
được đối chiếu từ source notebook người dùng cung cấp; khả năng JSON cần preflight.

Không đặt thêm trần chi phí API. Giới hạn vận hành là số vị trí
và tối đa 30 vòng cho mỗi bộ hồ sơ; không bỏ approval gate hiện có.

## 7. Colab, Drive và dashboard

- Người dùng tự mở Colab và bấm chạy mỗi ngày.
- Main Application notebook:
  AI_Job_Hunter_Colab_Agent.ipynb
- Main notebook và private bundle giữ quan hệ hash-pinned.
- Discovery notebook riêng, nếu dùng, là optional;
  không thay thế main Application notebook.
- Lưu tiến độ để tiếp tục phần còn dở khi Colab bị ngắt,
  tránh làm lại phần đã hoàn thành.
- Google Drive đồng bộ kết quả về máy.
- Dashboard localhost tự đọc dữ liệu đã đồng bộ và cập nhật
  danh sách, điểm, shortlist, trạng thái hồ sơ, log và link nộp.
- Dashboard là snapshot mirror, không có quyền chạy agent,
  gọi model/API hoặc retry yêu cầu.
- Khả năng đồng bộ/hiển thị của code hiện tại cần kiểm chứng;
  đây là hành vi yêu cầu, chưa phải tuyên bố đã triển khai.

## 8. Ranh giới engineering và dữ liệu

engineering_changes:
- Coding agent chỉ sửa code, schema, test, generator và tài liệu.
- Kiểm thử offline bằng fixture synthetic/injected transport.
- Không tự chạy notebook product, gọi API thật, tìm job live,
  đọc credential hoặc tạo/sửa dữ liệu profile thật.
- Không tự publish, deploy hoặc push.
- Build private artifact chỉ theo task build riêng được yêu cầu.

product_runtime_steps:
- Người dùng upload/mở notebook và bundle phù hợp trên Colab.
- Runtime tuân thủ approval/ledger gate trước khi đọc Secret
  và thực hiện các bước live.
- Người dùng xác nhận hiểu biết về profile và duyệt thay đổi.
- Kết quả private được lưu trên Drive.

Public chỉ gồm code, schema, synthetic fixture và tài liệu sanitize.
Profile, CV, key, approval, ledger, checkpoint, hồ sơ ứng tuyển
và dữ liệu runtime thật không đưa lên public GitHub hoặc Memorix.

## 9. Kiểm chứng và bàn giao

Kiểm chứng:
- Đếm đúng vị trí mới, xử lý trùng và trạng thái đóng.
- Đánh giá theo chuyên môn và có lý do shortlist.
- Tạo hồ sơ cho mọi vị trí shortlist.
- Tuân thủ giới hạn vòng và điều kiện dừng.
- Lưu/khôi phục tiến độ.
- Dashboard đọc đúng kết quả đã đồng bộ.

Báo cáo riêng engineering_changes và product_runtime_steps.
Nêu file thay đổi, lệnh kiểm chứng, kết quả và giới hạn.

Dùng đúng nhãn:
CODE_EXISTS, TESTED_LOCAL, TESTED_ISOLATED,
READY_NOT_EXECUTED, TESTED_COLAB, REAL_API.

Không coi test offline hoặc build thành công là bằng chứng
đã chạy Colab hay gọi API thật.