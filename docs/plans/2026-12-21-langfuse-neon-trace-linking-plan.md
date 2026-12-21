# Langfuse ↔ Neon 單一 ID 對應與 Langfuse 摘要化計畫

狀態：已實作，待合併（2026-12-21）

## 背景

步驟紀錄同時寫入兩處：Langfuse（`src/services/telemetry.py`、`src/agent/pipeline.py`、`src/agent/llm_client.py`）與 Neon `agent_runs` / `agent_steps`（`src/agent/trace.py`、`src/db/repositories/trace.py`）。重複的內容：意圖解析結果、Places 檢索參數與筆數、最終卡片全文、閒聊回覆、各步耗時、chat_id 與使用者問句。

另外三個問題：

1. **兩邊沒有共用 ID**：`run_id` 由 `TraceRepository.create_agent_run` 以 `uuid4()` 產生，從未送進 Langfuse；Langfuse trace id 也沒存回 Neon，只能用 chat_id + 時間猜。
2. **Langfuse 子觀測點沒掛在 trace 底下**：`start_span` 與 `record_generation` 直接呼叫 `client.start_observation(...)`，而 Langfuse 5.x 的 `start_observation` 不會把回傳物件設成 current OTel context，因此每個 span、每次 LLM 呼叫都各自成為一個獨立 trace，`handle-user-request` 底下沒有子節點（已以本機 probe 驗證：root 與 child 的 `trace_id` 不同）。
3. **錯誤沒記到**：Pipeline 例外時 Neon 只寫 `status='failed'`、`agent_steps.error_message` 從未被寫入；Langfuse trace 也沒標 `ERROR`，`fetch_failed_traces(only_errors=True)` 抓不到非 LLM 呼叫的失敗。

完整 LLM prompt / completion 目前只存在 Langfuse。

## 決策

- **Neon 是系統自己的完整紀錄**（不受第三方保存期限、截斷影響），完整 LLM prompt / completion 搬進 Neon 新表 `agent_llm_calls`，並隨既有冷層歸檔一起轉 Parquet 上傳 GCS。
- **Langfuse 只留摘要**：名稱、耗時、等級、筆數、模型、token；輸入輸出改為長度 + 短預覽。用途為跨請求趨勢、延遲、token 與找出失敗的 trace。
- **單一 ID**：Langfuse trace id = `sha256(str(run_id))[:16].hex()`（與 `Langfuse.create_trace_id(seed=run_id)` 相同演算法），並把 `run_id` 放進 trace metadata。從 Neon 可直接算出 trace id、從 Langfuse metadata 可直接拿到 run_id，不需改 `agent_runs` 結構。

容量估算：一次完整推薦約 20–40 KB prompt + 回覆文字；熱層最多 500 runs，約增加 10–20 MB，遠低於 400 MB 容量水位（推估值，未量測正式庫）。

## 變更

1. `src/services/telemetry.py`
   - 新增 `trace_id_for_run(run_id)`。
   - `start_trace(..., run_id=None)`：帶 `trace_context={"trace_id": ...}` 與 `metadata.run_id`；以 ContextVar 記住目前 trace。
   - `start_span` / `record_generation` 改由目前 trace（或目前 span）的 `start_observation` 建立子節點；沒有 trace 時退回舊行為。
   - `end_span` / `end_trace` 對字串與大型輸出自動摘要化（長度 + 預覽）；`end_trace` 新增 `level` / `status_message`。
   - `record_generation` 的 prompt / completion 只送摘要。
2. `src/agent/pipeline.py`：`start_trace` 帶 `run_id`；`classify-intent` 輸出只留關鍵欄位；例外時寫 `pipeline_error` 步驟（含 `error_message`）並把 trace 標成 `ERROR`；`finally` 清除目前 run 的 context。
3. `src/agent/trace.py` + `src/db/repositories/trace.py`：新增 `log_llm_call` / `record_llm_call`，以 ContextVar 讓 `LLMClient` 找到目前 run（不在 pipeline 內的 LLM 呼叫不寫入）。
4. `src/agent/llm_client.py`：成功與失敗的 LLM 呼叫都寫入 `agent_llm_calls`（fail-open）。
5. `src/agent/stages/synthesis.py`：State 4 例外 fallback 步驟寫入 `error_message`。
6. `src/db/schema.sql`：新增 `agent_llm_calls`（`run_id` FK `ON DELETE CASCADE`）與索引。**需手動執行 `python -m src.db.init_db` 套用到 Neon 後再部署**；未建表時寫入失敗會被吞掉並記 warning，歸檔會略過此表。
7. `src/services/cold_storage.py`：歸檔時一併匯出 `agent_llm_calls` 為 Parquet 並上傳 GCS；任何一個檔案上傳失敗即維持既有 Cloud Run 防刪鎖（不刪熱層）。表不存在時略過。
8. 文件：`docs/ARCHITECTURE.md`、`docs/SOP_ROOT_CAUSE_DEBUGGING.md`、`CHANGELOG.md`。

不改：CI / 部署設定、正式資料庫、儀表板模板（`agent_steps` 的既有 action_type 不變；新增的 `pipeline_error` 由 `STEP_TOOL_LABELS` 既有 fallback 顯示原名）。

## 風險與取捨

- **Langfuse 不再能看到完整 prompt**：要看原文改查 Neon（`run_id` → `agent_llm_calls`）；超過熱層保留後要查 GCS Parquet。
- **每次 LLM 呼叫多一次 Neon INSERT**：與既有 `log_step` 相同的同步寫入模式，失敗時 fail-open。
- **GCS 可寫性未驗證**：若 bucket 不存在或 Cloud Run 無權限，既有防刪鎖會讓 Neon 持續成長；合併前需確認 `gs://pickforme-cold-archive/traces/` 有檔案。
- **trace id 演算法耦合**：若 Langfuse 改變 `create_trace_id(seed=...)` 演算法，既有 trace 仍可用 metadata 的 `run_id` 找到；新增測試釘住兩者一致。

## 測試

- `tests/test_langfuse_telemetry.py`：trace id 對應、子節點掛在 trace 下、摘要化、`ERROR` 標記。
- `tests/test_cold_storage.py`：歸檔含 `agent_llm_calls`、表不存在時略過、上傳失敗時防刪鎖。
- 新增 LLM 呼叫寫入 Neon 與 run context 清除的測試；全部 0ms 離線 mock。
