# Langfuse generation 記錄真實 LLM 耗時計畫

狀態：已實作，待合併（2026-12-22）。Annie 於 2026-12-22 確認計畫後開始實作。

## 背景

`src/agent/llm_client.py` 在 LLM 呼叫結束後才以 `telemetry.record_generation()` 建立 generation 並立刻 `end()`，Langfuse 上的開始與結束時間幾乎相同。triage-agent 的 `get_trace_spans` 由開始／結束時間算出的 `duration_ms` 因此只有約 1ms。真實案例：run `85c50892-b445-4b7f-8b6b-3b2a3a2b22e0` 中 Gemini 503 那次實際卡了 8.9 秒，span 卻顯示 1.0ms，排查時容易誤判 LLM 很快。

Langfuse 5.x 的 `start_observation` 不接受開始時間，無法事後補，所以改為呼叫前就建立 generation。

## 變更

1. `src/services/telemetry.py`：新增 `start_generation()`（呼叫前建立 generation，只帶 prompt 摘要與 model 參數，掛在目前 span 底下）與 `finish_generation()`（補上 completion 摘要、usage、level、status_message、`metadata.latency_ms` 後 `end()`）。Langfuse 關閉或出錯時回傳 `NoOpSpan`，`finish_generation` 對 `NoOpSpan` 不做事，update 失敗仍會 `end()`。`record_generation()` 已無呼叫端，依 review 建議移除，避免之後又拿它記 LLM 呼叫。
2. `src/agent/llm_client.py` `_call_openai_compatible_api`：送出 HTTP 前 `start_generation`，成功與失敗（含 `CancelledError`）都以 `finish_generation` 收尾且只收尾一次。429／503 重試的等待算進 generation 耗時，與 Neon `agent_llm_calls.latency_ms` 一致。

## 不改

CI、部署設定、正式資料庫、Neon schema、Pages 儀表板（不影響 pipeline payload）。舊的 run 仍顯示約 1ms，triage-agent `get_trace_spans` 的說明照留。

## 測試

`tests/test_langfuse_telemetry.py`（全部離線 mock）：generation 在 HTTP 呼叫前建立、成功時 `finish_generation` 帶 usage 只呼叫一次；失敗時以 `ERROR` 收尾一次（回歸案例，docstring 記錄根因與真實 run）；`start_generation` / `finish_generation` 掛在目前 span 底下並結束一次；測試環境與 Langfuse 出錯時降級為 `NoOpSpan`。
