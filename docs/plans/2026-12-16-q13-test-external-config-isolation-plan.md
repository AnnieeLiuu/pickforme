# Q13: Test External-Config Isolation Plan（測試環境外部設定隔離）

- **Date**: 2026-12-16
- **Status**: Completed — Step 1（2026-12-16）、Steps 2–3（2026-12-17）、§5 唯讀查詢與假資料清除皆完成
- **Parent**: [`2026-12-16-test-isolation-langfuse-pin-and-characterization-plan.md`](2026-12-16-test-isolation-langfuse-pin-and-characterization-plan.md) §A.5（調查結果）；[`2026-12-16-harness-extraction-inventory.md`](2026-12-16-harness-extraction-inventory.md) §H
- **Priority**: 最高。第 1 步排在 Q8 之前；第 2、3 步在 C1 之前完成。
- **Push freeze**：第 1 步完成前 PickForMe **不 push**（pre-push hook 會在本機跑 pytest，每次都會寫入正式 Neon）。文件與程式可先在本機 commit，第 1 步完成後一起 push。
- **Constraints**：不改 `src/`；不改變使用者可見行為；所有測試 0ms 離線。

---

## 1. 問題摘要

調查（§A.5）以暫存 plugin 阻斷並記錄所有對外連線後確認：

- 5 個測試連到正式 Neon。其中 `test_case11` 每次都會 upsert 假資料（`google_place_id="test_yamatoshi_place_id"`）到 `restaurants`／`tabelog_cache`；兩個 prewarm 測試會在背景觸發 `auto_archive_by_watermark(delete_after_archive=True)`，正式 `agent_runs` 超過 500 筆時會在本機**刪除正式 trace**（`cold_storage.py:268`，本機無 `K_SERVICE`，安全鎖不生效）。
- 數個測試在本機有 key 時呼叫真實 Groq、Gemini（chat 與 embedding）、Google Geocoding、Ollama；兩個測試在本機與 CI 都會真的爬 Yahoo 搜尋。
- 根因與 Q11 相同：`src/config.py:57` 的 `settings` 單例在 import 時讀取本機 `.env`；測試只覆寫了 `ENVIRONMENT`。
- 這些連線錯誤全被程式吞掉，所以測試全綠、平常看不出來。

---

## 2. 第 1 步：conftest 讓測試看到「與 CI 相同、且無正式連線」的設定

### 2.1 目標

測試期間 `settings` 等於「沒有 `.env` 的 CI 環境」再加上三項安全覆寫：

| 欄位 | 測試期間的值 | 理由 |
|---|---|---|
| `ENVIRONMENT` | `test` | Q11 |
| `DATABASE_URL` | `postgresql://test:test@invalid.invalid:5432/pickforme_test` | `.invalid` 是 RFC 2606 保留網域，保證無法解析；比程式預設的 `localhost:5432` 更安全（開發機可能真的有本機 Postgres） |
| `OLLAMA_ENABLED` | `false` | 預設 `True` 會在本機與 CI 都 ping `localhost:11434` |
| `IDE_AGENT_BRIDGE_URL` | `http://invalid.invalid/agent/diagnose` | 預設 `127.0.0.1:8000`，且 `bridge.py:19` 在值為空時也會退回該位址；若本機 IDE agent 正在執行，測試會把請求轉給一個讀正式設定的 process（`test_devops_subagent_run_diagnosis`、`entity_resolver.py:564`） |
| 名稱以 `KEY`／`TOKEN`／`SECRET` 結尾的欄位 | `""` | 由 `Settings.model_fields` **動態**找出（目前為 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_WEBHOOK_SECRET`、`GOOGLE_PLACES_API_KEY`、`GEMINI_API_KEY`、`GROQ_API_KEY`、`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`），日後新增的金鑰欄位自動涵蓋，符合 AGENTS.md 的 Anti-Hardcoded Mapping 原則 |
| 其他所有欄位 | 程式預設值（＋ shell 環境變數） | 與 CI 相同。例如本機 `.env` 的 `LLM_PRIMARY_PROVIDER`、`OLLAMA_MODEL`、`TELEGRAM_ALLOWED_USER_ID` 不再影響測試 |

`GCS_BUCKET_NAME` 維持預設值 `pickforme-cold-archive`（`tests/test_config.py:7` 斷言此預設值）。**只有在 DB 連不上的路徑上才安全**：歸檔流程在第一個 `SELECT COUNT(*)` 就失敗，不會走到上傳。但 `tests/test_cold_storage.py:77`、`:216` 自己 mock 了 pool、卻沒 mock `_try_upload_to_gcs`，會建立真實 `storage.Client()`（`cold_storage.py:41`）。本機目前安全只是因為沒裝 google-cloud-storage、也沒有 ADC；它在 `requirements.txt:20` 內，CI 會安裝。因此第 1 步一併加入 autouse patch：`ColdStorageArchiver._try_upload_to_gcs` 一律回傳 `False`（見 2.2 第 8 點）。

### 2.2 實作（只改 `tests/conftest.py`）

在現有 Q11 頂層區塊中：

1. 保留 `assert "src.config" not in sys.modules`。
2. 在 import 前設定 `os.environ`：`ENVIRONMENT=test`、`DATABASE_URL=<invalid>`、`OLLAMA_ENABLED=false`。
3. `from src.config import Settings, settings`（此時單例已帶上述三項，但仍混有 `.env` 的其他值）。
4. 對 `Settings.model_fields` 中名稱以 `KEY`／`TOKEN`／`SECRET` 結尾者，設 `os.environ[name] = ""`（環境變數優先於 `.env`，空字串會覆蓋）。
5. 建立 `clean = Settings(_env_file=None)`（不讀 `.env`，只讀程式預設＋環境變數＝ CI 等價），再把每個欄位 `setattr(settings, name, getattr(clean, name))` 寫回**同一個**單例物件。所有模組持有的是同一個 `settings` 參照，因此全部生效。
6. 記錄 `CONFTEST_SETTINGS = settings.model_dump()`（在 setattr 之後擷取，故不稱 import-time）供回歸測試比對；不輸出、不記錄任何原始 `.env` 值。
7. **DB pool stub（必要，非選用）**：autouse fixture `monkeypatch.setattr("src.db.connection.db_pool", <stub>)`，stub 的 `connection()` 立即 raise `psycopg.OperationalError`。理由：所有呼叫端都是 `from src.db.connection import get_db_pool`（`devops.py:8`、`restaurant.py:5`、`cold_storage.py:13`、`session.py:5` 等），patch 函式本身無效；但 `get_db_pool` 在全域 `db_pool` 非 None 時直接回傳它（`connection.py:26`），所以換掉全域變數能涵蓋所有呼叫端。這同時是擋正式 DB 的第二道防線，並消除 10 秒逾時。測試若自行 mock pool（如 `test_cold_storage.py`），仍以它們的 mock 為準。
8. autouse patch `ColdStorageArchiver._try_upload_to_gcs` → `False`（見 2.1）。

autouse fixture 維持 Q11 的 `setenv`／`setattr(ENVIRONMENT)`。

### 2.3 回歸測試（`tests/test_real_world_regressions.py`，Case 61，先紅後綠）

`test_case_61_test_settings_isolated_from_local_env_and_production`：

- `settings.DATABASE_URL` 的 host 為 `invalid.invalid`，且 `tests.conftest.CONFTEST_SETTINGS["DATABASE_URL"]` 也是（守住頂層防線，理由同 Case 60）。
- **不依賴真實 `.env` 的機制驗證**：在 `tmp_path` 寫一份含哨兵值（假 key、假 Neon 主機）的 `.env`，斷言 `Settings(_env_file=that_path)` 的每個 KEY／TOKEN／SECRET 欄位為 `""`、`DATABASE_URL` host 為 `invalid.invalid`——證明修正所依賴的「環境變數優先於 `.env`」機制，CI 上也有效。
- `src.db.connection.db_pool` 是 stub，`connection()` 會 raise。
- 動態列舉 `Settings.model_fields`，名稱以 `KEY`／`TOKEN`／`SECRET` 結尾者皆為 `""`。
- `settings.OLLAMA_ENABLED is False`。
- `.env` 無法影響其他欄位：除了上述覆寫欄位，`settings` 其餘欄位等於 `Settings(_env_file=None)` 的值。
- Docstring 註明根因（§1）與防禦邏輯。

紅燈預期：修正前本機與 CI 都會失敗（`DATABASE_URL` host 不是 `invalid.invalid`、`CONFTEST_SETTINGS` 不存在）。注意「其餘欄位等於 `Settings(_env_file=None)`」這一項在 CI 上修正前就會通過，鑑別力來自哨兵 `.env` 那項。

⚠️ **紅燈步驟只能跑單一 node id**：`pytest "tests/test_real_world_regressions.py::test_case_61_test_settings_isolated_from_local_env_and_production"`。修正前跑整個檔案會執行 `test_case11`，寫入正式 Neon。

另補 **webhook secret 測試**：原本只有 CI 透過 `ci_dummy_secret` 與 `tests/test_bot.py:79` 覆蓋 `webhook.py:30-31` 的驗證；第 1 步清空後就沒有覆蓋。新增測試以 `patch.object(settings, "TELEGRAM_WEBHOOK_SECRET", "x")`，斷言無 header → 403、正確 header → 200。`.github/workflows/ci.yml:21` 的 `TELEGRAM_WEBHOOK_SECRET` 變成無作用，一併移除。

### 2.4 影響面與風險

- **測試速度**：有了 2.2 第 7 點的 pool stub，DB 呼叫會立即失敗，不會變慢。若沒有 stub：`pool.connection()` 會等滿 `timeout=10.0`（`connection.py:34`）後拋 `PoolTimeout`；而 pytest-asyncio 每個測試一個 event loop，全域 pool 的 worker 隨第一個 loop 消失，之後每次**依序的** DB 呼叫都要等 10 秒（case11 讀＋寫、case4 讀、devops `:89`／`:119`），合計約 30–60 秒。CI 對 `localhost:5432` 本來就走這條路，可用 CI 的 `pytest --durations` 當基準。
- **預期不會有測試轉紅**：依賴 `TELEGRAM_ALLOWED_USER_ID` 的測試都自行 patch（`test_bot.py:21,53`、`test_prewarm_wide_area.py:82`）；依賴 provider／key 的測試也自行 patch（`test_agent.py:94-141`、`test_real_world_regressions.py:2830,3156`）；Ollama 判斷已 mock；`test_langfuse_telemetry` 與 `test_config.py:16` 顯式傳值。沒有 key 時 `geocode_location`（`google_places.py:153`）與 `get_embedding`（`embedding.py:29`）會提前返回。但 `test_fsm_run_pipeline_end_to_end` 與 `test_telegram_handler_prewarm_command` 會改走與 CI 相同的路徑，需量測。若仍有紅燈，代表該測試原本依賴本機設定，逐一判斷，不改 `src/`。
- **GitHub Actions**：workflow 設了 `TELEGRAM_WEBHOOK_SECRET=ci_dummy_secret`。第 1 步會把它清空，讓本機與 CI 一致。
- **新建 `Settings()` 的測試**（`tests/test_config.py:11`、`tests/test_langfuse_telemetry.py`）仍會讀 `.env`，但都顯式指定斷言欄位，不受影響；不在本步處理。
- **子程序**：`os.environ` 的改動會傳給子程序（目前只有 `node`），無害。

---

## 3. 第 2 步：autouse 網路守門（C1 之前）

依 Scratch SOP 把調查用的攔截 plugin 升級為 `tests/` 內的 autouse fixture（或 `tests/conftest.py` 註冊的 plugin）：

- 攔截層：`socket.getaddrinfo`、`socket.socket.connect`／`connect_ex`、`httpx.Client.send`／`AsyncClient.send`、`psycopg.Connection.connect`／`AsyncConnection.connect`、`psycopg_pool.AsyncConnectionPool.open`／`.connection`。psycopg 使用 libpq（C）直接連線，只攔 Python `socket` 攔不到，必須在 psycopg 層攔。
- 放行：**只放行 asyncio 的內部 socketpair**（不是所有 loopback TCP port，否則本機 IDE bridge `127.0.0.1:8000`、Ollama `:11434` 會漏網）與 in-process ASGI host（`testserver`、`test`）。
- 違規時讓測試**失敗**，訊息列出目標主機與 `src/` 內的呼叫堆疊。
- 調查時遇到的兩個坑要寫進實作註解：取堆疊要用 `lookup_lines=False`（否則觸發 pytest assertion rewrite 的 AST 遞迴錯誤），以及 Windows asyncio 的 loopback socketpair 必須放行。
- 回歸測試：守門機制本身會攔截一個刻意的 `httpx` 呼叫與一個 `psycopg` 連線。

### 3.1 實作結果（2026-12-17）

- `tests/network_guard.py`（由 `scratch/netguard_probe.py` 升級，scratch 檔已刪除）＋ `tests/conftest.py` 的 autouse fixture `network_guard`。
- 與原計畫的差異：
  - **全域 `db_pool` stub 的存取也算違規**（第 1 步的 stub 移入守門模組）：受測程式吞掉例外時測試仍會失敗，迫使測試明確 mock repository，而不是默默依賴「DB 連不上」的路徑。
  - httpx 依 **transport 類型**判斷（只擋 `HTTPTransport`／`AsyncHTTPTransport`），不靠 host 白名單；ASGI／`TestClient` 自然放行。
  - socket 層只在 `socket.socketpair()` 執行期間放行 connect；`getaddrinfo` 一律阻斷（含 `127.0.0.1`）。
- 回歸測試：Case 62（各層阻斷與記錄、IDE bridge 的 loopback 不放行、ASGI 與 socketpair 放行）；Case 61 改為顯式清空其刻意觸發的 DB 違規。
- 驗證：290 passed（約 10 秒）；調查探針疊加執行時零紀錄。

## 4. 第 3 步：補 mock（C1 之前）

針對 §A.5 表列測試補齊 mock，使其在守門下通過且不改變斷言：

| 測試 | 需 mock |
|---|---|
| `test_case11_…`、`test_case4_…` | `RestaurantRepository`（`get_by_google_place_id`、`save_restaurant_with_tabelog`） |
| `test_prewarm_wide_area_fallback_on_new_command_or_query`、`test_regression_prewarm_cancellation_and_invalid_choice` | `ColdStorageArchiver.auto_archive_by_watermark`（或 handler 的 `_background_check_and_archive`） |
| `test_devops_subagent_run_diagnosis` | `get_db_pool` |
| `test_telegram_handler_prewarm_command` | LLM client、`GooglePlacesClient.geocode_location` |
| `test_fsm_run_pipeline_end_to_end` | `get_embedding` |
| `test_state_2_places_ladder_excludes_seen_and_expands_radius`、`test_specialty_guide_db_write_back_and_read_through` | Yahoo grounding（`TabelogScraper._fetch_and_parse_grounding`）、`_fetch_official_authority_guide` |
| `test_cold_storage.py:77`、`:216` | `_try_upload_to_gcs`（第 1 步已有 autouse patch；此處改為測試內明確 mock，讓意圖清楚） |
| 重試路徑呼叫 `httpbin.org` 的測試（`tabelog_scraper.py:595`） | 守門啟用後會被抓出，逐一補 mock |

**實作結果（2026-12-17）**：守門啟用後實際被攔下的是 7 個測試，全部以 `monkeypatch` 加上與原本失敗路徑等價的 mock（repository 回傳 `None`＝快取未命中／寫入失敗；Yahoo grounding 回傳 `[]`；官方攻略回傳 `None`；devops 的 `get_db_pool` 拋 `OperationalError`；背景歸檔改為 no-op），斷言未改：`test_specialty_guide_db_write_back_and_read_through`、`test_devops_subagent_run_diagnosis`、`test_state_2_places_ladder_excludes_seen_and_expands_radius`、`test_prewarm_wide_area_fallback_on_new_command_or_query`、`test_case4_…`、`test_case11_…`、`test_regression_prewarm_cancellation_and_invalid_choice`。表中 `test_telegram_handler_prewarm_command`、`test_fsm_run_pipeline_end_to_end` 在第 1 步清空 key 後已提前返回、不再嘗試連線；`test_cold_storage.py` 由 autouse 的 GCS patch 涵蓋；`httpbin.org` 路徑未被觸發——皆無須修改。

這一步會**修改既有測試**（只加 mock，不改斷言）。§H Q5 的「第 0 步不改既有測試」指的是 characterization tests 不動既有測試；本步是獨立的缺陷修正，依 AGENTS.md 屬必要修改，需在計畫審查與使用者確認時明示。

---

## 5. 正式 DB 唯讀查詢（使用者已在 BehindTheAnswer session 同意；執行前在本 session 再確認）

- 以 `.env` 的 `DATABASE_URL` 連線，**不輸出任何連線字串或 key**。
- **唯讀保證**：psycopg 在 autocommit 關閉時會自動開交易，在裡面再下 `BEGIN READ ONLY` 只會得到「已有交易進行中」的警告，交易仍是可寫的。因此改為：`psycopg.connect(url, prepare_threshold=None)`（Neon pooler 是 PgBouncer transaction mode），設 `conn.read_only = True`，第一個 SELECT 之前先斷言 `SHOW transaction_read_only` 回傳 `on`，並 `SET LOCAL statement_timeout = '15s'`。結束時 rollback、關閉連線。
- 只執行 `SELECT`。

查詢：
1. `restaurants` 中 `google_place_id = 'test_yamatoshi_place_id'`，以及其他疑似測試資料（`google_place_id` 以 `test`／`mock`／`fake` 開頭、或不像 Google Place ID）：筆數、`created_at`；對應的 `tabelog_cache` 列與 `updated_at`。
2. `agent_runs`：總筆數、最早與最晚的 `created_at`。
3. 歸檔對照：讀本機 `data/cold_archive/**/agent_runs_*.parquet` 的 50 個 `run_id`，查有幾個仍在 `agent_runs`。若全都不在 → 曾被刪除（但無法區分測試觸發或手動 `/api/admin/archive`）；比對歸檔檔案時間（2026-10-10 17:10 本地時間）與當天的 git 活動可作旁證。
4. `agent_runs` 與 `chat_sessions` 中是否有測試用 chat_id（`999`、`100`、`12345`、`99999`）的紀錄。
5. `agent_steps` 中歸檔 run_id 是否仍存在。
6. `MIN(agent_runs.created_at)` 與首次部署／首次 commit 日期比較：若最早的紀錄晚很多，代表舊 trace 曾被刪除。
7. 檢查舊 OneDrive checkout（AGENTS.md 連結的 `C:/Users/User/OneDrive/文件/2026/PickForMe/`）是否也有 `data/cold_archive/`：以前從那裡跑測試，歸檔會寫在那裡。
8. 記下 Neon point-in-time restore 的保留期限，作為若要還原時的參考（從 Neon 主控台確認，不由本步驟操作）。

**清除假資料不在本步範圍**，結果回報後另經使用者同意。

### 5.1 查詢結果（2026-12-16 執行；`conn.read_only=True`，已斷言 `transaction_read_only = on`，只有 SELECT）

**正式資料中確實有測試假資料，但沒有 trace 被刪除的跡象。**

| 項目 | 結果 |
|---|---|
| `restaurants` 總數 | 331（321 筆為 `ChIJ…` 真實 Google Place ID） |
| `test_yamatoshi_place_id`（目前 `test_case11` 使用的 ID） | **不存在**。推測原因：較早的假資料 `test_yamatoshi_id` 已佔用同一個 `tabelog_url`（`UNIQUE`），之後每次 upsert 都因唯一鍵衝突失敗並被吞掉（推測，未重現） |
| 疑似測試假資料（`restaurants`） | **10 筆**：`place_katsu_123`、`place_sutadon_999`、`test_yamatoshi_id`（2026-10-11 08:11–08:54 UTC）；`p1`–`p6`（`Shop 1`–`Shop 6`）、`place_pharos_123`（2026-10-24 16:51 UTC） |
| 對應 `tabelog_cache` | 2 筆：`place_sutadon_999`、`test_yamatoshi_id`（**假 place ID 對應到真實 Tabelog 網址**） |
| `agent_runs` | 148 筆（2026-10-09～2026-12-13），遠低於 500 筆水位 → 自動歸檔的 DELETE **從未被觸發** |
| 本機歸檔的 50 個 run_id | **50/50 仍在 `agent_runs`**，48/50 在 `agent_steps` → 2026-10-10 那次歸檔沒有刪除資料（應為不刪除的手動歸檔） |
| 最早的 `agent_runs` | 2026-10-09 03:48 UTC，與歸檔的最早紀錄一致 → 無舊資料被刪除的跡象 |
| 測試用 chat_id 的 `agent_runs` | `999`：18 筆（2026-10-09～2026-11-13）；`12345`：2 筆（2026-11-13） |
| 測試用 chat_id 的 `chat_sessions` | `999`、`12345` 各 1 筆（2026-11-13） |
| `prewarm_jobs` | 7 筆，全部 `completed`（無 `failed`，devops 的自動修復 UPDATE 不會有作用對象） |
| 舊 OneDrive checkout | 路徑已不存在，無法檢查 |

**旁證**：2026-11-13 14:39–14:56 UTC（台北 22:39–22:56）的測試 chat_id 紀錄，與當晚 22:41、22:57 的 commit／push 時間吻合，符合「pre-push 在本機跑測試時寫入」。2026-11-13 之後沒有新的測試 chat_id 紀錄，表示寫入 `agent_runs`／`chat_sessions` 的測試路徑之後已被 mock 掉；目前仍會寫入的只有 `test_case11` 的 upsert（且推測一直因唯一鍵衝突而失敗）。

**Neon PITR 保留期限**：需在 Neon 主控台確認（本步驟未操作）。

**測試假資料清除：已刪除（2026-12-16，使用者核可）**
- 範圍：`restaurants` 10 筆（`place_katsu_123`、`place_sutadon_999`、`test_yamatoshi_id`、`p1`–`p6`、`place_pharos_123`）、chat_id `999`／`12345` 的 `agent_runs` 20 筆、`chat_sessions` 2 筆；外鍵 `ON DELETE CASCADE` 連帶刪除 `tabelog_cache` 2 筆、`agent_steps` 52 筆（`review_embeddings` 0 筆，`prewarm_jobs` 無相關列）。
- 做法：先以唯讀連線完整匯出（含相依資料與外鍵盤點）；再於**同一個交易**內以備份中的明確 id 清單刪除，每一步核對筆數，不符即 rollback。
- 驗證：刪除前筆數與備份完全一致（restaurants 10、tabelog_cache 2、review_embeddings 0、agent_runs 20、agent_steps 52、chat_sessions 2）→ DELETE 筆數 restaurants 10、agent_runs 20、chat_sessions 2 → commit 前交易內查詢全部為 0 → commit 後以新的唯讀連線再查，全部為 0。
- **備份檔只存在原本那台電腦**：`C:/Users/User/pickforme-backups/2026-12-16-neon-test-rows-backup.json`（不在 repo 內）。還原只能靠此備份或 Neon PITR。

---

## 6. GitLab CI

- **GitLab 已停用，不適用**（使用者 2026-12-16 確認）。CI 僅有 GitHub Actions（`.github/workflows/ci.yml`），其 `test` job 不注入 secrets。`.gitlab-ci.yml` 的移除另立獨立 commit。

## 6.1 其他說明

- **Push freeze 之外的正式 DB 讀取**：pre-push hook 會跑 `scripts/run_eval.py --dry-run`，它會讀 Neon（`run_eval.py:78`，只有 SELECT）。這不在 conftest 的控制範圍內，第 1 步完成後仍會發生；屬於刻意設計（儀表板顯示真實 trace），不在本計畫處理。
- **調查 plugin 保存**：依 Scratch SOP 把調查用 plugin 存到 `scratch/netguard_probe.py`，供 §7 的驗收與第 2 步升級使用；第 2 步完成後清掉。
- **文件同步**：在 `docs/ARCHITECTURE.md` 的測試章節（約 L330–346）與 `docs/SOP_ROOT_CAUSE_DEBUGGING.md` 記錄測試隔離約定（測試期間設定等同 CI、外部連線一律 mock）。

## 7. Done criteria（第 1 步）

- Case 61 先紅後綠；Case 60 仍綠。
- `python -m ruff format src/ tests/ && python -m ruff check src/ tests/ && python -m mypy src/ && pytest` 全綠；`git diff --stat src/` 為空。
- 以調查 plugin 再跑一次全套：**不再出現任何指向 Neon 的連線**，也沒有 Groq／Gemini／Geocoding／Ollama 呼叫（Yahoo 爬蟲屬第 3 步）。
- 記錄修正前後的 pytest 總耗時。
- CHANGELOG（Fixed）與本計畫 Status 同步更新。
- 解除 push freeze，與先前的本機 commit 一起 push。

---

## 8. 審查紀錄

**2026-12-16 — Independent Research Subagent 審查**（唯讀；以假 `.env` 驗證 pydantic-settings 行為；pydantic-settings 2.12.0、psycopg 3.3.6、psycopg_pool 3.3.3、pytest-asyncio 1.4.0）。結論：**ready with fixes**，已全部採納：

| # | 類型 | 內容 | 修訂位置 |
|---|---|---|---|
| 1 | OK | `_env_file=None`、空字串覆蓋、setattr、import 順序皆成立 | — |
| 2 | ERROR | patch `get_db_pool` 無效（呼叫端各自 import）→ 改換全域 `db_pool` stub，且列為必要 | 2.2 #7 |
| 3 | GAP | 變慢的機制與量級（每次依序 DB 呼叫 10 秒，合計約 30–60 秒） | 2.4 |
| 4 | GAP | 兩個 cold storage 測試可能上傳真實 GCS | 2.1、2.2 #8、§4 |
| 5 | GAP | IDE bridge 是通往正式設定的本機路徑 | 2.1、§3 |
| 6 | OK | KEY/TOKEN/SECRET 規則涵蓋目前欄位 | — |
| 7 | GAP | Case 61：哨兵 `.env` 驗證、改名 `CONFTEST_SETTINGS`、紅燈只跑單一 node id | 2.3 |
| 8 | GAP | webhook secret 覆蓋消失 → 補測試、移除 `ci.yml:21` | 2.3 |
| 9 | GAP | 說明為何預期不會轉紅 | 2.4 |
| 10 | ERROR | `BEGIN READ ONLY` 在 psycopg 隱式交易中無效 → `conn.read_only=True` 並先斷言 | §5 |
| 11 | GAP | 查詢補充：更多測試 chat_id、`agent_steps`、最早紀錄日期、舊 OneDrive checkout、PITR | §5 |
| 12 | GAP | `run_eval --dry-run` 讀 Neon；plugin 需存到 `scratch/`；`httpbin.org` | 6.1、§4 |
| 13 | SUGGESTION | ARCHITECTURE.md 與 SOP 文件同步 | 6.1 |
