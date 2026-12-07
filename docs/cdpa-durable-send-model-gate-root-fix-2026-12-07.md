# CDPA: Root fix for repeated model gate at durable Send

Ngày 2026-12-07 (JST).

## Root cause

Dù đã dời lựa chọn model sang lúc mở tab ở `ChatGPTPage`, `DurableSendBlock.run()` vẫn gọi `context.client.verify_model_effort()` trước khi chuyển ledger sang SENDING. Nhánh này dùng `allow_change=False`, gây `model_verification_blocked: exact task tab does not show required Extra High` khi tab đang online ở Medium hoặc khi DOM picker hiển thị sai nhãn. Đây là nguyên nhân P2-B vẫn BLOCKED sau hai lần Resume đã được API chấp thuận.

## Thay đổi

Xóa đúng đoạn model/effort verification tại `src/playwright_auto/durable_blocks.py`. Giữ nguyên đối soát task/team ownership, prompt chính xác, attachment, upload receipt, baseline, durable ledger, giới hạn Send và xác nhận Send. Không mở model menu hay đọc model tại Send, kể cả khi worker Resume một prompt đã được chuẩn bị. Các quy tắc chọn model một lần khi mở tab/Free Think vẫn nằm ở `CDPAWorker._initialize_model_on_open()`.

## Kiểm thử

- Test mới `test_durable_send_does_not_recheck_model_after_open` dùng fake client có `model_effort_gate_required=True` và `verify_model_effort()` cố ý ném exception: `DurableSendBlock` không gọi hàm này; ledger chuyển SENT với đúng 1 lần Send.
- Trên FJP: `tests/test_durable.py tests/test_cdpa_model_tab_initialization.py` → **60 passed, 0 failed**.
- Trên G6: cùng 2 file → **61 passed, 0 failed**.
- Sau commit phải xác minh Git sạch; FJP worker chỉ reload khi không có RUNNING tasks. Giữ Chrome 9222, không reload worker G6, không push.
