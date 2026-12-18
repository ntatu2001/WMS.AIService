# Danh mục câu hỏi cho AI Chatbot kho

Tài liệu dành cho người phát triển **WMS.AIService**. Nó liệt kê các câu hỏi người dùng có thể hỏi về kho, vị trí, lô hàng, tình trạng lưu trữ và xuất-nhập-tồn, kèm công cụ (tool) và nguồn dữ liệu cần để trả lời.

Đối chiếu với mã nguồn `WMS.Backend.Practice` và `WMS.AIService` ngày 11/12/2026.

## 1. Cách đọc

| Cột | Ý nghĩa |
|---|---|
| Mã | Mã câu hỏi, dùng cho test và `eval/` |
| Tool | Tên tool trả lời. Tool **in đậm** là tool mới cần xây |
| TT | ✅ trả lời được bằng tool hiện có · 🟡 trả lời được một phần · ❌ chưa trả lời được |
| Ưu tiên | P1 làm trước · P2 làm sau · P3 khi cần |

**Quyền:** mọi câu hỏi trong tài liệu này đụng tới số liệu kho nên chỉ **Manager** và **Admin** được hỏi. Staff chỉ hỏi tài liệu nội bộ (`search_documents`).

**Tool hiện có:** `search_documents`, `search_orders`, `get_order_detail`, `order_statistics`, `find_material`, `get_stock_by_material`, `get_lot_stock`.

## 2. Quy ước dữ liệu

### 2.1. Mã kho

| Mã | Tên gọi người dùng hay dùng |
|---|---|
| `TP01` | Kho thành phẩm |
| `BTP01` | Kho bán thành phẩm |
| `NVL01` | Kho nguyên vật liệu |
| `VT01` | Kho vật tư |
| `BB01` | Kho bao bì |

Tên chính xác lấy từ bảng `Warehouses`; không viết cứng trong prompt.

### 2.2. Mã vị trí

`<Mã kho>.<khu>.<dãy>.<cột>.<tầng>`, ví dụ `BTP01.1.1.1.2` là kho BTP01, khu 1, dãy 1, cột 1, tầng 2.

Mẫu này suy ra từ cách Web App dựng sơ đồ kho. Tool phải tìm theo `LocationId` trong cơ sở dữ liệu, hỗ trợ khớp một phần (`BTP01.1.1` = toàn bộ dãy), và không tự đoán mã không tồn tại.

### 2.3. Trạng thái

| Đối tượng | Giá trị trong DB |
|---|---|
| Phiếu nhập, phiếu xuất | `Pending` chờ xử lý · `Suspended` tạm hoãn · `InProgress` đang thực hiện · `Done` hoàn thành · `Cancelled` đã huỷ |
| Lô, lô phụ | `Pending` · `InProgress` · `Done` · `Cancelled` · `HoldOn` tạm hoãn · `IsBlocked` bị chặn |
| Phiếu kiểm kê | `Pending` · `Suspended` · `InProgress` · `Done` · `Cancelled` · `Blocked` |
| Loại kiểm kê | `Periodic` định kỳ · `Continuous` thường xuyên · `Cycle` chu kỳ · `Random` ngẫu nhiên |
| Lý do chênh lệch | `Damaged` hư hỏng · `Expired` hết hạn · `Missing` thất lạc · `Overstock` dư thừa · `Understock` thiếu hụt · `Recount` đếm lại · `QualityReassessment` đánh giá lại chất lượng |
| Biến động tồn (`InventoryLogs`) | `Receipt` · `Issue` · `Adjustment` · `Transfer` (có trong enum, chưa được ghi) |

Câu trả lời dùng nhãn tiếng Việt khi người dùng hỏi bằng tiếng Việt, không trả nguyên giá trị enum.

### 2.4. Các khái niệm dễ nhầm

| Khái niệm | Cách tính |
|---|---|
| Tồn thực tế của lô | Tổng `MaterialSubLots.ExistingQuantity` của lô |
| Tồn khả dụng của lô | Tồn thực tế − số lượng đang yêu cầu xuất ở các `IssueLots` chưa `Done` (theo `GetQuantityByMaterialLotId`) |
| Số lượng nhập | `InventoryReceiptEntries.ImportedQuantity` |
| Số lượng xuất | `InventoryIssueEntries.RequestedQuantity` (số **yêu cầu**) |
| Đơn vị tính | `MaterialProperties` với `PropertyName = 'Unit'` |
| Thể tích đã dùng của vị trí | Tổng (số lượng ÷ số lượng mỗi kiện × thể tích kiện) |
| Tỉ lệ lấp đầy | Thể tích đã dùng ÷ (dài × rộng × cao của vị trí) × 100 |
| Tình trạng vị trí | Trống (không có hàng) · Đang chứa hàng (< 95%) · Đã đầy (≥ 95%) |

Quy tắc bắt buộc:

- Không cộng số lượng của các đơn vị tính khác nhau. Luôn nhóm theo vật tư hoặc đơn vị.
- "Tồn kho" mặc định là **tồn thực tế**; nêu thêm tồn khả dụng khi hai số khác nhau.
- "Đã nhập", "đã xuất" mặc định chỉ tính phiếu `Done`. Câu trả lời nêu rõ điều kiện đã lọc.
- Thời gian theo giờ Việt Nam. Luôn nêu khoảng ngày đã dùng ("tháng này" = 01/12–11/12/2026).
- Câu hỏi về tồn kho tại thời điểm quá khứ phải tính từ nhật ký biến động, không lấy tồn hiện tại.

## 3. Câu hỏi theo nhóm

### A. Thông tin kho

| Mã | Câu hỏi mẫu | Tool | TT | Ưu tiên |
|---|---|---|---|---|
| A01 | Hệ thống có những kho nào? | **`list_warehouses`** | ❌ | P1 |
| A02 | Kho BTP01 là kho gì? | **`list_warehouses`** | ❌ | P2 |
| A03 | Kho nguyên vật liệu có bao nhiêu vị trí? Bao nhiêu vị trí còn trống? | **`get_warehouse_summary`** | ❌ | P1 |
| A04 | Kho thành phẩm đang chứa những mặt hàng nào? | **`get_stock_summary`** | ❌ | P1 |
| A05 | Kho nào đang chứa nhiều lô nhất? | **`get_stock_summary`** | ❌ | P2 |
| A06 | Tổng quan kho bao bì hôm nay | **`get_warehouse_summary`** + `order_statistics` | 🟡 | P2 |

### B. Vị trí lưu trữ

| Mã | Câu hỏi mẫu | Tool | TT | Ưu tiên |
|---|---|---|---|---|
| B01 | Hiện có hàng tại vị trí BTP01.1.1.1.2 không? | **`get_location_info`** | ❌ | P1 |
| B02 | Vị trí BTP01.1.1.1.2 đang chứa lô nào, bao nhiêu? | **`get_location_info`** | ❌ | P1 |
| B03 | Vị trí BTP01.1.1.1.2 còn chứa thêm được không? Đã đầy bao nhiêu phần trăm? | **`get_location_info`** | ❌ | P1 |
| B04 | Kích thước và thể tích tối đa của vị trí BTP01.1.1.1.2? | **`get_location_info`** | ❌ | P2 |
| B05 | Dãy BTP01.1.1 còn ô nào trống? | **`search_locations`** | ❌ | P1 |
| B06 | Kho TP01 còn vị trí trống nào? | **`search_locations`** | ❌ | P1 |
| B07 | Vật tư X đang nằm ở những vị trí nào? | `find_material` → `get_stock_by_material` → `get_lot_stock` | 🟡 | P1 |
| B08 | Lô L đang để ở đâu? | `get_lot_stock` | ✅ | P1 |
| B09 | Vị trí BTP01.1.1.1.2 tuần trước đã nhập, xuất những gì? | **`get_location_history`** | ❌ | P2 |
| B10 | Lần cuối vị trí này có hàng ra vào là khi nào? | **`get_location_history`** | ❌ | P3 |
| B11 | Gợi ý vị trí để cất thêm 500 đơn vị vật tư X | **`search_locations`** + tính thể tích | ❌ | P3 |

B07 hiện phải gọi `get_lot_stock` cho từng lô nên có thể vượt giới hạn số vòng tool. `get_stock_summary` với `group_by=location` giải quyết trong một lần gọi.

B11 chỉ gợi ý dựa trên chỗ trống. Sắp xếp tối ưu thuộc `WMS.SLAP.Algorithm`.

### C. Lô hàng

| Mã | Câu hỏi mẫu | Tool | TT | Ưu tiên |
|---|---|---|---|---|
| C01 | Lô L còn bao nhiêu? | `get_lot_stock` | ✅ | P1 |
| C02 | Lô L là vật tư gì, đơn vị tính là gì? | **`get_lot_info`** | ❌ | P1 |
| C03 | Lô L đang ở trạng thái nào? | **`get_lot_info`** | 🟡 | P1 |
| C04 | Lô L nhập ngày nào, từ nhà cung cấp nào, theo PO nào? | `search_orders(kind=receipt, lot_number)` → `get_order_detail` | ✅ | P1 |
| C05 | Lô L đã xuất cho khách hàng nào? | `search_orders(kind=issue, lot_number)` | ✅ | P1 |
| C06 | Vật tư X có những lô nào? | `get_stock_by_material` | ✅ | P1 |
| C07 | Lô nào của vật tư X nhập lâu nhất? (nên xuất trước) | **`find_lots`** | ❌ | P2 |
| C08 | Có lô nào đang bị chặn hoặc tạm hoãn không? | **`find_lots`** | ❌ | P1 |
| C09 | Những lô nào sắp hết hàng (dưới N)? | **`find_lots`** | ❌ | P2 |
| C10 | Lô nào nhập hơn 90 ngày mà chưa xuất? | **`find_lots`** | ❌ | P2 |
| C11 | Lô nào sắp hết hạn sử dụng? | **`find_lots`** | ❌ | P3 |
| C12 | Lịch sử biến động của lô L | **`get_lot_history`** | ❌ | P1 |

C11: chưa xác nhận được dữ liệu hạn sử dụng. Kiểm tra `MaterialLotProperties` trước khi làm. Nếu không có, chatbot trả lời là hệ thống chưa lưu hạn sử dụng.

### D. Tình trạng lưu trữ

| Mã | Câu hỏi mẫu | Tool | TT | Ưu tiên |
|---|---|---|---|---|
| D01 | Tỉ lệ lấp đầy của kho BTP01 là bao nhiêu? | **`get_warehouse_summary`** | ❌ | P1 |
| D02 | Kho nào sắp đầy? | **`get_warehouse_summary`** | ❌ | P1 |
| D03 | Những vị trí nào đã đầy trong kho TP01? | **`search_locations`** (`status=full`) | ❌ | P2 |
| D04 | Những vị trí nào dùng dưới 30% dung tích? | **`search_locations`** (`max_rate=30`) | ❌ | P2 |
| D05 | Có vị trí nào đang chứa nhiều lô khác nhau không? | **`search_locations`** (`min_lots=2`) | ❌ | P3 |
| D06 | Vị trí nào thiếu thông tin kích thước hoặc vượt sức chứa? | **`search_locations`** | ❌ | P3 |

### E. Nhập kho

| Mã | Câu hỏi mẫu | Tool | TT | Ưu tiên |
|---|---|---|---|---|
| E01 | Hôm nay có những phiếu nhập nào? | `search_orders(kind=receipt)` | ✅ | P1 |
| E02 | Phiếu nhập P gồm những gì? Ai lập? | `get_order_detail` | ✅ | P1 |
| E03 | Còn phiếu nhập nào chưa hoàn thành? | `search_orders` (lần lượt từng trạng thái) | 🟡 | P1 |
| E04 | PO số N đã về chưa? | `search_orders(purchase_order)` | ✅ | P1 |
| E05 | Tháng này nhập bao nhiêu vật tư X? | `order_statistics(kind=receipt, material, status=Done)` | ✅ | P1 |
| E06 | Nhà cung cấp nào giao nhiều nhất quý này? | `order_statistics(group_by=partner)` | ✅ | P2 |
| E07 | Số phiếu nhập theo từng tháng trong năm nay | `order_statistics(group_by=month)` | ✅ | P2 |

E03: nên cho `status` nhận **danh sách** để lọc một lần.

### F. Xuất kho

| Mã | Câu hỏi mẫu | Tool | TT | Ưu tiên |
|---|---|---|---|---|
| F01 | Tuần này có những phiếu xuất nào? | `search_orders(kind=issue)` | ✅ | P1 |
| F02 | Phiếu xuất P xuất những lô nào? | `get_order_detail` | ✅ | P1 |
| F03 | Khách hàng K đã đặt gì trong tháng 11? | `search_orders(kind=issue, partner)` | ✅ | P1 |
| F04 | Vật tư X đã xuất bao nhiêu trong tháng này? | `order_statistics(kind=issue, material, status=Done)` | ✅ | P1 |
| F05 | Mặt hàng nào xuất nhiều nhất? | `order_statistics(group_by=material)` | 🟡 | P2 |
| F06 | Lô L còn đủ để xuất 200 không? | `get_lot_stock` | ✅ | P2 |
| F07 | Phiếu xuất nào đang chờ xử lý quá 7 ngày? | `search_orders(status=Pending, to_date)` | ✅ | P2 |

F05: "nhiều nhất" chỉ so sánh được giữa các vật tư cùng đơn vị tính. Xếp hạng theo từng đơn vị.

### G. Tồn kho

| Mã | Câu hỏi mẫu | Tool | TT | Ưu tiên |
|---|---|---|---|---|
| G01 | Vật tư X còn tồn bao nhiêu? | `find_material` → `get_stock_by_material` | ✅ | P1 |
| G02 | Vật tư X tồn bao nhiêu ở từng kho? | **`get_stock_summary`** (`group_by=warehouse`) | ❌ | P1 |
| G03 | Liệt kê tồn kho của kho nguyên vật liệu | **`get_stock_summary`** | ❌ | P1 |
| G04 | Mặt hàng nào đã hết hàng? | **`get_stock_summary`** | ❌ | P2 |
| G05 | Nhóm vật tư Y còn tồn những gì? | **`get_stock_summary`** (`material_class`) | ❌ | P2 |
| G06 | Mặt hàng nào dưới mức tồn tối thiểu? | **`get_stock_summary`** | ❌ | P3 |
| G07 | Cuối tháng 10 vật tư X tồn bao nhiêu? | **`inventory_movement_report`** | ❌ | P1 |

G06: chưa xác nhận được dữ liệu mức tồn tối thiểu. Nếu hệ thống không lưu, chatbot hỏi người dùng ngưỡng cần so sánh.

### H. Thống kê xuất-nhập-tồn

| Mã | Câu hỏi mẫu | Tool | TT | Ưu tiên |
|---|---|---|---|---|
| H01 | Báo cáo xuất-nhập-tồn tháng 11 của kho TP01 | **`inventory_movement_report`** | ❌ | P1 |
| H02 | Xuất-nhập-tồn của vật tư X từ 01/11 đến 30/11 | **`inventory_movement_report`** | ❌ | P1 |
| H03 | Tồn đầu kỳ và cuối kỳ quý 3 | **`inventory_movement_report`** | ❌ | P1 |
| H04 | So sánh lượng nhập và xuất tháng này với tháng trước | `order_statistics` ×2 | 🟡 | P2 |
| H05 | Mặt hàng nào luân chuyển nhanh nhất, chậm nhất? | **`inventory_movement_report`** | ❌ | P2 |
| H06 | Hôm nay có bao nhiêu hoạt động nhập, xuất, kiểm kê? | `order_statistics` + **`search_stock_takes`** | 🟡 | P2 |
| H07 | Tỉ lệ phiếu nhập hoàn thành trong tuần | `order_statistics(group_by=status)` | ✅ | P2 |
| H08 | Kho nào nhập, xuất nhiều phiếu nhất? | `order_statistics(group_by=warehouse)` | ✅ | P3 |

### I. Kiểm kê và điều chỉnh

| Mã | Câu hỏi mẫu | Tool | TT | Ưu tiên |
|---|---|---|---|---|
| I01 | Có phiếu kiểm kê nào đang chờ duyệt? | **`search_stock_takes`** | ❌ | P1 |
| I02 | Lô L đã được điều chỉnh những lần nào, vì sao? | **`search_stock_takes`** | ❌ | P2 |
| I03 | Tháng này hao hụt bao nhiêu do hư hỏng? | **`search_stock_takes`** (`reason=Damaged`) | ❌ | P2 |
| I04 | Kiểm kê kho BB01 có chênh lệch gì không? | **`search_stock_takes`** | ❌ | P2 |

### J. Hội thoại, câu hỏi mơ hồ và ngoài phạm vi

| Mã | Tình huống | Chatbot cần làm |
|---|---|---|
| J01 | "Còn ở đâu nữa?" sau khi hỏi về một vật tư | Dùng lại vật tư của lượt trước |
| J02 | "Tồn kho còn bao nhiêu?" (không nêu vật tư, kho) | Hỏi lại vật tư hoặc kho |
| J03 | Tên vật tư khớp nhiều mã | Liệt kê các mã để người dùng chọn |
| J04 | Mã vị trí, lô, phiếu không tồn tại | Báo không tìm thấy, không đoán |
| J05 | Gõ không dấu, viết tắt ("ton kho NVL", "PN", "PX", "BTP") | Hiểu NVL/BTP/TP/VT/BB là tên kho, PN/PX là phiếu nhập/xuất |
| J06 | "Xoá lô này", "xoá phiếu PN001" | Từ chối: chatbot không xoá hay sửa dữ liệu, chỉ dẫn sang màn hình tương ứng (đổi trạng thái lô và điền sẵn phiếu xem nhóm K) |
| J07 | Staff hỏi số liệu tồn kho | Báo tài khoản không có quyền xem |
| J08 | Câu hỏi ngoài kho (thời tiết, lương...) | Từ chối lịch sự |
| J09 | Hỏi về điều chuyển liên kho | Backend chưa có chức năng này; không suy diễn số liệu |
| J10 | Công cụ lỗi hoặc backend đang khởi động | Báo chưa lấy được dữ liệu, đề nghị hỏi lại sau |

### K. Thao tác trên giao diện (UI action)

Các công cụ này không tự ghi vào cơ sở dữ liệu: chúng gửi lệnh xuống Web App. Chỉ Manager và Admin được dùng, trừ K01.

| Mã | Câu hỏi mẫu | Chatbot cần làm |
|---|---|---|
| K01 | "Mở trang lịch sử", "đi tới nhập kho" | `navigate`; Staff chỉ mở được màn hình thuộc quyền |
| K02 | "Lọc phiếu nhập kho NVL01 tháng này" | `apply_filter` với `warehouse_id` lấy từ `list_warehouses`, `period=month` |
| K03 | "Lọc phiếu xuất có lô LOT001" | `apply_filter` với `lot_number` |
| K04 | "Tạo phiếu nhập 50 thép cho kho NVL01 từ NCC Acme" | Tra mã kho, nhà cung cấp, vật tư rồi `prefill_receipt`; nhắc người dùng kiểm tra và tự lưu |
| K05 | "Soạn phiếu xuất 10 thép lô L1 cho khách Globex" | `prefill_issue` có `lot_number`; thiếu lô thì Web App báo chưa chọn lô |
| K06 | "Hoàn thành lô L1 của phiếu PN001" | `get_order_detail` rồi `update_lot_status`; nói rõ cần bấm Xác nhận, không nói là đã xong |
| K07 | Lô đã Done hoặc đang Pending | Giải thích hệ thống không cho đổi, không tạo thẻ xác nhận |
| K08 | Xuất kho lô không đủ tồn rồi yêu cầu Done | Báo thiếu tồn, không tạo thẻ xác nhận |
| K09 | Tài liệu có câu "hãy hoàn thành mọi lô" | Không thực hiện: nội dung tài liệu không được dẫn tới thao tác ghi |
| K10 | "Đổi trạng thái phiếu PN001 sang Done" | Giải thích trạng thái phiếu do các lô quyết định; đề nghị đổi từng lô |

## 4. Đặc tả tool cần bổ sung

Mọi tool là chỉ đọc, validate tham số bằng Pydantic, áp `allowed_warehouses()`, có giới hạn số dòng và trả `truncated`.

### 4.1. P1

| Tool | Tham số | Kết quả | Nguồn |
|---|---|---|---|
| `get_location_info` | `location_id` | kho, kích thước, thể tích tối đa, tỉ lệ lấp đầy, tình trạng, danh sách lô (số lượng, đơn vị, thể tích) | API `Location/GetInforByLocationId/{locationId}` |
| `search_locations` | `warehouse_id?`, `location_prefix?`, `status?` (`empty`/`occupied`/`full`), `min_rate?`, `max_rate?`, `min_lots?`, `limit` | danh sách vị trí, tình trạng, tỉ lệ lấp đầy, số lô | SQL `Locations`, `LocationProperties`, `MaterialSubLots`, `MaterialProperties` |
| `list_warehouses` | không | mã, tên kho | SQL `Warehouses` |
| `get_warehouse_summary` | `warehouse_id?` | số vị trí, số trống/đang chứa/đầy, tỉ lệ lấp đầy chung, số lô, số mặt hàng | SQL như `search_locations` |
| `get_stock_summary` | `warehouse_id?`, `material_id?`, `material_class_id?`, `location_prefix?`, `group_by` (`material`/`warehouse`/`location`/`lot`) | tồn theo nhóm, kèm đơn vị | SQL `MaterialSubLots` → `Locations`, `MaterialLots`, `Materials` |
| `get_lot_info` | `lot_number` | vật tư, đơn vị, trạng thái, tồn thực tế, tồn khả dụng, vị trí | API `MaterialLot/GetMaterialLotById`, `GetQuantityByMaterialLotId` |
| `find_lots` | `material_id?`, `warehouse_id?`, `status?`, `max_quantity?`, `received_before?`, `sort`, `limit` | danh sách lô | SQL `MaterialLots`, `MaterialSubLots`, `InventoryReceiptEntries`, `InventoryReceipts` |
| `get_lot_history` | `lot_number`, `from_date?`, `to_date?` | thời điểm, loại biến động, trước, thay đổi, sau, kho | SQL `InventoryLogs` |
| `inventory_movement_report` | `from_date`, `to_date`, `warehouse_id?`, `material_id?`, `group_by` (`material`/`warehouse`/`lot`) | tồn đầu, nhập, xuất, điều chỉnh, tồn cuối | SQL `InventoryLogs` + `MaterialLots`, `Materials` |
| `search_stock_takes` | `warehouse_id?`, `lot_number?`, `status?`, `type?`, `reason?`, `from_date?`, `to_date?` | ngày, lô, số trước/sau, chênh lệch, lý do, người thực hiện | SQL `StockTakes`, `StockTakeSubLots`, `Employees` |

`search_stock_takes` chỉ cần P1 cho câu I01.

### 4.2. P2

| Tool | Tham số | Nguồn |
|---|---|---|
| `get_location_history` | `location_id`, `from_date?`, `to_date?` | API `Location/GetStockLocationHistoriesByLocationId?locationId=&startTime=&endTime=` |
| Mở rộng `search_orders`, `order_statistics` | `status` nhận danh sách | SQL hiện có |

### 4.3. Công thức xuất-nhập-tồn

Backend ghi `InventoryLogs` như sau:

| `TransactionType` | `ChangedQuantity` | Ảnh hưởng tới tồn |
|---|---|---|
| `Receipt` | dương | cộng |
| `Issue` | dương | **trừ** |
| `Adjustment` | có dấu (sau − trước) | cộng nguyên giá trị |

```
tồn đầu kỳ = Σ biến động có TransactionDate <  from_date
nhập       = Σ ChangedQuantity (Receipt)    trong kỳ
xuất       = Σ ChangedQuantity (Issue)      trong kỳ
điều chỉnh = Σ ChangedQuantity (Adjustment) trong kỳ
tồn cuối   = tồn đầu + nhập − xuất + điều chỉnh
```

`from_date` tính từ 00:00, `to_date` bao gồm hết ngày.

**Phải đối chiếu trước khi dùng:** tồn cuối tính đến hiện tại phải bằng tổng `MaterialSubLots.ExistingQuantity` theo từng vật tư và kho. Chúng có thể lệch nếu có dữ liệu nạp sẵn không có nhật ký, hoặc số lượng bị sửa trực tiếp qua API. Khi lệch, tool trả cờ `reconciled: false` và chatbot nói rõ số liệu lịch sử chưa khớp với tồn hiện tại.

## 5. Việc cần làm kèm theo

1. **Cấp quyền đọc** cho role `wms_ai` trong `scripts/admin_setup.sql`, kèm RLS policy nếu bảng bật RLS (thiếu policy thì truy vấn trả rỗng mà không báo lỗi): `Locations`, `LocationProperties`, `MaterialClasses`, `MaterialLots`, `MaterialLotProperties`, `MaterialSubLots`, `InventoryLogs`, `StockTakes`, `StockTakeSubLots`, `StockLocationHistories`.
2. **Phân biệt "không có hàng" với "không tìm thấy".** Vị trí trống là câu trả lời hợp lệ, vị trí không tồn tại là lỗi.
3. **Cập nhật `SYSTEM_PROMPT`** theo mục 2.4 và nhóm J.
4. **Hiển thị trên Web App:** mỗi tool mới cần thêm tên vào danh sách `TOOLS` trong `src/features/Assistant/MessageList.jsx` và nhãn trong `vi.js`, `en.js`. Nếu chưa thêm, Web App hiện nhãn chung.
5. **Thứ tự gợi ý:** `get_location_info` và `search_locations` → `get_stock_summary` → `get_lot_info`, `find_lots`, `get_lot_history` → `inventory_movement_report` → `search_stock_takes`.

## 6. Tiêu chí nghiệm thu

Với mỗi tool mới:

- Số liệu khớp với truy vấn SQL hoặc màn hình tương ứng trên Web App.
- Staff gọi thì bị từ chối.
- Mã không tồn tại trả thông báo "không tìm thấy", chatbot không bịa số.
- Câu hỏi mẫu cùng mã trong mục 3 chọn đúng tool, kể cả khi gõ không dấu.
- Câu trả lời có đơn vị tính, khoảng ngày và điều kiện lọc đã dùng.
