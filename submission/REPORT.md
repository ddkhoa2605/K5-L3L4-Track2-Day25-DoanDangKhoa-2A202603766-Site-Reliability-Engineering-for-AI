# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Đoàn Đăng Khoa · MSSV: 2A202603766 · Máy đo (CPU, số lõi, OS, Python): AMD Ryzen 7 6800H, 16 luồng, Windows 11, Python 3.12.10

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** Tôi dùng hai SLI và theo dõi thêm TPOT:

- Availability là tỉ lệ request được gateway trả `200`, SLO 99% trong 30 ngày.
- Latency là TTFT của request thành công, mục tiêu p95 ≤ 800 ms.
- TPOT được theo dõi riêng, chưa đặt SLO.

Tôi tách TTFT và TPOT vì mỗi số chậm đi do một nguyên nhân khác. TTFT gồm thời gian chờ slot decode, retry và backoff trước khi có token đầu. TPOT chỉ phụ thuộc tốc độ decode sau khi request đã có slot. Ở baseline, TTFT p95 là 172 ms và TPOT p95 là 8,58 ms (`results/baseline.json`). Khi provider quá tải với bản starter, TTFT p95 của `shop` lên 9922 ms trong khi TPOT p95 vẫn là 8,58 ms (`results/before/fairness.json`). Nếu gộp thành một con số "latency", tôi sẽ không biết nên thêm slot hay đổi model.

Tôi giữ `submission/slo.json` ở 800 ms và 99%.

**A2.** Tính lại từ `results/baseline.requests.jsonl` (137 request, cả 137 thành công):

```python
t = sorted(r["ttft_ms"] for r in map(json.loads, open("results/baseline.requests.jsonl", encoding="utf-8"))
           if r["status"] == 200)
t[min(len(t) - 1, int(0.95 * len(t)))]   # 172.0
```

Kết quả là 172,0 ms, khớp `ttft_ms.p95` trong `results/baseline.json`, vì tôi dùng đúng công thức nearest-rank của harness trên cùng tập request (`status == 200`). Với mẫu nhỏ thế này, một công thức percentile khác (nội suy) hoặc việc tính cả request lỗi có thể làm kết quả lệch vài mili giây.

**A3.** Budget = 1 − 0,99 = 1%.

- Theo thời gian: 30 × 24 × 60 × 1% = 432 phút.
- Ở 300 request/phút, 30 ngày có 300 × 43 200 = 12 960 000 request, nên budget là 129 600 request lỗi.

## Phần B: Resilience dưới chaos

**B1.** Mỗi dòng cộng thêm một thay đổi vào dòng trên. p95 là TTFT (ms) của request thành công; "n/a" nghĩa là không request nào thành công.

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0,768 / 157 / 1,00 | 0,000 / n/a / 1,00 | 0,852 / 172 / 1,00 |
| + `is_retryable`, `max_attempts=3` (`results/steps/1-retry/chaos.json`) | 0,986 / 172 / 1,28 | 0,000 / n/a / 3,00 | 0,852 / 172 / 1,31 |
| + `backoff_delay` (`results/steps/2-backoff/chaos.json`) | 1,000 / 219 / 1,29 | 0,000 / n/a / 3,00 | 0,926 / 2188 / 1,33 |
| + `CircuitBreaker` (`results/steps/3-breaker/chaos.json`) | 1,000 / 203 / 1,29 | 0,000 / n/a / 0,26 | 0,901 / 1172 / 1,30 |
| + `fallback_model` (`results/steps/4-fallback/chaos.json`) | 1,000 / 219 / 1,29 | 1,000 / 172 / 1,26 | 0,914 / 1203 / 1,43 |
| bản cuối, thêm phần C (`results/chaos.json`) | 1,000 / 188 / 1,29 | 1,000 / 187 / 1,26 | 0,914 / 1188 / 1,41 |

Retry cứu được kịch bản `errors` vì 20% lỗi xảy ra độc lập giữa các lần gọi, nên xác suất cả 3 lần cùng hỏng chỉ là 0,2³ = 0,8%. Ở `outage` thì retry vô dụng, còn nhân tải lên 3 lần vào một model đã chết.

Thêm backoff với full jitter, `errors` lên 1,000 còn p95 tăng từ 172 lên 219 ms. Ở `ratelimit`, chờ đúng `retry-after` cứu thêm được request nhưng đẩy p95 lên hơn 2 s.

Circuit breaker kéo amplification của `outage` từ 3,00 xuống 0,26: sau 5 lỗi liên tiếp, gateway ngừng gọi model chính và cứ 2 s mới cho một probe đi qua.

Có fallback, success của `outage` đi từ 0 lên 1,000 với `fallback_share = 1.0`. Amplification là 1,26 vì ngoài các lần gọi fallback còn có những lần thử model chính trước khi breaker mở.

**B2.** Tôi retry `429, 500, 502, 503, 504`. Đây là các lỗi tạm thời (hết rate limit, provider quá tải, timeout) nên gọi lại sau có thể thành công. `400, 401, 403, 404, 422` thì không retry vì cùng một request sẽ nhận cùng một lỗi. Retry `401` còn gửi lặp một key sai, và provider có thể khoá key đó. Retry `400` tốn quota, chiếm chỗ trong `max_inflight` của request khác và bắt người dùng chờ lâu hơn mới thấy lỗi. Chỉ riêng hook này đã đưa `errors` từ 0,768 lên 0,986, với amplification 1,28 (`results/steps/1-retry/chaos.json`).

**B3.** So hai chính sách trên kịch bản `ratelimit`:

| Chính sách | success | good (thành công và TTFT ≤ 800 ms) | p95 TTFT | amp | Tệp |
|---|---:|---:|---:|---:|---|
| Retry 429, chờ `retry-after` (đang dùng) | 0,914 | 0,815 | 1188 ms | 1,41 | `results/chaos.json` |
| Không retry 429, trả lỗi ngay | 0,852 | 0,852 | 172 ms | 1,12 | `results/steps/5-b3-no-retry-429/chaos.json` |

Chờ `retry-after` tăng success thêm khoảng 6 điểm phần trăm. Nhưng `retry-after` luôn ≥ 1 s, nên request nào được cứu cũng đã quá 800 ms và p95 phá SLO TTFT. `good` còn thấp hơn so với trả lỗi ngay, vì lần retry dùng mất quota input token mà request mới lẽ ra dùng được. p95 cũng dao động mạnh giữa các lượt chạy (từ 1172 đến 2188 ms trong bảng B1) vì nó rơi vào nhóm request phải chờ 1 hoặc 2 giây. Fallback không giúp được do ITPM tính theo API key và hai model dùng chung.

Tôi vẫn giữ retry. Với agent CSKH, câu trả lời đến sau 1 đến 2 giây vẫn hơn một thông báo lỗi, và availability là cam kết có budget. Đổi lại, SLO TTFT bị vi phạm trong lúc bị rate limit. Nếu sản phẩm ưu tiên TTFT (ví dụ autocomplete), tôi sẽ bỏ `429` khỏi `is_retryable`. Muốn hết hẳn vấn đề này thì phải tăng quota hoặc chia tải qua nhiều key; chỉnh retry không giải quyết được.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Model chính có 6 slot, mỗi request giữ slot trung bình 0,39 s (`total_ms` trung bình trong `results/baseline.requests.jsonl`), nên capacity tối đa khoảng 6 / 0,39 ≈ 15 req/s.

- `tenant_rate_per_s = 10` cao hơn tải hợp lệ của một tenant (8 req/s ở baseline) nhưng chỉ bằng 2/3 capacity. Một tenant ồn không chiếm hết được provider, và `shop` vẫn còn khoảng 5 req/s.
- `tenant_burst = 15` tương đương 1,5 giây ở tốc độ nạp, đủ cho các cụm request đến theo Poisson. Baseline không có request nào bị từ chối (137/137, `results/baseline.json`).
- Kiểm chéo: trong 10 s, `noisy` được vào tối đa 15 + 10 × 10 = 115 request. Đo được 106 thành công và 8 bị shed, tức 114 request qua bucket, còn 191 request bị `429 tenant_rate_limit` (`results/fairness.requests.jsonl`).

`max_inflight = 12` gồm 6 slot và 6 request chờ. Một request chờ thêm tối đa khoảng một lượt phục vụ (0,39 s), nên TTFT vẫn dưới 800 ms. Tôi so ba giá trị:

| `max_inflight` | good ở 12 req/s | good ở 16 req/s | p95 TTFT ở 28 req/s | shop good (fairness) | Tệp |
|---:|---:|---:|---:|---:|---|
| 10 | 0,972 | 0,914 | 438 ms | 0,944 | `results/tuning/max_inflight-10/` |
| 12 (đang dùng) | 1,000 | 0,962 | 500 ms | 0,944 | `results/ramp.csv`, `results/fairness.json` |
| 14 | 1,000 | 0,971 | 703 ms | 0,944 | `results/tuning/max_inflight-14/` |

Với 10, gateway từ chối request ngay cả khi còn dưới capacity. Với 14, goodput tăng rất ít mà p95 chỉ còn cách SLO khoảng 100 ms.

**C2.**

| | good rate | p95 TTFT | status | Tệp |
|---|---:|---:|---|---|
| `shop` trước | 0,111 | 9922 ms | 36×200 | `results/before/fairness.json` |
| `shop` sau | 0,944 | 359 ms | 34×200, 2×503 | `results/fairness.json` |
| `noisy` trước | 0,053 | 9844 ms | 276×200, 28×429, 1×504 | `results/before/fairness.json` |
| `noisy` sau | 0,348 | 438 ms | 106×200, 191×429, 8×503 | `results/fairness.json` |

Trước khi sửa, `shop` có success 1,0 nhưng chỉ 11% request đạt SLO. Gateway nhận mọi request, và request của `shop` nằm chung một hàng đợi FIFO sau 305 request của `noisy`. Khi tải đến vượt capacity, hàng đợi cứ dài thêm và request mới phải chờ hết phần đứng trước, nên gần như tất cả đều trễ.

Trả `429` hoặc `503` ngay chỉ tốn vài mili giây và không chiếm slot. Client biết để lùi lại, còn hàng đợi đủ ngắn để những request đã nhận vẫn đạt SLO. `noisy` cũng được lợi: good rate của nó tăng từ 0,053 lên 0,348 dù phần lớn request bị từ chối. Đổi lại, `shop` bị shed 2 trong 36 request.

**C3.** Bucket nằm trong bộ nhớ của từng tiến trình. Với 3 replica sau load balancer, mỗi replica cấp riêng 10 req/s và burst 15, nên một tenant được tới 30 req/s và burst 45, gấp đôi capacity của provider. `max_inflight` cũng nhân ba (36). Mỗi lần restart, bucket lại đầy.

Bản production cần:

1. Trạng thái chung trong Redis, với việc đọc, nạp và trừ token nằm trong một script Lua để đảm bảo nguyên tử. Nếu `GET` rồi `SET` rời nhau, hai replica có thể cùng tiêu một token. Dùng giờ của Redis để tránh lệch đồng hồ.
2. Giới hạn theo token (TPM) thay cho số request, vì một request 32 token và một request 8 000 token tốn tài nguyên khác nhau hàng trăm lần. Trừ trước `input_tokens + max_tokens`, rồi hoàn lại phần chưa dùng khi stream xong.
3. Khi Redis lỗi, lùi về bucket cục bộ với hạn mức chia cho số replica, để không phải mở toang hay chặn hết.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Goodput (request đạt SLO mỗi giây) theo tải đến:

| offered (req/s) | starter goodput | starter p95 TTFT | bản cuối goodput | bản cuối p95 TTFT |
|---:|---:|---:|---:|---:|
| 4 | 3,50 | 156 | 3,50 | 156 |
| 8 | 6,33 | 157 | 6,33 | 187 |
| 12 | 11,83 | 375 | 11,83 | 375 |
| 16 | 17,00 | 750 | 16,83 | 515 |
| 20 | 7,83 | 1390 | 16,33 | 515 |
| 24 | 7,50 | 3016 | 16,67 | 500 |
| 28 | 3,00 | 5031 | 17,17 | 500 |

Nguồn: `results/before/ramp.csv`, `results/ramp.csv`.

Cả hai bản đều có đầu gối quanh 16 req/s (`first_step_below_slo_rps` = 16 trong hai tệp `ramp_meta.json`), vì capacity của provider không đổi. Chúng khác nhau khi tải vượt đầu gối. Goodput của starter sụp từ 17,0 xuống 3,0 do hàng đợi phình ra làm gần như mọi request bị trễ. Bản cuối giữ ở mức 16 đến 17, và tại 28 req/s đạt 17,17, tức 100% `max_goodput_rps`. Phần tải vượt bị trả `503` sớm (success 0,58 ở 28 req/s).

**D2.** Theo Little, `L = λ·W`. Khi cả S = 6 slot đều bận, `λ_max = S / W`. W đo được là 0,39 s (TTFT trung bình 129 ms + 31 token × 8,4 ms, `results/baseline.requests.jsonl`), nên `λ_max` ≈ 6 / 0,39 = 15,4 req/s.

`max_goodput_rps` = 17,17 (`results/ramp_meta.json`), cao hơn khoảng 11% do cách đo. Harness chia số request tốt cho cửa sổ phát tải 6 s, trong khi các request còn trong hàng đợi hoàn tất sau mốc đó. Ở bậc 28 req/s có 103 request thành công; tính thêm khoảng 0,7 s xả hàng đợi thì 103 / 6,7 ≈ 15,4 req/s, khớp với Little. Ở baseline, L = 8 × 0,39 ≈ 3,1 request đồng thời, dưới 6 slot, nên request gần như không phải chờ.

**D3.** Để phục vụ 60 req/s trong SLO, cần 5 replica provider (6 nếu tính 1 dự phòng) và 3 replica gateway.

- Một provider (6 slot) đạt good 1,000 ở 12 req/s nhưng chỉ 0,962 ở 16 req/s (`results/ramp.csv`). Tôi lấy 12 req/s mỗi replica, khoảng 78% của 15,4, nên cần 60 / 12 = 5.
- Gateway chủ yếu chờ I/O. Bài đo mới chứng minh được một gateway chịu 28 req/s, nên 60 req/s cần ít nhất 3 bản để còn N+1. `max_inflight` tổng phải là 5 × 12 = 60, tức 20 cho mỗi gateway.
- Giả định: tải chia đều, năng lực tăng tuyến tính, mỗi request có 72 input token và 32 output token như trong lab, rate limit đã chuyển sang Redis (C3).
- Quota cũng phải tăng: 60 × 72 = 4 320 input token/s ≈ 259 000 token/phút, trong khi hiện mỗi key chỉ có 60 000 (`vlab/provider.py`). Chỉ thêm slot mà không tăng quota thì sẽ gặp `429`.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Burn rate B trong cửa sổ W giờ tiêu `B × W / 720` budget (720 giờ = 30 ngày). Rule chỉ bắn khi cả cửa sổ dài và cửa sổ ngắn (1/12 cửa sổ dài) đều vượt ngưỡng.

| Rule | Cửa sổ dài / ngắn | Ngưỡng | % budget trong cửa sổ dài | Lỗi tương ứng | Bắt được (`results/alerts.json`) |
|---|---|---:|---|---:|---|
| `page-fast` (page) | 1 h / 5 ph | 14,4 | 14,4 × 1 / 720 = 2% | 14,4% | `fast_burn` sau 34 phút |
| `page-slow` (page) | 6 h / 30 ph | 6 | 6 × 6 / 720 = 5% | 6% | `slow_burn` sau 273 phút |
| `ticket-chronic` (ticket) | 3 ngày / 6 h | 1 | 1 × 72 / 720 = 10% | 1% | `chronic` sau 2200 phút |

`blip` (30% lỗi trong 3 phút, tiêu 0,29% budget) không gây page vì cửa sổ 1 h chỉ thấy burn khoảng 1,5. `chronic` (2% lỗi, burn 2) nằm dưới ngưỡng page nên chỉ tạo ticket, dù nó tiêu nhiều budget nhất (19,1%). `noise_pages` = 0. Độ trễ phát hiện khớp lý thuyết: với 25% lỗi, cửa sổ 60 phút cần 14,4 / 25 × 60 ≈ 35 phút mới vượt ngưỡng.

Rule của starter (cửa sổ 5 phút, burn 1) sẽ page chỉ vì một phút lỗi 5%.

**E2. Runbook: `page-fast`** (burn > 14,4 trong cả 1 h và 5 phút)

**Triệu chứng.** Hơn 14,4% request lỗi trong giờ qua và lỗi vẫn đang xảy ra. Nếu giữ nguyên, budget 30 ngày sẽ hết trong khoảng 2 ngày. Xác nhận đã nhận page trong 5 phút.

**Xem gì** (log JSON của từng request, cùng dạng `results/*.requests.jsonl`):

| Field | Câu hỏi |
|---|---|
| `status`, `reason` | Lỗi nào chiếm đa số: `provider_503`, `provider_504`, `provider_429`, `breaker_open`, `shed`, `tenant_rate_limit`? |
| `tenant` | Tất cả tenant hay chỉ một? |
| `model`, `fallback` | Fallback có đang đỡ tải không? Tỉ lệ bao nhiêu? |
| `attempts` | Trung bình trên 1,5 nghĩa là retry đang khuếch đại tải |
| `ttft_ms` | p95 trên 800 ms nghĩa là request đang phải xếp hàng |
| `correlation_id` | Tìm span của một request cụ thể (`app.attempts`, `gen_ai.response.model`) |

**Giảm thiểu theo thứ tự.** Sau mỗi bước, chờ 5 phút rồi xem burn ở cửa sổ ngắn.

1. Thấy `provider_5xx` hoặc `breaker_open` trên model chính: kiểm tra `fallback_model` đang bật và log có `fallback = true`. Nếu model chính hỏng hẳn, đổi `primary_model` sang `fallback-small` để khỏi tốn lần thử.
2. Một tenant chiếm đa số request và tenant khác bị `shed`: hạ `tenant_rate_per_s` cho riêng tenant đó (CONFIG hiện áp chung, cần thêm cấu hình theo tenant) và báo chủ tenant.
3. Thấy `provider_429`: giảm tải batch trước và xin tăng quota. Nếu TTFT cũng đang vượt SLO, tạm bỏ retry 429.
4. Mọi tenant bị `shed` trong khi provider khoẻ: đây là quá tải thật. Thêm replica provider và tạm ngắt tenant `batch`. Không tăng `max_inflight`, vì làm vậy chỉ kéo dài hàng đợi.
5. Amplification cao: giảm `max_attempts` xuống 2.
6. Sự cố bắt đầu ngay sau một lần deploy hoặc đổi config: rollback trước, điều tra sau.

**Escalate.** Gọi SRE lead nếu sau 15 phút burn 5 phút vẫn trên 14,4, nếu cả model chính lẫn fallback đều lỗi, hoặc nếu đã tiêu hơn 5% budget. Khi xác định lỗi nằm ở phía nhà cung cấp, mở ticket với họ.

**Đóng sự cố** khi burn ở cả cửa sổ 5 phút và 1 h đã dưới 14,4, burn 5 phút giữ dưới 1 liên tục 30 phút, các thay đổi tạm đã được hoàn tác và timeline đã được ghi lại. Sự cố tiêu trên 2% budget thì phải viết postmortem.

**E3. Postmortem (không đổ lỗi): sự cố `fast_burn`**

*Đây là sự cố mô phỏng trong `results/alerts.json`. Phần nguyên nhân là giả định.*

**Tóm tắt.** Vào ngày thứ 6 của cửa sổ, trong 60 phút kể từ 10:00, 25% request tới agent CSKH thất bại.

**Tác động.** Một giờ này tiêu 4,66% error budget 30 ngày (khoảng 20 trong 432 phút). Giờ cao điểm có khoảng 300 request/phút, nên số request lỗi vào cỡ 4 500 (300 × 60 × 25%).

**Timeline** (T = phút bắt đầu):

| Thời điểm | Sự kiện |
|---|---|
| T+0 (10:00) | Tỉ lệ lỗi tăng từ 0,1% lên 25% |
| T+0 đến T+34 | Cửa sổ 5 phút vượt ngưỡng sớm, nhưng cửa sổ 1 h chưa đủ lỗi nên chưa page |
| T+34 (10:34) | `page-fast` bắn, lúc này đã tiêu khoảng 2,6% budget |
| T+60 (11:00) | Tỉ lệ lỗi trở về mức nền; vài phút sau cảnh báo tự tắt nhờ cửa sổ 5 phút |

**Nguyên nhân gốc (giả định).** Model chính quá tải một phần và trả `503` cho khoảng một phần tư request. Gateway lúc đó chạy với `max_attempts = 1` và không có fallback, nên mọi `503` đi thẳng tới người dùng. Trong lab, cùng kiểu lỗi ở mức 20% cho success 0,768 khi không retry và 1,000 khi có retry (`results/before/chaos.json`, `results/chaos.json`).

**Điều làm tốt.** Page bắn khi sự cố còn đang diễn ra, và không có page nhiễu (`noise_pages` = 0).

**Điều cần cải thiện.** Phải 34 phút, hơn nửa thời gian sự cố, mới có người được báo. Gateway không tự bảo vệ được, nên chỉ có con người can thiệp mới giảm được thiệt hại.

**May mắn.** Sự cố tự hết sau 60 phút.

| Action item | Chủ sở hữu | Hạn | Loại |
|---|---|---|---|
| Bật retry có jitter, circuit breaker, fallback trong production | Đội gateway | 1 tuần | Phòng ngừa |
| Thêm rule page với cửa sổ ngắn hơn (ví dụ 15 phút / 2 phút) cho lỗi trên 20%, chạy thử trên replay 30 ngày để chắc `noise_pages` không tăng | SRE trực | 2 tuần | Phát hiện |
| Dashboard tách lỗi theo `reason`, `model`, `tenant` | Đội observability | 2 tuần | Chẩn đoán |
| Diễn tập runbook `page-fast` bằng `lab.py chaos` | SRE lead | 1 tháng | Quy trình |

## Ghi chú dùng AI

Tôi dùng Claude code để hướng dẫn, gợi ý hướng làm, giải thích về lab tools work,... và kiểm tra xem có nộp thiếu file nào không.
