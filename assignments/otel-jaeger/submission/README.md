# Observability cho AI Agent với OpenTelemetry + Jaeger

Đoàn Đăng Khoa · 2A202603766

Agent chăm sóc khách hàng gọi một weather tool qua HTTP rồi gọi mock LLM. Trace đi qua OpenTelemetry Collector vào Jaeger v2; Collector sinh RED metrics từ span cho Prometheus, và tab **Monitor** của Jaeger đọc từ đó.

## Chạy

Cần Docker có Compose; các cổng `8000`, `9090`, `16686` còn trống.

```bash
cd assignments/otel-jaeger/submission
docker compose up -d --build

curl -s -XPOST localhost:8000/chat -H "content-type: application/json" -d '{"query": "Trời Hà Nội thế nào?", "fault": null}'

cd ..
python3 check_assignment.py        # chấm tự động (Windows: py check_assignment.py)

cd submission && docker compose down -v
```

- Jaeger UI: <http://localhost:16686> (trace ở tab Search, RED ở tab Monitor)
- Prometheus: <http://localhost:9090>

Metrics cần khoảng 30–60 giây sau request đầu mới hiện trên tab Monitor.

## Kiến trúc

```
 Luồng request
 ─────────────
  client ──POST /chat──▶ ai-agent-service :8000 ──GET /weather (traceparent)──▶ weather-tool-service
                              │                    timeout 1 s, tối đa 3 lần
                              └──▶ mock LLM (trong tiến trình, span GenAI)

 Luồng telemetry
 ───────────────
  ai-agent-service ──────┐
                         ├── OTLP gRPC ──▶ otel-collector ──── trace ────▶ jaeger v2 :16686
  weather-tool-service ──┘                      │                              │
                                                │ span_metrics connector       │ tab Monitor
                                                ▼                              ▼ truy vấn PromQL
                                          :8889 /metrics ◀──── scrape ──── prometheus :9090
```

## Hành vi lỗi

| `fault` | Điều xảy ra | Mã trả về | Thấy gì trong trace |
|---|---|---|---|
| `null` | bình thường | 200 | 4 span, không có ERROR |
| `tool_error` | tool trả 500 mọi lần; agent gọi 3 lần | 503 | 3 cặp span CLIENT/SERVER đều ERROR; lần 2 và 3 có `http.request.resend_count` |
| `tool_timeout` | tool chờ 3 s, client timeout 1 s | 504 | span CLIENT ERROR kèm exception event `httpx.ReadTimeout` |
| `llm_error` | mock LLM raise exception | 502 | span `chat mock-llm` ERROR kèm exception event |

Retry chỉ áp dụng cho lỗi 5xx, backoff mũ có full jitter và trần 1 s: `uniform(0, min(1.0, 0.2 · 2^(n−1)))`. Timeout không retry để người dùng không phải chờ nhiều lần timeout cộng lại.

## Cấu hình và PII

- Mọi cấu hình OTel đến từ biến môi trường trong `docker-compose.yml`: `OTEL_SERVICE_NAME`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_TRACES_SAMPLER=parentbased_always_on`.
- Context truyền bằng chuẩn W3C: instrumentation FastAPI đọc `traceparent`, agent gắn header bằng `opentelemetry.propagate.inject`.
- Nội dung câu hỏi và câu trả lời **không được ghi** vào span. Chỉ ghi `app.query.length` và số token, nên email hay số điện thoại không thể lọt vào trace.

## Cấu trúc

| Đường dẫn | Nội dung |
|---|---|
| `app/agent.py` | `ai-agent-service`: gọi tool, retry, mock LLM |
| `app/weather_tool.py` | `weather-tool-service`, có fault injection |
| `app/telemetry.py` | khởi tạo tracing dùng chung |
| `Dockerfile` | một image cho cả hai service, chọn bằng `APP_MODULE` |
| `otel-collector/config.yaml` | OTLP → Jaeger, `span_metrics` → Prometheus exporter |
| `prometheus/prometheus.yml` | scrape Collector mỗi 5 s |
| `jaeger/config.yaml` | lưu trace trong bộ nhớ, metrics đọc từ Prometheus |

## Ảnh chụp

**Trace bình thường**, đi qua 2 service:

![Trace bình thường](screenshots/trace-normal.png)

**Trace lỗi** (`tool_error`): 3 lần gọi tool, tất cả ERROR, agent trả 503:

![Trace lỗi](screenshots/trace-error.png)

**Tab Monitor** của `ai-agent-service`: latency, error rate khoảng 21% (do chủ động bơm lỗi), request rate:

![Tab Monitor](screenshots/monitor.png)
