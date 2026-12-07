# CDPA: Khởi tạo model lúc mở tab, không kiểm tra ở ranh giới Send

Ngày: 2026-12-07 (JST). Repo FJP `C:\Users\DuongNH66\Desktop\git\cdpa-develop`, branch `feat/solo-coordinator-workflow`. Không sửa mã nguồn G6 `develop`.

## Nguyên nhân gốc

- `ChatGPTPage.set_text()` từng kiểm tra model khi điền prompt và `send()` kiểm tra thêm hai lần trước click. Gate chặn quá muộn khiến prompt đã chuẩn bị nhưng task bị BLOCKED.
- Nhãn chọn model trả phí có thể rút gọn (chỉ `Extra High`), mang tên `GPT-6.2 Extra High`, hoặc lưu model riêng trong thuộc tính `data-model-selection-label`. Parser cũ chỉ nhận một số chuỗi, báo nhầm dù model đang đúng.
- G6 9222 dùng giao diện Free chỉ có nút `Think`; endpoint lại có thể lưu model yêu cầu GPT-6/Extra High. Gate `allow_free_model_default=False` trước đây coi Free UI là lỗi dù model picker trả phí không hề tồn tại.

## Hợp đồng mới

1. **Tab mới hoặc tab vật lý được mở lại:** trước khi tạo/điền prompt, CDPA nhận diện đúng giao diện hiện có và thiết lập model/thinking một lần. Khi thất bại thì không báo thành công và không Send.
2. **Role route sang tab đang online, hoặc New Chat ngay trên tab đó:** không mở picker, không chọn lại model, không đọc UI model. Cache được lưu cùng role để tránh thao tác lặp sau khi worker tạo wrapper mới.
3. **Send:** `set_text()` và `send()` không gọi model-picker, không kiểm tra model hay cờ model đã chọn. Chỉ còn các kiểm tra độc lập: ownership, composer, attachments, nguồn gốc request, durable Send/ledger.
4. **Paid UI:** parser chấp nhận nhãn phiên bản có tiền tố GPT và nhãn compact; lấy đúng model từ `data-model-selection-label`, effort từ `data-selected-reasoning-effort` nếu thiếu nhãn. Đang dùng High nhưng UI đã Extra High/Pro thì chấp nhận, không mở menu chỉ để hạ effort. Nếu không đọc được nhãn rút gọn trên tab *mới*, thử chọn từ picker thật thay vì BLOCK ngay. Fallback chỉ trong phạm vi chính sách endpoint; không tự biến model khác thành model mong muốn.
5. **Free UI (bao gồm G6 9222):** không ép tìm model trả phí. Chỉ kiểm tra nút `Think` hiện có, bật nếu chưa bật trên tab vừa mở; nếu đã bật thì không click. Quy tắc Free ưu tiên khả năng thực của UI hơn model/effort lưu chung trong endpoint.
6. **Resume từ model BLOCKED:** phải đối soát ledger trước mọi Send. Tab được mở lại thì thiết lập model; tab online thì không kiểm tra model lại. Không Send replay nếu request gốc đã được xác nhận.

## Hồi quy

- `tests/test_cdpa_model_tab_initialization.py`: kiểm tra tab mới, route tab online, New Chat trên tab đang online, trang bị mất/mở lại, đổi cấu hình, chứng chỉ bền vững, thất bại trước prompt.
- `tests/test_chatgpt_model_gate.py`: Free Think với endpoint 9222 có model preference Paid, nhãn Paid dạng GPT-6/GPT-6.2, thuộc tính model DOM, mức effort cao hơn yêu cầu, fallback, nhãn không nhận diện được.
- Các bộ kiểm thử ChatGPT, worker, Resume/repair, pre-send được chạy lại trước khi commit.
- `py_compile` và `git diff --check` đã PASS.

## Phạm vi triển khai

Chưa sửa G6 `develop`, chưa push, chưa thay đổi Chrome 9222 hoặc Send prompt P2-B. Reload chỉ được thực hiện với worker điều phối FJP khi không có task đang RUNNING. Trước khi Resume P2-B phải xác minh ledger và trạng thái prompt chưa Send để tránh lặp gửi.
