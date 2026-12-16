# Test Isolation Fix, Langfuse Pin & Harness Characterization Tests Plan

- **Date**: 2026-12-16
- **Status**: In progress — Part A (Q11) done (commit 1); Part B, C1–C4 pending
- **Parent**: [`2026-12-16-harness-extraction-inventory.md`](2026-12-16-harness-extraction-inventory.md)（§H 決策 Q11、Q8、Q5；§F 第 0 步）
- **Constraints**: 不改變 PickForMe 對使用者的行為；`src/` 不動（Part A 只改 `tests/conftest.py`；Part B 只改依賴宣告；Part C 只新增測試）；所有測試 0ms 離線、Mock-backed。

---

## Part A — Q11：測試期間 Langfuse 未被停用

### A.1 根因（已實測）

- `src/config.py:57` 在 import 時建立單例 `settings = Settings()`；pydantic-settings 讀取 `.env`（`env_file=".env"`, L49–53）。
- `tests/conftest.py:4-7` 的 autouse fixture 只做 `monkeypatch.setenv("ENVIRONMENT", "test")`，**不會重建** `settings`。
- 實測（以暫存 pytest plugin 在 `tests/test_pipeline.py` 的第一個測試內印出）：

  ```
  os.environ ENVIRONMENT=test  settings.ENVIRONMENT=development  langfuse_enabled=True
  ```

- 後果：本機 `.env` 含 `ENVIRONMENT=development` 與 Langfuse key 時，凡經過全域 `telemetry`（`src/services/telemetry.py:247`）的測試（例如走 `LLMClient._call_openai_compatible_api` → `telemetry.record_generation`、`pipeline.run_pipeline` → `telemetry.start_trace`）都可能建立真實 Langfuse client 並送出資料。違反 AGENTS.md「0ms 離線 Mock 原則」。
- CI 影響：GitLab CI 映像內沒有 `.env`，預計不設 Langfuse key → 只影響本機（以及任何有 `.env` 的開發機）。需在實作時確認 CI variables 未設 `LANGFUSE_*`。

### A.2 修正

`tests/conftest.py` 兩層防護：

1. **模組頂層、任何 `src` import 之前**：先 `assert "src.config" not in sys.modules`（若未來有 plugin 提前 import，立即大聲失敗），再 `os.environ["ENVIRONMENT"] = "test"`；接著 import `settings` 並把建構當下的值存成模組常數 `IMPORT_TIME_ENVIRONMENT`，供回歸測試斷言。pytest 在收集 `tests/` 下的測試模組前先載入 `conftest.py`，此時 `src.config` 尚未被 import，因此 `Settings()` 建構時環境變數優先於 `.env`，單例從一開始就是 `test`。
2. **autouse fixture 加強**：保留原本的 `setenv`，另加 `monkeypatch.setattr(settings, "ENVIRONMENT", "test")`，防止未來有測試或 plugin 提前 import `src.config`、或測試中途改動全域值後外洩到下一個測試。

不改 `src/config.py`、`src/services/telemetry.py`（遵守「不改 src/」；`is_langfuse_enabled()` 的判斷邏輯本身正確）。

### A.3 回歸測試（`tests/test_real_world_regressions.py`）

依 AGENTS.md「一處修復，必加回歸」，新增 `test_case_60_global_settings_forced_to_test_environment_blocks_langfuse`：

- 斷言 `src.config.settings.ENVIRONMENT == "test"`，**並斷言 `tests.conftest.IMPORT_TIME_ENVIRONMENT == "test"`**——否則只靠 fixture 的 `setattr` 就能讓測試綠燈，刪掉模組頂層那行也不會被發現（審查 #1）。
- `monkeypatch.setattr(settings, "LANGFUSE_PUBLIC_KEY", "pk-fake")`、`SECRET_KEY` 同理（模擬本機 `.env` 有 key）→ 斷言 `settings.is_langfuse_enabled() is False`。
- 新建 `TelemetryManager()`，斷言 `_get_client() is None`，並以 `patch("langfuse.Langfuse")` 斷言其**未被呼叫**。
- Docstring 註明根因（import-time singleton vs. setenv）與防禦邏輯。

TDD 順序：先加測試 → 在未修正的 conftest 下跑，確認 **紅燈**（`settings.ENVIRONMENT == "development"`）→ 修 conftest → 綠燈。

> 注意：紅燈只在有 `.env` 且 `ENVIRONMENT != test` 的機器上重現。CI（無 `.env`，`ENVIRONMENT` 預設 `development`）也會紅燈，因為預設值就是 `development`——所以這個測試在 CI 上同樣能防止回歸。

### A.4 影響面檢查

- `tests/test_config.py:5` 只斷言值在三者之一 → 不受影響。`:11` 自行 `setenv("production")` 後建新 `Settings()` → 不受影響（新實例讀環境變數）。
- `tests/test_langfuse_telemetry.py` 以 `patch("src.services.telemetry.settings", custom_settings)` 注入自己的設定 → 不受影響。
- `src/main.py:71,103` 回傳 `settings.ENVIRONMENT`：grep 確認無測試斷言 `"development"`。
- 實作時以 `pytest` 全套確認。
- 修正後全域 `settings.ENVIRONMENT` 恆為 `test`：C1 中凡需要「Langfuse 啟用」情境的 telemetry 測試，一律以 `patch("src.services.telemetry.settings", custom_settings)` 注入（同 `tests/test_langfuse_telemetry.py:143` 的模式）。
- 已確認：無 root conftest、`pyproject.toml` 無會 import `src` 的 plugin／entry point；pydantic-settings 環境變數優先於 `env_file`；`_get_client` 每次重查 `is_langfuse_enabled()`（`telemetry.py:59`），不會沿用先前快取的 client；唯一 subprocess 是 `node`（`test_observability_sync.py:348`），不受影響。

### A.5 同類問題：本機 `.env` 外部設定漏進測試（2026-12-16 已調查，修正另立計畫）

**調查方法**（不改程式）：以暫存 pytest plugin 在 Python 層攔截並**阻斷**所有對外連線（`socket.getaddrinfo`／`socket.connect`、`httpx.Client.send`／`AsyncClient.send`、`psycopg` 直連、`psycopg_pool.AsyncConnectionPool.open`／`.connection`），記錄測試名稱與呼叫堆疊後跑完整 pytest。放行 loopback（asyncio 在 Windows 的內部 socketpair）與 in-process ASGI（`testserver`）。因為連線被阻斷，本次調查本身不會寫入任何外部系統。

**結果：共 5 個測試連到正式 Neon（`ep-odd-fog-…-pooler.c-3.ap-southeast-1.aws.neon.tech`）**

| 測試 | 程式路徑 | 讀／寫 | 表 |
|---|---|---|---|
| `test_real_world_regressions.py::test_case11_search_noise_unblocking_and_phone_grounding_rescue` | `crawler.py:139` → `RestaurantRepository.save_restaurant_with_tabelog`（`restaurant.py:52`） | **寫**（`INSERT … ON CONFLICT DO UPDATE`） | `restaurants`、`tabelog_cache`；測試資料 `google_place_id="test_yamatoshi_place_id"` |
| `test_real_world_regressions.py::test_case4_ladder_search_appends_target_area_for_chain_stores` | `cache.py:107` → `get_by_google_place_id` | 讀 | `restaurants`／`tabelog_cache` |
| `test_prewarm_wide_area.py::test_prewarm_wide_area_fallback_on_new_command_or_query` | `handlers.py:479` 背景 task → `ColdStorageArchiver.auto_archive_by_watermark(delete_after_archive=True)` | 讀；**超過水位時寫與刪** | `agent_runs`（count）；若 `> COLD_ARCHIVE_MAX_HOT_RUNS=500`：匯出 Parquet 到本機 `data/cold_archive/`，然後 **`DELETE FROM agent_runs`**（`cold_storage.py:268`）。本機沒有 `K_SERVICE`，Cloud Run 安全鎖不會觸發 |
| `test_real_world_regressions.py::test_regression_prewarm_cancellation_and_invalid_choice` | 同上 | 同上 | 同上 |
| `test_devops.py::test_devops_subagent_run_diagnosis` | `devops.py:89,120` | 讀（輸入不含修復關鍵字，`UPDATE prewarm_jobs` 未觸發） | `restaurants`、`tabelog_cache`、`prewarm_jobs` |

**有沒有可能已寫入正式資料：有。**
- `test_case11` 每次在本機跑 pytest（**包括每次 `git push` 的 pre-push hook**）都會對正式 `restaurants`／`tabelog_cache` upsert 一筆假資料。
- 兩個 prewarm 測試會在背景觸發歸檔：只要正式 `agent_runs` 超過 500 筆，就會把多出的舊 trace 匯出到本機並從正式 DB 刪除。本機現有一份歸檔 `data/cold_archive/year=2026/month=10/agent_runs_20261010_091008.parquet`（50 筆，created_at 2026-10-09～10-10），**無法從本機判斷**它來自測試還是手動 `/api/admin/archive`。
- 要確認，需要對正式 DB 做唯讀查詢（例如 `SELECT … FROM restaurants WHERE google_place_id = 'test_yamatoshi_place_id'`；比對歸檔 run_id 是否仍在 `agent_runs`）。尚未執行，等使用者決定。

**真實外部 API**（本機有 key 時）

| 服務 | 測試 |
|---|---|
| Groq chat completions（6 次）、Gemini OpenAI 相容端點（2 次）、Google Geocoding（2 次）、Ollama `localhost:11434/api/tags`（2 次） | `test_bot.py::test_telegram_handler_prewarm_command` |
| Gemini embedding（`gemini-embedding-001`） | `test_pipeline.py::test_fsm_run_pipeline_end_to_end`（`embedding.py:42`） |
| Yahoo Japan 搜尋（爬蟲，不需 key） | `test_multi_turn.py::test_state_2_places_ladder_excludes_seen_and_expands_radius`、`test_cuisine_guide.py::test_specialty_guide_db_write_back_and_read_through` |
| Telegram | 未偵測到（bot 皆已 mock） |

（`test_bot.py::test_telegram_webhook_fastapi_endpoint` 打的是 `http://test/health`，屬 in-process ASGI，誤報。）

**CI 與本機的差別**
- **GitHub Actions**（`origin` 為 GitHub）`test` job 沒有注入 secrets → `DATABASE_URL` 取預設值 `postgresql://postgres:postgres@localhost:5432/pickforme_test`（`src/config.py:10`），連不上、錯誤被吞；API key 全空，Groq／Gemini 被跳過。**但** Yahoo 爬蟲與無 key 的 Google Geocoding 請求在 CI 上仍會真的發出去。`pages` job 刻意注入正式 `DATABASE_URL` 給 `run_eval.py`（僅讀）。
- **GitLab CI**（AGENTS.md 提到；`.gitlab-ci.yml` 仍存在）：deploy job 使用 `$DATABASE_URL` 等專案變數。GitLab 專案變數預設會注入**所有** job（除非設為 protected／限定環境），因此 `pytest-job` 是否拿得到正式 DB 與 key **無法從 repo 判斷**，需到 GitLab 設定確認，或確認 GitLab 是否仍在使用。
- 這些測試在本機與 CI 都會通過，因為連線錯誤都被程式吞掉——所以平常看不出來。

**建議修法（另立計畫，暫稱 Q13）**
1. `tests/conftest.py`（與 Part A 同一位置、同一時機）：在 import `src` 前，把所有外部設定蓋成安全值——`DATABASE_URL` 指向不可解析的主機（如 `postgresql://invalid.invalid:5432/test`）、所有 API key 與 token 清空、`OLLAMA_ENABLED=false`、`GCS_BUCKET_NAME` 清空。這一步就能立刻擋住正式 DB 寫入。
2. 把本次的攔截 plugin 依 Scratch SOP 升級為 `tests/` 內的 autouse 網路守門：有測試嘗試對外連線就直接失敗，並列出呼叫堆疊（loopback 與 ASGI 放行）。
3. 逐一修正上表約 10 個測試，補齊 mock（repository、embedding、Yahoo、Places、LLM）。
4. 依 AGENTS.md 補回歸測試：斷言測試期間 `settings.DATABASE_URL` 不指向正式主機、守門機制確實攔截。

**時機建議**：**在 Q8 之前做**，至少第 1 步。理由：本機每次 `git push` 都會跑 pre-push 的 pytest，等於每次 push 都可能寫入正式 DB；C1–C4 會新增大量測試，應該在有守門的環境下寫。第 2、3 步可以緊接著做，最遲在 C1 之前完成。

---

## Part B — Q8：釘住 langfuse 版本

### B.1 現況

- `requirements.txt:21`：`langfuse>=2.0.0`；`pyproject.toml` 的 `dependencies` **沒有** langfuse。
- 程式使用 5.x API：`Langfuse(..., environment=...)`、`start_observation(as_type=...)`、`propagate_attributes`（`src/services/telemetry.py:64-71,103-119,137,213`）。
- 本機安裝 5.2.0；PyPI 最新 5.3.0（2026-12-16 查詢）。CI 與 Dockerfile 皆 `pip install -r requirements.txt`，未鎖版 → **目前 CI／正式環境實際安裝的是建置當下的最新版（5.3.0）**。

### B.2 修正

- `requirements.txt`：`langfuse>=5.2.0,<6`
- `pyproject.toml` `dependencies` 新增同一行（僅 langfuse；其餘依賴不同步的問題不在本計畫範圍，記入盤點文件 E.7 已有）。

**為何不用 `==5.2.0`**：正式環境目前跑 5.3.0，硬釘 5.2.0 等於降版，反而是行為變更。範圍 `>=5.2.0,<6` 涵蓋本機與正式環境的實際版本，並擋住未來 6.x 的破壞性 API 變動（`start_observation`／`propagate_attributes` 在 2.x→3.x→5.x 期間已數度改名）。harness 之後宣告相同範圍以免依賴衝突。

### B.3 驗證

- `pip install -r requirements.txt --dry-run` 解析成功。
- 全套 pre-push 檢查綠燈。
- 既有 `tests/test_langfuse_telemetry.py:40,140` 用的是 `MagicMock` client，**並未檢查真實 SDK 簽名**；而 `Langfuse(...)` 包在 try 內（`telemetry.py:63-84`），SDK 不相容時正式環境會靜默降級成 NoOp。因此新增 0ms 的 SDK 合約測試（放 C1）：`langfuse.propagate_attributes` 存在；`inspect.signature(Langfuse.__init__)` 含 `environment`；`Langfuse.start_observation` 接受 `as_type`、`usage_details`、`level`、`model`、`model_parameters`、`status_message`。審查已在 5.2.0 上確認這些都成立；範圍內無僅 5.2 或僅 5.3 才有的 API 依賴。

---

## Part C — 第 0 步：Characterization Tests

### C.1 原則

- **鎖住現況，不修正現況**：每個測試寫完後必須在**未修改的** `src/` 上直接綠燈。若紅燈，代表盤點文件對行為的理解錯誤 → 修正測試與盤點文件，**絕不改 src/**。
- 不修改任何既有測試（§H Q5）。
- 全部 0ms 離線：mock `httpx.AsyncClient.post`、`asyncio.sleep`、repository；不碰網路、DB、Langfuse。
- 每個測試的 docstring 標明「鎖住的行為」與對應盤點文件章節（例如 `[Inventory A.6 #2]`），讓抽取 PR 失敗時能直接追溯。

### C.2 檔案配置

依抽取順序分檔，方便之後每個抽取 PR 只看相關檔案：

| 檔案 | 對應元件 | 批次 |
|---|---|---|
| `tests/test_characterization_tracing.py` | E（telemetry + AgentTraceLogger） | C1 |
| `tests/test_characterization_gateway.py` | A（LLMClient） | C2 |
| `tests/test_characterization_prompts_skills.py` | B、C | C3 |
| `tests/test_characterization_eval.py` + `tests/fixtures/eval_golden_summary.json` | D | C4 |

不放進 `test_real_world_regressions.py`：這些不是缺陷修正，而是行為快照；混入黃金回歸集會稀釋其「每一案都是線上真實 bug」的定位。

### C.3 測試清單

**C1 — Tracing（盤點 E.5）**

1. `AgentTraceLogger.start_run` 成功：回傳 repo 的 UUID、`step_count` 歸零。
2. `start_run` 時 repo raise → `run_id is None`，不拋例外（fail-open）。
3. `run_id is None` 時 `log_step` 與 `finish_run` 不呼叫 repo。
4. `log_step` 連續呼叫：`step_number` 依序 1, 2, 3；欄位原樣傳遞。
5. `log_step` repo raise → 吞掉。
6. `finish_run`：`latency_ms` 為 `int((time.time() - start_time) * 1000)`（patch `time.time`）、預設 `status="completed"`。
7. `TelemetryManager.start_trace`：未傳 tags 時 `propagate_attributes` 收到 `tags=["fsm", <ENVIRONMENT>]`、`environment`、`metadata={}`；`start_observation(as_type="chain")`。
8. `end_span`：只帶非 None 的 `output`／`status_message`／`level`；全 None 時不呼叫 `update` 但呼叫 `end`。
9. `end_span`／`end_trace` 收到 `NoOpSpan` 或 None 直接返回。
10. `record_generation`：`usage` → `usage_details` 映射、`latency_ms` 進 `metadata`、無 usage 時 `usage_details=None`。
11. `flush` 例外被吞；client 為 None 時不做事。
12. Client 只初始化一次：連續兩次 `_get_client()`，`Langfuse(...)` 只被建構一次；初始化失敗後不再重試。
13. Pipeline 一輪（chitchat 路徑，沿用 `tests/test_pipeline.py` 的 mock 模式）後，`trace_logger.log_step` 的 `(action_type, tool_name)` 序列快照。
14. **Langfuse SDK 合約**（見 B.3）。
15. **現行 OTel 父子結構快照**（Q9 的基準）：以真實 `Langfuse` client 搭配 OTel `InMemorySpanExporter`（不設 key 對外 export；以 span processor 注入記憶體 exporter，確認 0 網路），跑 `start_trace → start_span → record_generation → end_span → end_trace`，記錄每個 span 的 `parent`／`trace_id`。預期（待實測確認）：stage span 與 generation **沒有**以 trace 為 parent，而是各自 root。再記錄同一 task 連跑兩輪、第二輪 `session_id=None` 時，第二輪 span 上的 session 屬性（預期沿用第一輪）。若無法在不連網的前提下建構真實 client，退而在 OTel context 層斷言 `end_trace` 後 `otel_context.get_current()` 仍殘留 langfuse 屬性。此測試鎖住的是**有缺陷的現況**，Q9 計畫實作時會明確改寫它的期望值。

**C2 — Gateway（盤點 A.6）**

> 共通前置：`_try_groq`／`_try_gemini` 讀 `settings.GROQ_API_KEY`／`GEMINI_API_KEY`（`llm_client.py:167,193`），本機有值、CI 為空。**每個 C2 測試都必須以 monkeypatch 明確設定** `GROQ_API_KEY`、`GEMINI_API_KEY`、`GROQ_MODELS`、`GEMINI_MODEL`、`OLLAMA_ENABLED`、`OLLAMA_BASE_URL`、`OLLAMA_MODEL`、`LLM_PRIMARY_PROVIDER`，否則本機與 CI 結果不同（審查 #6）。HTTP 回應一律用真實 `httpx.Response(status, request=httpx.Request(...))`，因為 `MagicMock` 回應的 `raise_for_status()` 不會 raise（審查 #8）。

1. 請求 body 快照（Groq／Gemini／Ollama 各一）：`model`、`temperature=0.2`、`max_tokens`（800／1500／800）、`response_format` 透傳；`timeout` 以 patch `src.agent.llm_client.httpx.AsyncClient` 為 mock 類別擷取建構參數（30／30／90）。Ollama 案例須另 stub `_is_ollama_online`（它自己會建 `AsyncClient(timeout=0.5)` 並 `.get`）。
2. Message 清洗：`content=None` → `""`，原 list 不被修改。
3. Fallback 全順序（以 patch 各 `_try_*` 記錄呼叫序）：
   - `groq`：`groq[:1] → gemini → groq[1:] → ollama`；
   - `gemini`：`gemini → groq(全部) → ollama`；
   - `ollama`：`ollama → gemini → groq`；
   - 未知值（如 `"foo"`）走 gemini 路徑。
   - 全失敗：`RuntimeError` 且訊息以 `"All LLM endpoints failed."` 開頭、含各 provider 錯誤。
4. Groq 清單只有一個模型時不會二次呼叫 groq。
5. 缺 key：`GROQ_API_KEY=""` → `_try_groq` 回 None 且不發請求；Gemini 同理；`OLLAMA_ENABLED=False` → 不 ping。
6. 429 邊界：`retry-after` 缺席 → sleep 3.0；`"1"` → 3.0；`"7"` → 7.0；`"abc"` → 3.0；重試後仍 429 → raise（觸發 fallback）。
7. 503：sleep 1.5 重試一次；429 後接 503 → **不再重試**，直接 raise。
8. 失敗路徑 telemetry：`record_generation(level="ERROR", status_message=..., completion="")`、名稱 `"llm-call:{model}"`。
9. `call_structured_json` 解析：```json fence、前後雜訊、**不含大括號的** list（如 `[1,2]`）非 dict → 重試（注意 `[{"a":1}]` 會被 `{`／`}` 擷取縮成 `{"a":1}` 而成功，`llm_client.py:335-338`，也一併鎖住）、`"json"` 字眼僅在缺少時注入一次、self-correction 追加 assistant + user 兩則訊息。
10. Token 加總與 `model_used`：JSON 模式失敗→純文字→重試，回傳 tokens 為各次加總、model 為最後一次。
11. **全部解析失敗不 raise**：依問候語正則回傳 `{"intent": "chitchat"|"search", "location": None, "cuisine": None}`（`llm_client.py:363-382`），各取一個問候語與非問候語輸入鎖住；另鎖住純文字模式中的例外會往外拋（`:315`）。（Q10 會改變此行為，屆時於 Q10 計畫改寫本測試的期望值。）
12. 取消：`AgentEngine.disambiguate_area` 逾時時回傳 `(False, area, [])`，`area` **未 strip**（`core.py:140`）。以真實 `wait_for` 包一層、`timeout=0.01`，慢速 mock 放在 `httpx` post 層，斷言被取消的嘗試沒有 `record_generation`；不要 patch `asyncio.wait_for` 直接 raise（會留下未 await 的 coroutine，也沒有測到取消）。
13. `model_used` 格式：`_try_ollama` 回傳 `"ollama (<OLLAMA_MODEL>)"`；Groq／Gemini 回傳原模型名。
14. `call_llm_with_failover`（`core.py:70-78`）回傳形狀快照。

**C3 — Prompt／Skill（盤點 B.5、C.5）**

1. `load_prompt`：`{key}` 被替換、未提供的 `{other}` 與 JSON 範例 `{"a": 1}` 原樣保留。
2. 不存在的 prompt → fallback；檔案存在時去除首尾空白；**檔案存在但內容為空 → 回傳 `""` 而非 fallback**（`skill_loader.py:52,75`）。
3. 快取：第二次讀取不再呼叫 `Path.read_text`；`reload()` 後重讀。
4. `get_intent_parser_prompt()` 完整輸出快照（含注入的 `IntentOutput` schema）。
5. Etiquette 匹配：大小寫不敏感、日文 trigger（`ラーメン`）子字串命中、無 trigger 註解的檔案被略過、命中順序依檔名排序、`max_skills` 上限、`max_skills=0` 回空。
6. `build_synthesis_system_prompt` 輸出快照，覆蓋 `resolved_category ∈ {food, drink, souvenir}` × `store_count ∈ {1, 3}` × `is_wide_area ∈ {True, False}`（12 組）；`location_name`、`cuisine`、`user_query` 固定為常數，確保快照確定性。
7. `build_follow_up_system_prompt(is_comparison=True/False)` 快照。
8. `get_recommendation_card_prompt()` 四層 fallback 各一：patch `src.agent.stages.synthesis.get_skill_loader` 回傳以 `tmp_path` 建立的**新** `SkillLoader`（不可用已快取的 `_default_loader`），並 patch `AGENT_SYSTEM_PROMPT_PATH`。第三層在「核心人格存在但 `card-synthesis` 缺席」時觸發，回傳**未 strip** 的 `agent_system.md` 原文（`synthesis.py:62-72`）。

快照存為 `tests/fixtures/characterization/*.txt`，首次以現行程式產生；比對採完整字串相等。

**C4 — Eval（盤點 D.5）**

1. 以現行程式跑 `EvaluationEngine(live_mode=False).run_evaluation()`，將 `total_cases`、四個比率、`all_passed_gate`、每案 `(case_id, tier1..4_pass)` 存成 `tests/fixtures/eval_golden_summary.json`；測試逐欄比對。延遲欄位不比對（非確定性）。
2. 門檻邊界：以 stub 的 `evaluate_tier*` 構造剛好 0.90／0.95 的情境，斷言 `all_passed_gate`。
3. p50／p90 演算法（`evaluator.py:333-334` 的索引公式）以固定延遲序列鎖住；patch `src.eval.evaluator.time` 模組，而非全域 `time.time`。
4. `limit=N` 只跑前 N 案；`limit=0` 跑全部（`evaluator.py:275`）。
5. Tier 4 不參與 gate（`evaluator.py:337`）。

> 審查實測：離線 eval 0 個網路連線、約 0.25 秒、多次執行結果一致；但 20 案全部四個 tier 皆通過，黃金摘要的鑑別力有限——#2、#3、#5 的 stub 測試才是主要防線。

### C.4 Done criteria

- `python -m ruff format src/ tests/ && python -m ruff check src/ tests/ && python -m mypy src/ && pytest` 全綠。
- `git diff --stat src/` 為空。
- `python scripts/run_eval.py --dry-run` 的四個比率、每案 pass/fail 與 gate 結果與修改前相同（延遲與 Neon 即時 trace 不比對——dry-run 會印延遲並讀取 Neon，本就非確定性）。
- 新增測試總耗時 < 2 秒（0ms 原則）。

---

## Part D — 文件同步（AGENTS.md Co-Evolution）

- `CHANGELOG.md`：記錄 Part A（測試隔離修正）、Part B（langfuse 版本範圍）、Part C（characterization tests）。Part A 的條目要註明：`docs/ARCHITECTURE.md:346` 宣稱的 `ENVIRONMENT=test` 保證，在此修正後才真正成立。
- 每個 commit 落地後同步更新本計畫 Status（Active Plan Sync）。
- `docs/ARCHITECTURE.md`：Part B 若架構文件列有依賴版本則同步；否則不動。
- `src/eval/reporter.py`、`public/index.html`：不受影響（無 pipeline／payload／模板變更），**不需**重新生成與 Playwright 驗收。
- 盤點文件 §F 第 0 步完成後更新狀態。

## Part E — 執行順序與 commit 切分

整體順序依盤點文件 §H 定案：**Q11+Q8 → C1 → Q9 → 抽 tracing → C2 → Q10 → 抽 gateway → C3、C4**。本計畫涵蓋其中的 Q11、Q8、C1–C4；Q9、Q10 與兩次抽取各有獨立計畫，穿插在中間。

1. Commit 1：Part A（回歸測試紅燈 → conftest 修正 → 綠燈）。
2. Commit 2：Part B（含 SDK 合約測試）。
3. Commit 3：C1。→ 接著執行 Q9 計畫、抽 tracing 計畫。
4. Commit 4：C2。→ 接著執行 Q10 計畫、抽 gateway 計畫。
5. Commit 5–6：C3、C4。
6. 每個 commit 前跑完整 pre-push 檢查；每批完成後回報。

## Part F — 風險

- **Part A 讓原本「偷偷連 Langfuse」的測試改走 NoOp**：若有測試意外依賴真實 client 的副作用（例如斷言某物件是 Langfuse observation），會轉紅。預期沒有，以全套 pytest 確認。
- **Part A 的模組頂層 `os.environ` 寫入**會影響同一 process 內其後啟動的子程序（若有測試 spawn subprocess）。grep 確認後再定案。
- **快照測試過於脆弱**：prompt 檔案的任何文字修改都會讓 C3 快照紅燈。這是刻意的（抽取期間任何 prompt 變動都應被察覺），但抽取完成後應評估改為較寬鬆的斷言。
- **C4 黃金摘要**若 eval 有非確定性（例如依賴 dict 順序或時間），首次產生後可能不穩定；先連跑 3 次確認一致再提交。

---

## Part G — 審查紀錄

**2026-12-16 — Independent Research Subagent 審查**（唯讀；含離線 eval 實測與 SDK 簽名檢查）。結論：**ready with fixes**，已全部採納：

| # | 類型 | 內容 | 修訂位置 |
|---|---|---|---|
| 1 | GAP | 回歸測試未守住 import-time 那層 | A.2、A.3 |
| 2 | — | 機制確認無誤（無 root conftest、env 優先、lazy import、無快取 client） | A.4 |
| 3 | GAP | `.env` 其他外部 key 與 Ollama ping 同樣外洩到測試 | A.5（不擴大範圍，登記待辦） |
| 4 | SUGGESTION | C1 telemetry 測試需自行注入 settings | A.4 |
| 5 | ERROR | 既有測試未檢查真實 SDK 簽名 → 新增合約測試 | B.3、C1 #14 |
| 6 | GAP | C2 依賴環境中的 key → 每個測試明確 monkeypatch | C2 前置 |
| 7 | ERROR | timeout 擷取方式、Ollama 需 stub ping | C2 #1 |
| 8 | ERROR | 需真實 `httpx.Response`；補 429→503 不重試 | C2 前置、#7 |
| 9 | ERROR | `[{"a":1}]` 會被縮成 dict 而成功 | C2 #9 |
| 10 | GAP | 漏了「全部失敗不 raise、回意圖兜底」 | C2 #11 |
| 11 | ERROR | `call_llm_with_failover` 行號；逾時回未 strip 的 `area`；取消測法 | C2 #12、#14 |
| 12 | SUGGESTION | 空檔回 `""`；第三層 fallback 條件；快照輸入固定 | C3 #2、#6、#8 |
| 13 | SUGGESTION | patch 模組 `time`；`limit=0`；Tier 4 不在 gate | C4 |
| 14 | ERROR | dry-run 不可能「完全相同」 | C.4 |
| 15 | SUGGESTION | Status 同步；ARCHITECTURE.md:346 宣稱需 CHANGELOG 註明 | Part D |
