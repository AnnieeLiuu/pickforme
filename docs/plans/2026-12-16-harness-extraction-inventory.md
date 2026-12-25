# Shared LLM Harness Extraction — Inventory (盤點)

- **Date**: 2026-12-16
- **Status**: Reviewed — Inventory only（只盤點，不改 `src/`、不改任何行為；已完成 subagent 審查，見 §I；§H 決策已記錄 2026-12-16）
- **Goal**: 從 PickForMe 抽出可共用的 LLM harness（獨立 repo，名稱未定，以下暫稱 `harness`），讓 PickForMe 與 BehindTheAnswer（LangGraph + Gemini，零成本）共同依賴。
- **Constraints**: 零成本；PickForMe 對使用者行為 100% 不變；遵循 AGENTS.md（Plan First + Subagent Review + Bug-Driven Regression Test）。
- **Scope**: Model gateway、Prompt registry、Skill/tool registry、Eval harness、Tracing/成本/延遲記錄。

> 行號以 commit `e5513f6` 為準。

---

## 0. 總覽

| 元件 | 主要檔案 | 通用程度 | 建議 |
|---|---|---|---|
| A. Model gateway | `src/agent/llm_client.py` (382 行) | 高（約 85%），但結構化輸出兜底寫死餐廳意圖 | **抽**（第 2 順位） |
| B. Prompt registry | `config/prompts/*.md` + `SkillLoader.load_prompt` | 載入機制通用；內容 100% PickForMe | **只抽載入器** |
| C. Skill / tool registry | `config/skills/`、`skill_loader.py`、`tools.py` | 觸發索引機制通用；組裝邏輯與工具 100% PickForMe | **只抽 trigger 索引**；`tools.py` 不抽 |
| D. Eval harness | `src/eval/`、`scripts/run_eval.py` | 低（約 20%）；Tier 定義、儀表板、資料來源全綁 PickForMe | **只抽 runner + 指標 + 門檻**，最後做 |
| E. Tracing / 成本 / 延遲 | `src/services/telemetry.py`、`src/agent/trace.py` | Langfuse facade 高（約 95%）；DB trace 綁 Neon schema | **抽 Langfuse facade + Step recorder 協定**（第 1 順位） |

兩個系統性發現：

1. **Tracing 有兩條平行管線**：Langfuse（`telemetry`，記每次 LLM 呼叫的 token/延遲）與 Neon DB（`AgentTraceLogger` → `agent_runs`/`agent_steps`，記每輪 FSM 步驟，餵 eval 儀表板與 `scripts/analyze_traces.py`）。兩者 API 不同、互不知道彼此。
2. **目前沒有「成本」記錄**，只有 token 數（`usage.input/output/total`）與延遲。成本為 $0 是因為全部走免費額度，程式裡沒有價目表或金額欄位。

---

## 0.1 設計原則：設定一律依賴注入（2026-12-16 定案）

**harness 不在 import 時讀環境變數、不建立全域 settings。** 設定由使用的應用程式建立並傳入（依賴注入），例如 `Gateway(config=GatewayConfig(...))`、`LangfuseTracer(config=...)`。PickForMe 的 adapter 讀自己的 `src.config.settings` 再傳進 harness；測試直接傳假設定，不需要碰環境變數。

- **理由**：Q11 的根因正是 `src/config.py:57` 在 import 時建立 `settings` 單例，使 `tests/conftest.py` 的 `setenv` 無效（見 `2026-12-16-test-isolation-langfuse-pin-and-characterization-plan.md` Part A）。共用函式庫若沿用這種寫法，每個使用它的專案（PickForMe、BehindTheAnswer）都會踩到同樣的問題。
- **與「每次呼叫重讀設定」的關係**：既有測試依賴「每次呼叫才讀設定」（A.4、`test_case_35_env_driven_model_hot_swap`）。兩者不衝突：harness 接受 config **物件或回傳 config 的 callable**；PickForMe adapter 傳入 `lambda: GatewayConfig.from_settings(settings)` 即可保留 lazy 行為，harness 本身仍不碰環境變數。
- **範圍**：PickForMe 內部的 `settings` 本次不改。
- 適用於 §A.3 `Gateway`、§E.3 `LangfuseTracer`／`StepRecorder`，以及之後所有 harness 元件。

## A. Model Gateway（`src/agent/llm_client.py`）

### A.1 現況

**位置與對外介面**

| 符號 | 行號 | 說明 |
|---|---|---|
| `GEMINI_OPENAI_URL` / `GROQ_OPENAI_URL` | 15–16 | 兩家都走 OpenAI 相容 ChatCompletions |
| `GROQ_FALLBACK_MODELS` / `GEMINI_PRIMARY_MODEL` | 18–19 | 預設模型 |
| `get_active_groq_models()` | 22–26 | 讀 `settings.GROQ_MODELS`（逗號分隔） |
| `get_active_gemini_model()` | 29–33 | 讀 `settings.GEMINI_MODEL` |
| `LLMClient._is_ollama_online()` | 42–52 | 0.5s ping `/api/tags` |
| `LLMClient._call_openai_compatible_api()` | 54–157 | 單次 HTTP；429 依 `retry-after`（下限 3s）重試 1 次、503 等 1.5s 重試 1 次；空內容視為失敗；成功/失敗都呼叫 `telemetry.record_generation` |
| `LLMClient._try_groq / _try_gemini / _try_ollama` | 159–236 | 各 provider 嘗試；缺 key 直接回 `None` |
| `LLMClient.call_text(messages, response_format=None, preferred_provider=None)` | 238–274 | 回傳 `(content, model_used, tokens)`；fallback 鏈見下 |
| `LLMClient.call_structured_json(messages, schema=None, max_retries=1, preferred_provider=None)` | 276–382 | JSON 模式 → 失敗退純文字 → 剝 Markdown fence → Pydantic 驗證 → self-correction 重試 → **全部失敗時回傳餐廳意圖兜底字典** |

**Fallback 鏈（`call_text`，L246–274）**

- `primary == "groq"`（預設）：`groq[0]` → `gemini` → `groq[1:]` → `ollama`（L248–263，特殊交錯順序）
- `primary == "ollama"`：`ollama → gemini → groq`
- 其他（含 `"gemini"`）：`gemini → groq → ollama`

> **2026-12-25 更新**：這些呼叫點已改用預設主模型（Groq），不再寫死 Gemini，見 `docs/plans/2026-12-25-intent-route-groq-plan.md`。

**依任務選模型**：目前不是 registry，而是呼叫端寫死 `preferred_provider="gemini"`：
- `src/agent/stages/intent.py:231-232`（Stage 1 意圖解析）
- `src/services/cuisine_guide.py:459`、`:538`（在地名物攻略 cache miss）

**呼叫者**

| 呼叫者 | 用法 |
|---|---|
| `src/agent/core.py:27,50,62` | Facade 建立 `LLMClient()`，並轉發 `_is_ollama_online`、`_call_openai_compatible_api`（私有方法外洩） |
| `src/agent/core.py:76` `AgentEngine.call_llm_with_failover` | **第二個公開 gateway 入口**，呼叫者：`src/agent/devops.py:67`、`scripts/agent_bridge_server.py:84,135`、`src/services/entity_resolver.py:613`（legacy 分支）；`tests/test_devops.py:11` mock 它 |
| `src/agent/core.py:121-125` `AgentEngine.disambiguate_area` | `call_structured_json(..., max_retries=1)` 包在 `asyncio.wait_for(timeout=2.0)` 內（**提前中止**），由 `src/bot/handlers.py:320` 呼叫 |
| `src/agent/pipeline.py:89,335` | 建立 client；chitchat 走 `call_text` |
| `src/agent/stages/intent.py:231,469-472,648,661,708,824,841` | Stage 1、trip-scoping、追問、工具路由判斷 |
| `src/agent/stages/synthesis.py:542-544` | Stage 4 卡片合成（`response_format=json_object`，失敗退純文字） |
| `src/services/entity_resolver.py:601-608` | Tabelog 實體比對（`schema=EntityVerifyResponse`） |
| `src/services/cuisine_guide.py:456-541` | 名物攻略 |
| `src/worker/prewarm.py:54-65` | 預熱 worker |
| `src/bot/handlers.py:279` | `/status` 顯示 `settings.LLM_PRIMARY_PROVIDER` |
| `scripts/check_live_models.py:21,31,68` | 檢查模型是否仍上線 |
| `src/eval/evaluator.py:107-125` | 離線 eval 以 `MagicMock` 取代 `fsm.llm_client` |

### A.2 通用 vs. 綁定 PickForMe

**通用（可直接搬）**
- OpenAI 相容 REST 呼叫、message 清洗（`None → ""`，L71–76）、429/503 退避（L91–105）、空內容判失敗（L120–121）
- Provider 嘗試 + 依 primary 決定順序、錯誤累積後 `RuntimeError`
- JSON 模式降級、fence 剝除、最外層 `{}` 擷取、Pydantic 驗證、self-correction 對話追加（L284–359）
- `"json"` 字眼注入（L286–290，Groq/OpenAI `response_format` 規範需求）

**綁定 PickForMe**
- **L361–382 意圖兜底**：全部解析失敗時，以中文問候語/美食關鍵字正則（`壽司|拉麵|燒肉…`）回傳 `{"intent": "chitchat"|"search", "location", "cuisine"}`。這是餐廳 bot 的領域邏輯，且**對非意圖呼叫也會觸發**（例如 `entity_resolver` 收到意圖字典——已有 `test_case_41` 防護）。
- `from src.config import settings`（L10）：直接讀全域 settings 的 `GROQ_API_KEY`、`GEMINI_API_KEY`、`LLM_PRIMARY_PROVIDER`、`GROQ_MODELS`、`GEMINI_MODEL`、`OLLAMA_*`。
- `from src.services.telemetry import telemetry`（L11）：直接依賴全域 Langfuse 單例。
- 寫死參數：`temperature=0.2`（L81）、`max_tokens` 800（預設）/1500（Gemini, L204）、timeout 30/30/90s。
- `model_used` 字串格式 `"ollama (qwen2.5:3b)"`（L232）→ 寫入 `agent_runs.model_used VARCHAR(50)`。
- L304–317 兩層 `except TypeError`：為了相容測試 monkeypatch 舊簽名的 workaround，非通用設計。
- 中文 log 訊息。

### A.3 抽出後的最小公開介面

> 依 §0.1：設定以依賴注入傳入，harness 不讀環境變數。

```python
# harness/gateway.py
class ProviderSpec(BaseModel):
    name: str                      # "groq" | "gemini" | "ollama" | ...
    base_url: str
    api_key: str | Callable[[], str]
    models: Sequence[str]
    timeout_s: float = 30.0
    max_tokens: int = 800
    health_check: Callable[[], Awaitable[bool]] | None = None   # Ollama ping

class RoutePolicy(Protocol):
    def order(self, task: str | None, preferred: str | None) -> Sequence[tuple[str, Sequence[str]]]:
        """回傳 (provider, models) 的嘗試順序；PickForMe 用它重現 groq[0]→gemini→groq[1:]→ollama。"""

@dataclass(frozen=True)
class LLMResult:
    content: str
    model: str
    total_tokens: int
    prompt_tokens: int
    completion_tokens: int
    latency_ms: float

class AllProvidersFailed(RuntimeError): errors: list[str]

class Gateway:
    def __init__(self, providers: Callable[[], Sequence[ProviderSpec]],   # callable → 每次呼叫才解析設定
                 policy: RoutePolicy,
                 tracer: "Tracer | None" = None,
                 temperature: float = 0.2,
                 http_post: Callable[..., Awaitable[httpx.Response]] | None = None) -> None: ...
    async def complete(self, messages: list[dict], *, response_format: dict | None = None,
                       task: str | None = None, preferred_provider: str | None = None) -> LLMResult: ...
    async def complete_json(self, messages: list[dict], *, schema: type[BaseModel] | None = None,
                            max_retries: int = 1, task: str | None = None,
                            preferred_provider: str | None = None) -> tuple[dict, LLMResult]:
        """解析失敗時 raise StructuredOutputError；領域兜底由呼叫端決定。"""
```

重點：
- `providers` 為 **callable**（lazy），因為既有測試是在 client 建好之後才 `patch("src.config.settings.GROQ_API_KEY", ...)`。
- `task` 參數讓「依任務選模型」從呼叫端寫死字串，升級為 policy 內的對應表（`{"intent": "gemini", "cuisine_guide": "gemini"}`），但第一版仍可只支援 `preferred_provider`，維持行為不變。
- **意圖兜底不進 harness**：`complete_json` 失敗即 raise，由 PickForMe adapter 接住並套用 L361–382 邏輯。

### A.4 PickForMe 要改的地方

1. `src/agent/llm_client.py` 改為**薄 adapter**：`class LLMClient` 內部持有 `harness.Gateway`，但**保留**既有方法名與回傳型別：`call_text → (str, str, int)`、`call_structured_json → (dict, str, int)`、`_try_groq/_try_gemini/_try_ollama/_is_ollama_online/_call_openai_compatible_api`（測試以 `patch.object` 直接替換這些私有方法），以及模組層級的 `get_active_groq_models`、`get_active_gemini_model`、`GROQ_FALLBACK_MODELS`、`GEMINI_PRIMARY_MODEL`（`scripts/check_live_models.py` 依賴）。
   - **`call_structured_json` 必須繼續經由 `self.call_text` 呼叫**：約 40 處測試直接替換 instance 上的 `call_text`／`call_structured_json`，並斷言呼叫次數與 token 加總（如 `tests/test_schemas_and_self_correction.py:88-99` 的 `call_count == 2`、`tokens == 70`；`tests/test_pipeline.py:531`）。若 harness 的 `complete_json` 自帶迴圈而不經過 adapter 的 `call_text`，這些測試全部失效。
   - `AgentEngine.call_llm_with_failover`、`disambiguate_area`（`core.py:76,122`）與兩處 `except TypeError` 相容 shim（`llm_client.py:304-317`、`stages/intent.py:234`）留在 adapter／PickForMe，不進 harness。
2. 意圖兜底（L361–382）搬到 adapter（或 `src/agent/stages/intent.py`），**不改語義**：仍然對所有 `call_structured_json` 呼叫者生效，除非另立計畫改變。
3. `pyproject.toml` / `requirements.txt` 加入 `harness @ git+https://...@vX.Y.Z`（固定 tag）。
4. 其餘呼叫者（`core.py`、`pipeline.py`、`stages/*`、`services/*`、`worker/prewarm.py`）**第一階段零改動**。

> 判斷：adapter 需保留私有方法名，代表第一版 gateway 內部結構必須能讓 adapter 覆寫「單一 provider 嘗試」這一層。這是為了測試相容而付出的設計代價；若你願意改寫測試，可簡化（見「需要你決定的問題」Q5）。

### A.5 既有測試（保證行為不變）

| 測試 | 保護的行為 |
|---|---|
| `tests/test_agent.py:90` `test_llm_client_groq_primary` | Groq 為 primary 時第一個命中 |
| `tests/test_agent.py:109` `test_llm_client_failover_gemini_to_groq` | Gemini 失敗 → Groq |
| `tests/test_agent.py:136` `test_llm_client_ollama_primary` | Ollama primary |
| `tests/test_agent.py:178` `test_call_openai_compatible_api_429_dynamic_retry` | 429 retry-after |
| `tests/test_agent.py:214` 附近 | 空內容判失敗 |
| `tests/test_real_world_regressions.py:3136` `test_case_44` | groq[0] → gemini → groq[1:] 交錯順序 |
| `tests/test_real_world_regressions.py:4178` `test_case_59` | `preferred_provider="gemini"` + 503 重試 |
| `tests/test_real_world_regressions.py:2775` `test_case_35` | 現役模型清單 + 結構化 JSON 韌性 |
| `tests/test_real_world_regressions.py:3033` `test_case_41` | entity resolver 擋下意圖兜底字典 |
| `tests/test_real_world_regressions.py:112` `test_case3` / `tests/test_pipeline.py:526` | 問候語反向兜底 |
| `tests/test_schemas_and_self_correction.py:85` | self-correction 全失敗後兜底 |
| `tests/test_langfuse_telemetry.py:169` | 成功呼叫會 `record_generation`；`:196` 斷言 generation 名稱格式 `"llm-call:{model}"` |
| `tests/test_real_world_regressions.py:2822` `test_case_35_env_driven_model_hot_swap` | **每次呼叫重讀設定**的直接守門測試 |
| `tests/test_agent.py:225` | Facade 委派 |
| `tests/test_devops.py:11` | `call_llm_with_failover` 介面 |

### A.6 抽取前要先補的測試（characterization tests）

1. **請求 body 快照**：Groq/Gemini/Ollama 各自的 `model`、`temperature=0.2`、`max_tokens`（800/1500/800）、`timeout`（30/30/90）、`response_format` 透傳、`None` content 清洗。
2. **完整 fallback 順序**（三種 primary 各一）含 Ollama 在最後、`RuntimeError` 訊息含所有錯誤。目前 `test_case_44` 只驗前段。
3. **缺 key 跳過**：`GROQ_API_KEY=""` 時不發請求。
4. **429 邊界**：`retry-after` 非數字 → 3s；小於 3 → 3s；重試後仍 429 → 失敗並 fallback。
5. **失敗路徑也記 telemetry**：`level="ERROR"`、`status_message`（L144–156）。
6. **JSON 解析**：```json fence、前後雜訊、非 dict JSON（list）、`"json"` 字眼注入只注入一次。
7. **`model_used` 字串格式**（`"ollama (<model>)"`、Groq 的 `"qwen/..."`、Gemini 的 `"gemini-..."`）。這不只寫入 DB：`src/bot/handlers.py:304` 的 `/status` 會**顯示給使用者**，`src/eval/templates/river_dashboard.html:2257` 以 `includes('qwen')`、`split(':')` 解析。pipeline 另外會寫入 gateway 不產生的值（`quick_pass_gate`、`cuisine_guide:{tier}`，`pipeline.py:290-438`），一併鎖住。
8. **Token／延遲放大與取消**：`max_retries=1` 時 `call_structured_json` 最多可能跑 4 次完整 provider 鏈（JSON 模式 → 純文字降級 → 重試），token 跨次加總、`model_used` 取最後一次。在 `disambiguate_area` 的 2 秒 `wait_for` 下會中途被取消——被取消的嘗試不會 `record_generation`，而 Ollama 的 90 秒 timeout 讓這更嚴重。需補：取消時行為、token 加總。

### A.7 風險

- **最可能壞**：fallback 順序或 provider 被跳過的條件悄悄改變（例如通用化時把 `groq[0]→gemini→groq[1:]` 簡化成「依序試完 groq 再 gemini」）。這會直接改變線上回答品質（case 59 的「烏龍麵」問題就是模型差異造成），且只有部分被測試鎖住。
- 設定讀取時機從「每次呼叫」變成「建構時」→ 多個測試的 `patch("src.config.settings...")` 失效，看起來像 bug 其實是測試沒生效。
- 意圖兜底若被留在 harness 裡，BehindTheAnswer 解析失敗時會拿到 `{"intent": "search"}`；若被移除卻沒在 adapter 補回，PickForMe 的 Stage 1 會開始 raise。
- 換 HTTP 層（例如共用 `httpx.AsyncClient` 連線池）會讓 `patch("httpx.AsyncClient.post")` 類測試失效。
- `core.py:50,62` 把私有方法轉發出去，adapter 改名即斷。

---

## B. Prompt Registry（`config/prompts/`）

### B.1 現況

| 檔案 | 行數 | 載入方式 |
|---|---|---|
| `config/prompts/agent_system.md` | 6 | `SkillLoader.load_core_persona()`（`src/agent/skill_loader.py:59-62`）；**另有兩處直接讀檔**：`src/agent/core.py:41-46`（不 strip、fallback 字串不同；結果存入 `self.system_prompt`（`core.py:29`），目前無人讀取）、`src/agent/stages/synthesis.py:59` `get_recommendation_card_prompt()`——四層 fallback：loader 核心+卡片規則 → 僅卡片規則 → 直接讀 `AGENT_SYSTEM_PROMPT_PATH` → 內嵌常數 `RECOMMENDATION_CARD_SYSTEM_PROMPT`（L35）。`src/agent/devops.py:146-150` 會 import 此函式並檢查必要錨點字串 |
| `config/prompts/intent_parser.md` | 30 | `SkillLoader.load_prompt("intent_parser", schema_prompt=...)`（`src/agent/stages/intent.py:129-133`） |
| `config/prompts/entity_verify.md` | 18 | **直接讀檔**：`src/services/entity_resolver.py:576-577` |

載入機制（`src/agent/skill_loader.py`）：
- `_read_cached(path)`（L46–57）：讀 UTF-8、strip、記憶體快取、失敗回 `None`
- `_apply_placeholders(text, placeholders)`（L64–69）：`str.replace("{key}", val)`，**不是** `str.format`，所以 prompt 內其他 `{...}`（JSON 範例）不會爆
- `load_prompt(name, fallback="", **placeholders)`（L71–77）
- 模組單例 `_default_loader`（L220）／`get_skill_loader()`（L223）；路徑以 `__file__` 往上推三層算出專案根目錄（L19–21）

沒有版本號、沒有 prompt 名稱登錄表、沒有和 Langfuse prompt 管理整合；trace 不記錄用了哪個 prompt 版本。

### B.2 通用 vs. 綁定

- **通用**：檔案式載入、快取、fail-open fallback、安全佔位符替換、`reload()`。
- **綁定**：所有 prompt 內容（日本美食特派員人格、Telegram 一鍵複製店名、Tabelog 規則）；`_PROJECT_ROOT` 以 PickForMe 目錄結構推算；三處繞過 loader 直接讀檔。

### B.3 最小公開介面

```python
# harness/prompts.py
class PromptRegistry:
    def __init__(self, root: Path) -> None: ...
    def get(self, name: str, *, fallback: str = "", **placeholders: object) -> str: ...
    def version(self, name: str) -> str:
        """內容 sha256 前 8 碼；供 tracing 記錄 prompt 版本。"""
    def reload(self) -> None: ...
```

### B.4 PickForMe 要改的地方

- `SkillLoader.__init__` 內部改持有 `PromptRegistry(prompts_dir)`；`load_prompt` / `load_core_persona` 轉呼叫。對外 API 不變。
- 三處直接讀檔（`core.py:43`、`synthesis.py:33,59-70`、`entity_resolver.py:576`）**本次不動**。它們與 loader **並不等價**（`core.py` 不 strip、各自 fallback 字串不同、`get_recommendation_card_prompt` 有四層 fallback 且被 `devops.py:146-150` 檢查），若要統一需另立計畫並補快照測試。
- prompt 檔案**留在 PickForMe**，不進 harness。

### B.5 測試

- 既有：`tests/test_skill_loader.py:67`（fail-open）、`:92`（Stage 4 / 追問使用模組化 prompt）。
- 缺：`load_prompt` 佔位符替換（含 prompt 內有 JSON `{}` 不被誤替換）、檔案不存在走 fallback、快取命中不重讀磁碟、`intent_parser` 注入 `schema_prompt` 後的完整字串快照。

### B.6 風險

- 把 `str.replace` 換成 `str.format` / Jinja → `intent_parser.md` 內的 JSON 範例大括號會爆或被吃掉。
- 路徑解析改變 → 找不到檔案 → **靜默**走 fallback（fail-open），使用者回答品質下降但測試可能仍綠。這是此元件最危險的失效模式。
- strip 行為改變（L52）→ prompt 拼接多/少換行，LLM 輸出細微變化。

---

## C. Skill / Tool Registry（`config/skills/`、`skill_loader.py`、`tools.py`）

### C.1 現況

**Skills**（`config/skills/`）
- `scenarios/`（10 檔）：`card-synthesis`、`category-drink`、`category-souvenir`、`detail-lookup`、`follow-up-comparison`、`follow-up-qa`、`nearby-pairing`、`sparse-results`、`trip-scoping`、`wide-area-nav`
- `etiquette/`（4 檔）：檔首 `<!-- triggers: 拉麵, ラーメン, ... -->`，依關鍵字子字串比對注入（平常 0 token）

**`src/agent/skill_loader.py`**
| 符號 | 行號 | 性質 |
|---|---|---|
| `load_scenario(name, fallback, **placeholders)` | 79–85 | 通用 |
| `_build_etiquette_index()` / `_TRIGGER_COMMENT_RE` | 23, 87–107 | 通用（trigger 註解 → 倒排索引） |
| `match_etiquette_skills(cuisine, location_name, user_query, max_skills=2)` | 109–129 | 機制通用；參數名綁餐廳 |
| `build_synthesis_system_prompt(...)` | 131–198 | **PickForMe 專屬**（drink/souvenir 分類、`store_count < 3`、寫死的中文步行導航指令 L180–184） |
| `build_follow_up_system_prompt(is_comparison)` | 200–217 | **PickForMe 專屬**（中文 fallback 人格） |

呼叫者：`src/agent/stages/intent.py:21,131,460,638,689-690,737,777`、`src/agent/stages/synthesis.py:17,61-63,525`。

**`src/agent/tools.py`**
- `TOOL_SCHEMAS`（L15–83）：`geocode_location`、`search_nearby`、`get_tabelog_info` 三個 OpenAI function schema
- `AgentToolExecutor`（L86–271）：建構時直接 new `GooglePlacesClient`、`TabelogScraper`、`EntityResolver`、`RestaurantRepository`；`execute_tool` 以 if/elif 分派（L99–113）

**重要發現**：`execute_tool` 與 `TOOL_SCHEMAS` 在 `src/` 與 `scripts/` 內**沒有任何生產呼叫者**（只有 `tests/test_agent.py:7-80`、`tests/test_schemas_and_self_correction.py:103`）。`AgentToolExecutor` 目前只被當作「依賴容器」使用：`src/agent/core.py:25,34-37` 從它取出 `places_client` 等物件交給 FSM；`src/services/entity_resolver.py:384-388` 建它是為了建 `AgentEngine`。FSM 的實際「工具路由」是 `src/agent/stages/intent.py:695-780` 用 `call_structured_json` 回傳 `FollowUpDecision(action=answer|detail_lookup|nearby_pairing)` 後以 if/else 分派——沒有經過 tool registry。

### C.2 通用 vs. 綁定

- **通用**：Markdown skill 檔 + `<!-- triggers -->` 註解索引 + 上限 N 份 + 快取 + fail-open。這個模式在 BehindTheAnswer 也成立（例如依「學區、捷運、實價登錄」關鍵字注入說明片段）。
- **綁定**：所有 skill 內容、兩個 `build_*_system_prompt` 組裝器、`tools.py` 全部（Google Places、Tabelog、餐廳 repository）。
- **符合 AGENTS.md 的 Anti-Hardcoded Mapping 鐵則**：trigger 是寫在各 skill 檔頭、啟動時動態建倒排索引，不是程式內字典——抽出時要保持這個形式。

### C.3 最小公開介面

```python
# harness/skills.py
@dataclass(frozen=True)
class Skill:
    name: str
    body: str
    triggers: tuple[str, ...]

class SkillRegistry:
    def __init__(self, root: Path, *, trigger_pattern: re.Pattern[str] = DEFAULT_TRIGGER_RE) -> None: ...
    def get(self, group: str, name: str, *, fallback: str = "", **placeholders: object) -> str: ...
    def match(self, group: str, haystack: str, *, limit: int = 2) -> list[Skill]: ...
    def reload(self) -> None: ...
```

**不提供** tool registry。理由見「不該抽的東西」。

### C.4 PickForMe 要改的地方

- `SkillLoader` 內部改委派 `SkillRegistry`：`load_scenario(name)` → `registry.get("scenarios", name)`；`match_etiquette_skills(cuisine, location_name, user_query)` → 自行拼 haystack 後 `registry.match("etiquette", haystack)`，回傳 `[s.body for s in ...]`。
- `build_synthesis_system_prompt`、`build_follow_up_system_prompt`、`get_skill_loader()` 留在 PickForMe，簽名不變。
- `tools.py` 不動。

### C.5 測試

- 既有：`tests/test_skill_loader.py:12`（場景組裝 + token 隔離）、`:45`（etiquette 匹配與上限）、`:67`、`:92`；`tests/test_real_world_regressions.py` 有 2 處引用。
- 缺：比對大小寫（trigger 與 haystack 都 `.lower()`）、日文 trigger（`ラーメン`）子字串比對、檔案排序決定命中優先序（`sorted(glob)` L94）、無 trigger 註解的檔案被略過、`build_synthesis_system_prompt` 在各 `resolved_category × store_count × is_wide_area` 組合下的完整輸出快照。

### C.6 風險

- **匹配順序**改變（例如改用 dict 或非排序 glob）→ 同時命中 >2 份時注入不同攻略，卡片內容改變；目前無測試鎖排序。
- 比對從「子字串」改成「斷詞/整詞」→ 中日文關鍵字大量失配（中文沒有空白）。
- 把 `build_*` 組裝器硬塞進 harness → harness 被餐廳邏輯污染，BehindTheAnswer 用不到。

---

## D. Eval Harness（`src/eval/`、`scripts/run_eval.py`）

### D.1 現況

| 符號 | 位置 | 性質 |
|---|---|---|
| `CaseEvalResult` | `src/eval/evaluator.py:20-32` | 欄位寫死 `tier1_pass..tier4_pass` |
| `EvalSummary` | `src/eval/evaluator.py:35-45` | 欄位寫死 `tier1_intent_accuracy`、`tier2_entity_f1` 等 + p50/p90 延遲 |
| `EvaluationEngine.__init__` | `:51-71` | 直接 new `FoodRecommendationFSM()`、`EntityResolver()`；fixture/cassette 路徑寫死 `tests/fixtures/` |
| `evaluate_tier1_intent` | `:79-158` | 離線模式 monkeypatch `fsm.llm_client/places_client/session_repo`，回放 `eval_llm_cassettes.json` |
| `evaluate_tier2_entity_resolver` | `:160-193` | Google ↔ Tabelog 比對 |
| `evaluate_tier3_guardrail` | `:195-270` | 卡片 `validate_card_tiered`、評分清洗 |
| `run_evaluation(limit)` | `:272-350` | 迴圈、T4 = T1∧T2∧T3、門檻 `T1≥0.90, T2≥0.90, T3≥0.95`（約 L337） |
| `STEP_TOOL_LABELS` / `HARNESS_ARCHITECTURE_BADGES` | `src/eval/reporter.py:34-68` | PickForMe 步驟名與徽章 |
| `generate_markdown_report` / `generate_html_dashboard` | `src/eval/reporter.py:76, 124` | HTML 以字串 replace 改寫 `templates/river_dashboard.html` 中的 PickForMe 標題 |
| `scripts/run_eval.py:20-171` | CLI：`--live/--limit/--output-html/--output-md/--dry-run`；從 Neon（`scripts.analyze_traces.fetch_live_data_from_db`）或 DuckDB 冷層 Parquet（`data/cold_archive/**/agent_runs_*.parquet`）讀真實 trace；回傳 exit code 作 CI gate |

呼叫者：`scripts/run_eval.py`、Git pre-push hook（`--dry-run`）、GitHub Actions `pages` job（main）、`tests/test_eval.py`、`tests/test_observability_sync.py`。

### D.2 通用 vs. 綁定

- **通用**：「載入案例 → 逐案跑多個 scorer → 匯總通過率 + 延遲百分位 → 門檻判定 → exit code」這個骨架；cassette 回放的**概念**；Markdown 報表的表格骨架。
- **綁定**：四個 Tier 的定義與實作、FSM/EntityResolver 建構、fixture 路徑、門檻數值、儀表板模板與徽章、Neon/DuckDB 讀取 SQL（綁 `agent_runs`/`agent_steps` schema）、cassette 以 `MagicMock` 注入 FSM 私有屬性。
- 抽出比例最低的元件。

### D.3 最小公開介面

```python
# harness/eval.py
class Scorer(Protocol):
    name: str
    async def __call__(self, case: dict[str, Any]) -> tuple[bool, dict[str, Any]]: ...

@dataclass
class CaseResult:
    case_id: str
    passed: dict[str, bool]          # scorer name → pass
    details: dict[str, dict[str, Any]]
    latency_ms: int

@dataclass
class EvalReport:
    total: int
    pass_rate: dict[str, float]
    latency_avg_ms: float
    latency_p50_ms: float
    latency_p90_ms: float
    gate_passed: bool
    cases: list[CaseResult]

async def run_eval(cases: Sequence[dict[str, Any]], scorers: Sequence[Scorer],
                   thresholds: Mapping[str, float], *, limit: int | None = None) -> EvalReport: ...

def render_markdown(report: EvalReport, *, title: str) -> str: ...
```

Cassette：harness 只提供 `ReplayGateway`（實作與 `Gateway` 相同介面、從 JSON 依 case id 回放），而不是 monkeypatch。

### D.4 PickForMe 要改的地方

- `EvaluationEngine` 的三個 `evaluate_tier*` 包裝成 `Scorer`；`run_evaluation` 改呼叫 `harness.run_eval`，再把 `EvalReport` **轉回** `EvalSummary`（保持 `reporter.py`、`run_eval.py`、儀表板、`docs/eval_report.md` 格式不變）。
- T4（= T1∧T2∧T3）是衍生指標，不是 scorer，要在轉換時計算。
- `reporter.py`、模板、`run_eval.py` 的 trace 讀取全部留在 PickForMe。
- 依 AGENTS.md「Pages Sync」：若 reporter 輸出有任何變化，需重新生成 `public/index.html` 並用 Playwright 驗收。本計畫目標是**零變化**，所以應以 diff 證明 HTML 位元組相同。

### D.5 測試

- 既有：`tests/test_eval.py:9`（離線 gatekeeper 通過）、`:24`、`:66`（模板解耦）；`tests/test_observability_sync.py:14,128,188,292,361`（HTML 渲染、JS 語法、trace→river adapter）。
- 缺：
  1. **黃金輸出比對**：目前 `run_eval.py --dry-run` 的 `EvalSummary` 各數值與每案 pass/fail 存成快照，抽取後逐欄比對。
  2. 門檻邊界（剛好 0.90 / 0.95）。
  3. 百分位計算方式（目前實作的 p50/p90 演算法要鎖住，換成 `statistics.quantiles` 數值會變）。
  4. `limit` 行為。

### D.6 風險

- 百分位或四捨五入（`round(..., 4)`）實作改變 → 儀表板數字變了，CI gate 判定可能翻轉。
- 離線回放改為 `ReplayGateway` 後，Tier 1 可能走到不同的 code path（目前 MagicMock 回傳的是 `IntentOutput` 物件而非 dict，真實 client 回傳 dict）——這是既有的不一致，抽取時很容易「順手修好」而改變 eval 結果。
- 這是 CI 守門員；任何回歸會直接擋住 push。

---

## E. Tracing 與成本、延遲記錄

### E.1 現況

**E.1a Langfuse facade — `src/services/telemetry.py`（247 行）**

| 符號 | 行號 | 說明 |
|---|---|---|
| `NoOpSpan` | 11–42 | Null object（同步/非同步 context manager） |
| `TelemetryManager._get_client()` | 58–86 | lazy 建 `Langfuse(...)`；`settings.is_langfuse_enabled()`（`src/config.py:45-47`：有 key 且 `ENVIRONMENT != "test"`）；失敗降級 |
| `start_trace(name, session_id, user_id, input_data, tags, metadata)` | 88–123 | `propagate_attributes(...).__enter__()`；預設 tags `["fsm", ENVIRONMENT]`；`as_type="chain"` |
| `start_span(name, input_data, metadata)` | 125–146 | `as_type="span"` |
| `end_span(span, output_data, status_message, level)` | 148–172 | |
| `end_trace(trace, output_data)` | 174–188 | |
| `record_generation(name, model, prompt, completion, model_parameters, usage, level, status_message, latency_ms)` | 190–235 | `as_type="generation"`，`usage_details={input,output,total}`，延遲放 metadata |
| `flush()` | 237–243 | |
| `telemetry = TelemetryManager()` | 247 | 全域單例 |

呼叫者：`src/agent/llm_client.py:124,144`（每次 LLM 呼叫）、`src/agent/pipeline.py:269-613`（每輪 trace + 每個 stage span：`classify-intent`、`handle-chitchat`、`answer-followup`、S2/S3/S4）、`src/main.py:49`（shutdown flush）。

**E.1b DB step trace — `src/agent/trace.py`（77 行）**

| 符號 | 行號 | 說明 |
|---|---|---|
| `AgentTraceLogger.__init__(trace_repo=None)` | 12–16 | 預設 new `TraceRepository()`（Neon） |
| `start_run(chat_id, user_query) -> UUID` | 18–27 | 寫 `agent_runs` |
| `log_step(action_type, tool_name, tool_input, tool_output, latency_ms, error_message)` | 29–55 | 寫 `agent_steps`，`step_number` 自增 |
| `finish_run(status, model_used, total_tokens)` | 57–77 | 計算總延遲 |

Schema：`src/db/schema.sql:56-79`（`agent_runs.chat_id BIGINT` = Telegram chat id；`model_used VARCHAR(50)`；`tool_name VARCHAR(50)`）。Repository：`src/db/repositories/trace.py:12,26,49`。

呼叫者：`src/agent/pipeline.py:95,268,288-611`、`src/agent/stages/intent.py:204,217,239,671,852,862`、`src/agent/stages/places_search.py:527`、`src/agent/stages/enrichment/orchestrator.py:178`、`src/agent/stages/synthesis.py:569,595,614`。下游消費者：`scripts/analyze_traces.py`、`scripts/archive_to_cold.py`（冷層 Parquet）、`scripts/run_eval.py`、`src/eval/reporter.py` 儀表板、`docs/SOP_ROOT_CAUSE_DEBUGGING.md` 的 pickforme-ops MCP 排查流程。

**成本**：無。只記 token（Langfuse `usage_details`、`agent_runs.total_tokens`）與延遲（Langfuse metadata `latency_ms`、`agent_runs.latency_ms`、`agent_steps.latency_ms`）。

### E.2 通用 vs. 綁定

- **測試環境零網路保證比預期弱（既有問題，需先驗證）**：`src/config.py:57` 在 import 時建立 `settings = Settings()`，而 `tests/conftest.py:7` 只在之後 `monkeypatch.setenv("ENVIRONMENT", "test")`，不會重建 settings。本機實測 `python -c "from src.config import settings; print(settings.ENVIRONMENT, settings.is_langfuse_enabled())"` 輸出 `development True`（`.env` 設有 `ENVIRONMENT=development` 與 Langfuse key）。因此**本機跑 pytest 時，使用全域 `telemetry` 的測試很可能已經送資料到 Langfuse**，違反 AGENTS.md 的 0ms 離線原則。抽取時 `LangfuseTracer` 必須沿用「讀 `settings`」而非改讀 `os.environ`，否則測試與正式環境行為分歧；修正本身另立計畫。
- **初始化時機**：`TelemetryManager` 每次呼叫都重查 `is_langfuse_enabled()`，但 client 只建一次（`_initialized`，L61–80）。`LangfuseTracer(config=Callable)` 必須保留「每次檢查、一次建構」的分離。
- `from langfuse import ...` 寫在函式內（L64、L103），`tests/test_langfuse_telemetry.py:70` 才能 `patch("langfuse.propagate_attributes")`；harness 必須維持 lazy import。
- **E.1a 幾乎全通用**。綁定點只有：`from src.config import settings`（keys、host、environment、`is_langfuse_enabled`）、預設 tag `"fsm"`。fail-open、NoOp、測試環境零網路，都是兩個專案都要的性質。
- **E.1b 機制通用（run/step 記錄、fail-open、step 自增、總延遲），儲存綁定**：`TraceRepository` = Neon；`chat_id: int` = Telegram；欄位長度限制 = PickForMe schema。
- 既有缺陷（**不在本次修**，只記錄）：`start_trace` 呼叫 `propagate_attributes(...).__enter__()` 卻從不 `__exit__`（`telemetry.py:106-112`），在長壽命 process 中 context 是否累積洩漏需要確認。抽出時若「順手修正」，Langfuse 上 trace 的 session/user 歸屬可能改變。

### E.3 最小公開介面

> 依 §0.1：`LangfuseTracer` 的 key／host／environment 由應用程式傳入，harness 不讀環境變數。

```python
# harness/tracing.py
class Span(Protocol):
    def update(self, **kw: Any) -> Any: ...
    def end(self, **kw: Any) -> Any: ...

class Tracer(Protocol):
    def start_trace(self, name: str, *, session_id: str | None = None, user_id: str | None = None,
                    input_data: Any = None, tags: list[str] | None = None,
                    metadata: dict[str, Any] | None = None) -> Span: ...
    def start_span(self, name: str, *, input_data: Any = None, metadata: dict[str, Any] | None = None) -> Span: ...
    def end_span(self, span: Span, *, output_data: Any = None, status_message: str | None = None,
                 level: str | None = None) -> None: ...
    def end_trace(self, trace: Span, *, output_data: Any = None) -> None: ...
    def record_generation(self, name: str, model: str, prompt: Any, completion: Any, *,
                          model_parameters: dict[str, Any] | None = None, usage: dict[str, int] | None = None,
                          level: str = "DEFAULT", status_message: str | None = None,
                          latency_ms: float | None = None) -> None: ...
    def flush(self) -> None: ...

class NoOpTracer(Tracer): ...
class LangfuseTracer(Tracer):
    def __init__(self, config: Callable[[], LangfuseConfig | None], default_tags: Sequence[str] = ()) -> None: ...
    # config 回傳 None = 停用；callable 以保持 lazy 讀取

# harness/steps.py
class StepSink(Protocol):
    async def create_run(self, session_key: str | None, user_query: str) -> str | None: ...
    async def record_step(self, run_id: str, step_number: int, **fields: Any) -> None: ...
    async def finish_run(self, run_id: str, *, status: str, model_used: str | None,
                         total_tokens: int | None, latency_ms: int) -> None: ...

class StepRecorder:
    def __init__(self, sink: StepSink) -> None: ...
    async def start_run(self, session_key: str | None, user_query: str) -> str | None: ...
    async def log_step(self, action_type: str, **fields: Any) -> None: ...
    async def finish_run(self, status: str = "completed", model_used: str | None = None,
                         total_tokens: int | None = None) -> None: ...
```

（成本：介面上可預留 `usage` 外加選填 `cost_usd`，但第一版不計算——見 Q7。）

### E.4 PickForMe 要改的地方

1. `src/services/telemetry.py` 保留為 adapter：`telemetry = LangfuseTracer(config=lambda: _from_settings(settings), default_tags=["fsm"])`，**模組內仍需有名為 `settings` 的全域**，因為 `tests/test_langfuse_telemetry.py:18,69,154` 以 `patch("src.services.telemetry.settings", ...)` 替換它。`NoOpSpan` 名稱也要 re-export（測試與 `end_span` 用 `isinstance` 判斷）。
2. `src/agent/trace.py`：`AgentTraceLogger` 改為 `StepRecorder` 子類或包裝，PickForMe 提供 `NeonStepSink(TraceRepository)`；`chat_id: int` 在 adapter 轉 `str`、寫入時轉回 `int`；`run_id` 型別維持 `UUID`。對外方法簽名不變（測試以 `AsyncMock(spec=AgentTraceLogger)` 依賴方法名）。
3. `pipeline.py`、`stages/*`、`main.py` 零改動。

### E.5 測試

- 既有：`tests/test_langfuse_telemetry.py:8`（test 環境停用）、`:40`（mock client 呼叫參數）、`:140`（fail-open）、`:169`（LLM 呼叫會記 generation）；`tests/test_real_world_regressions.py`（22 處引用 telemetry/trace）；`tests/test_observability_sync.py:361`（Stage 3 trace 欄位）。
- 缺：
  1. **`AgentTraceLogger` 沒有任何直接單元測試**（只被 `AsyncMock(spec=...)` 模擬）。需先補：repo 失敗時 fail-open、`run_id=None` 時 `log_step` 不寫、`step_number` 自增且 `start_run` 歸零、`finish_run` 延遲計算。
  2. `start_trace` 的預設 tags 與 `propagate_attributes` 參數快照。
  3. `end_span` 只在有值時才帶 `output/status_message/level`。
  4. `flush` 例外被吞。
  5. pipeline 一輪完整請求後的 step 序列（`action_type` / `tool_name` 順序）快照——儀表板與 SOP 排查都依賴它。

### E.6 風險

- **最可能壞**：`agent_steps` 的 `action_type`/`tool_name` 字串或順序改變 → 儀表板 `STEP_TOOL_LABELS` 對不上、`analyze_traces.py` 與 pickforme-ops 排查流程失準。使用者不會直接看到，但你的除錯能力會退化，且測試覆蓋不足。
- 設定由「lazy 讀 settings」變成建構時讀 → 測試環境可能真的連 Langfuse（違反 0ms 離線原則），或正式環境反過來被停用。
- Langfuse SDK 版本：`requirements.txt:21` 寫 `langfuse>=2.0.0`，但程式用的是 5.x API（`start_observation`、`propagate_attributes`）。harness 必須釘住相同 major，否則兩個專案裝到不同版本會靜默降級成 NoOp。
- 雙管線若被「合併成一條」→ 行為改變；本次不合併。
- **LangGraph 併發**：`propagate_attributes(...).__enter__()` 從不 exit，在 BehindTheAnswer 的非同步 graph 併發執行下 trace 歸屬可能錯亂；harness 版本應以 contextvar 傳遞 trace context，但這等於改變 PickForMe 的行為，需另立計畫。

---

## E.7 跨元件的建置與型別風險

- **git 依賴目前裝不起來**：`Dockerfile:1,10-12` 用 `python:3.11-slim`（`.gitlab-ci.yml:11` 亦同，GitLab 已停用、檔案已移除），未安裝 git（Dockerfile 只裝 curl）。`pip install git+https://...` 會失敗。可選：映像加裝 git，或改裝 tag 的 wheel/tarball URL（`https://.../archive/vX.Y.Z.tar.gz` 不需要 git）。私有 repo 另需在 Cloud Build／GitLab CI 注入 token。
- **依賴宣告分散**：CI 先 `pip install -r requirements.txt` 再 `pip install -e .`；`pyproject.toml` 缺多數依賴（含 langfuse）。harness 依賴要寫進 `requirements.txt`，並在 pyproject 同步。
- **mypy 邊界失效**：`pyproject.toml` 設 `ignore_missing_imports = true`。harness 若未附 `py.typed`，PickForMe 端所有 harness 型別都被當成 `Any`，CI 型別檢查在邊界上靜默失效。harness 必須附 `py.typed`，並在自己的 repo 跑 mypy。

---

## F. 建議抽取順序

| 順位 | 項目 | 理由 |
|---|---|---|
| **0** | 補 characterization tests（A.6、B.5、C.5、D.5、E.5 的「缺」） | 在 PickForMe 內完成、零行為變更，是之後每一步的安全網。依 AGENTS.md，這些測試本身也要能 0ms 離線跑。 |
| **1** | Tracing（`Tracer` 協定 + `NoOpTracer` + `LangfuseTracer`） | 依賴最少（只有 settings）、通用度最高；且 **gateway 依賴它**（`llm_client.py:11,124,144`）——先抽 gateway 就得在 harness 裡反向 import PickForMe 或臨時再造一個 tracer。`StepRecorder` 協定可同批，但 Neon sink 留在 PickForMe。 |
| **2** | Model gateway | 依賴 tracing 協定；兩個專案都會用（BehindTheAnswer 也要 Gemini → 免費備援的 fallback 與 429 退避）。意圖兜底留在 PickForMe adapter。 |
| **3** | Prompt registry + Skill registry（合併一批，**以 Q6 為前提**） | 程式碼小、風險低。但若 BehindTheAnswer 不會用，就只有一個使用者，證明不了「共用」——此時不抽。 |
| **4** | Eval runner（`run_eval` + `Scorer` + `ReplayGateway`） | 通用部分最少、改動會碰 CI gate；等前面穩定後做。`ReplayGateway` 依賴 gateway 介面定案。 |

你的直覺（先 gateway + tracing）是對的；唯一調整是 **tracing 要比 gateway 早一步，或同一個 PR**，因為 gateway 的 `record_generation` 需要 `Tracer` 協定先存在。

每一步的完成條件：
- PickForMe 全套 `ruff format && ruff check && mypy src/ && pytest` 綠燈；
- `python scripts/run_eval.py --dry-run` 數值與第 0 步快照完全相同；
- 生產環境一輪真實對話在 Langfuse 與 `agent_steps` 的紀錄與抽取前結構一致（人工比對一筆）。

---

## G. 不該抽的東西（留在 PickForMe）

| 項目 | 位置 | 理由 |
|---|---|---|
| 意圖兜底（問候語/美食正則 → `chitchat`/`search`） | `llm_client.py:361-382` | 餐廳 bot 領域規則 |
| `except TypeError` 測試相容 shim、`AgentEngine` 轉發方法 | `llm_client.py:304-317`、`stages/intent.py:234`、`core.py:48-125` | 只為 PickForMe 測試與舊入口存在，留在 adapter |
| `tools.py` 全部（`TOOL_SCHEMAS`、`AgentToolExecutor`） | `src/agent/tools.py` | 工具全為 Google Places / Tabelog / 餐廳 repo；且生產路徑實際上沒有呼叫 `execute_tool`，抽一個「沒人用的 registry」無法證明共用價值。BehindTheAnswer 用 LangGraph，工具註冊應該走 LangGraph 自己的機制。 |
| `build_synthesis_system_prompt`、`build_follow_up_system_prompt` | `skill_loader.py:131-217` | 推薦卡片/追問組裝規則 |
| 所有 prompt 與 skill **內容** | `config/prompts/`、`config/skills/` | 領域內容 |
| `QuickPassGate`、FSM pipeline 與四個 stage、validator、category guard | `src/agent/gate.py`、`pipeline.py`、`stages/`、`validator.py` | 雖然「確定性 harness」概念可共用，但實作全綁餐廳流程 |
| 四個 Eval Tier、儀表板模板、`STEP_TOOL_LABELS`、`run_eval.py` CLI 與 trace 讀取 SQL | `src/eval/`、`scripts/run_eval.py` | 全綁 PickForMe |
| `TraceRepository`、`agent_runs`/`agent_steps` schema、冷層歸檔 | `src/db/`、`scripts/archive_to_cold.py`、`scripts/analyze_traces.py` | 綁 Neon schema；BehindTheAnswer 零成本未必有 Postgres |
| `scripts/check_live_models.py` | | 可等 gateway 穩定後再考慮 |

---

## H. 決策紀錄（原「需要你決定的問題」）

> 2026-12-16：使用者在 BehindTheAnswer session 確認後，由該 session 轉達。

### 已決定

| # | 問題 | 決定 | 理由／備註 |
|---|---|---|---|
| Q1 | 套件 repo 位置 | **GitHub、公開 repo**（名稱另定） | 公開 repo 在 CI 與 Cloud Run 安裝時免 token，零設定、零成本。 |
| Q2 | 發佈方式 | **Git tag 發佈**，不上 PyPI | 零成本、不需 PyPI 帳號；以 tag 固定版本。 |
| Q12 | git 依賴安裝方式 | **PickForMe 以 tag tarball URL 安裝**（`https://github.com/<owner>/<repo>/archive/vX.Y.Z.tar.gz`） | Tarball 透過 HTTPS 下載，`python:3.11-slim` 映像不需另裝 git（解除 E.7 阻礙）。 |
| Q5 | adapter 保留私有方法名 vs. 改寫測試 | **先保留** `_try_groq`／`_try_gemini`／`_try_ollama`／`_is_ollama_online`／`_call_openai_compatible_api` | 第 0 步與抽取期間不改既有測試，讓既有測試成為行為不變的證據；抽取穩定後再另行整理測試。 |
| Q8 | langfuse 版本宣告不一致 | **先在 PickForMe 釘到實際使用的版本**，`requirements.txt` 與 `pyproject.toml` 同步 | 獨立小修正，與 Q11 同一份修正計畫；harness 之後沿用相同 major。 |
| Q11 | 測試可能送資料到 Langfuse | **抽取前先修**：另開修正計畫，依 AGENTS.md 補回歸測試 | 違反 0ms 離線原則；也是 `LangfuseTracer` 抽取前必須先穩定的行為。 |
| Q9 | `propagate_attributes(...).__enter__()` 從不 exit | **修正**：telemetry 改以 context manager 管理每個請求的 trace context（propagate 與 trace span 同一個 `with` 進出，trace 設為 current span）。獨立計畫。 | 時機：**C1 之後、抽 tracing 之前**——讓 harness 的 `Tracer` 建立在修好的語義上，避免抽出有缺陷的版本再改一次；BehindTheAnswer 第 3 期（LangGraph 併發、CallbackHandler 巢狀）的前提。依 langfuse 5.2 原始碼（`_client/propagation.py:462-468`），attach 到 OTel contextvar 後只有 exit 才 detach：同一 asyncio task 連跑多輪（prewarm worker、eval）時，值為 None 的屬性會被過濾而沿用上一輪的 session/user。另 `start_observation` 不設 current span（`_client/client.py:889`），各 stage span／generation 很可能各自是 root trace——C1 以 OTel 記憶體 exporter 先記錄現況。使用者可見影響：Telegram 回覆、`/status`、儀表板（讀 Neon）皆無；僅 Langfuse UI 的 trace 結構改變。 |
| Q10 | 意圖兜底作用範圍 | **修正**：兜底只在 Stage 1 生效；其他結構化呼叫解析失敗時拋例外。獨立計畫。 | 時機：**C2 之後，與抽 gateway 同步或緊接其前**——原本抽取就要把兜底移出 gateway，改移到 Stage 1 呼叫端是同一個動作。非 Stage 1 呼叫者皆已能處理失敗：`entity_resolver`（L608-624，兩種情況都回 None）、`cuisine_guide`（L455/534，外層 except L491/569）、`disambiguate_area`（`core.py:121-140`，僅 `area` 是否 strip 的差異）、追問路由（`intent.py:708-731`，皆退回 `answer`）→ 使用者可見行為幾乎不變。需改 3 個既有測試（`test_real_world_regressions.py:112`、`test_pipeline.py:526`、`test_schemas_and_self_correction.py:85`），**在 Q10 那一步改**，第 0 步仍不改既有測試（Q5）。 |

**整體執行順序（2026-12-16 定案）**：Q11+Q8 → C1（tracing characterization）→ Q9 → 抽 tracing → C2（gateway characterization）→ Q10 → 抽 gateway → C3、C4 → 其餘依 §F。

### 延後

| # | 問題 | 狀態 | 理由／初步方向（**非定案，現在不實作**） |
|---|---|---|---|
| Q3 | BehindTheAnswer 是否使用 gateway | 延後至 BehindTheAnswer 第 3 期（LangGraph agent） | 初步方向：gateway 補 tool calling 與串流，並提供 LangChain chat model 轉接層。 |
| Q4 | BehindTheAnswer 的 trace 儲存 | 同上 | 初步方向：`Tracer` 提供 LangChain callback handler。 |
| Q6 | Prompt/Skill registry 對 BehindTheAnswer 是否有用 | 同上 | 初步方向：BehindTheAnswer 的 prompt 也用同一套 registry（若確定，F 表第 3 順位成立）。 |
| Q7 | 成本記錄程度 | 同上 | 初步方向：加價目表計算 `cost_usd`。 |

### 後續待辦（本步驟不處理）

1. **兩條 tracing 管線的關聯**：Langfuse（`telemetry`）與 Neon `agent_runs`／`agent_steps`（`AgentTraceLogger`）目前互不相通。harness 的 `Tracer`／`StepRecorder` 設計要說明兩者關係，至少能用同一個 run/trace id 對應起來（例如把 `run_id` 寫入 Langfuse trace metadata，或反過來把 trace id 存進 `agent_runs`）。
2. **成本記錄**：目前完全沒有，只有 token 數。與 Q7 一起處理。
3. **測試環境外部設定外洩**：已調查（2026-12-16），確認本機測試會連到**正式 Neon 資料庫並寫入**，也會呼叫真實外部 API。詳見 `2026-12-16-test-isolation-langfuse-pin-and-characterization-plan.md` A.5。待使用者決定修正計畫與時機（建議在 Q8 之前、最遲在 C1 之前）。

---

## H.1 接續（2026-12-16 收工時記錄；新 session 從這裡開始）

**目前狀態**：Q11、Q13 第 1 步、GitLab 移除已完成並 push；正式 Neon 的測試假資料已清除（見 `2026-12-16-q13-test-external-config-isolation-plan.md` §5.1）。

**下一步順序**
1. ~~Q13 第 2、3 步~~：已完成（2026-12-17），見 Q13 計畫 §3.1、§4。
2. ~~儀表板短期修正~~：已完成（2026-12-17）。原規劃：CI 那行改為 GitHub Actions status badge（`ci.yml/badge.svg`，連到 Actions 頁面）；頂部 3 張監控卡保留版面、明確標成「示意數據」，不再宣稱是即時數字。依 AGENTS.md 重新產生 `public/index.html` 並以 Playwright 驗收。
2.5 ~~Pages 部署穩定化~~：已完成（2026-12-17），見 `2026-12-17-pages-deploy-hardening-plan.md`；PR eval gate 計畫改 `ci.yml` 時需保留其 build／deploy 拆分與重試。
3. 兩份計畫（依 AGENTS.md 交 subagent 審查）：
   - **儀表板真實資料**：命中率（`agent_steps`）、token（`agent_runs.total_tokens`）、DB 容量（`pg_database_size`）、快取新鮮度（`tabelog_cache.updated_at`）改為真實資料；沒有資料來源的（今日呼叫次數、Groq 即時 OTPM）拿掉；PR 上不連 DB，顯示「無資料」。
   - **PR eval gate**：讓 PR／非 main 分支也跑 4-Tier 門檻，且不可連外部服務或正式 DB（Q13 守門要涵蓋）。須納入：pre-push hook 的 eval 目前唯讀連正式 Neon（`scripts/run_eval.py:78`），正式 DB 連不上就無法 push；hook 與 PR gate 都改用固定測試資料。
4. Q8（langfuse `>=5.2.0,<6`＋SDK 合約測試）。
5. C1（tracing characterization），之後依 §H 的整體順序。

**其他已決定、尚未排程**：Cloud Run 部署維持手動（`scripts/deploy_cloud_run.sh`），之後另開計畫改用 Workload Identity Federation、不存金鑰檔；覆蓋率與 JUnit 報告先不補。

## I. 審查紀錄

**2026-12-16 — Independent Research Subagent 審查**（唯讀，依 AGENTS.md Plan & Subagent Review Mandate）

確認正確：多數行號、`call_text` fallback 順序、eval 門檻（`evaluator.py:337`）與 p50/p90 演算法（L333–334）、telemetry 行號、`propagate_attributes` 未 exit、`langfuse>=2.0.0` 與實裝 5.2.0 不符、`execute_tool`／`TOOL_SCHEMAS` 無生產呼叫者、`AgentTraceLogger` 無直接單元測試。

已採納並修訂：
| # | 類型 | 內容 | 修訂位置 |
|---|---|---|---|
| 1 | ERROR | `get_skill_loader` 行號；`core.py` 直接讀檔並非與 loader 等價 | B.1、B.4 |
| 2 | ERROR | `core.py:76,122` 並非一般呼叫者，而是 `call_llm_with_failover` 與 2s `wait_for` 的 `disambiguate_area` | A.1 |
| 3 | GAP | 第二公開入口 `call_llm_with_failover`（devops、bridge server、entity_resolver legacy） | A.1、A.4 |
| 4 | GAP | `get_recommendation_card_prompt` 四層 fallback 與 devops 錨點檢查 | B.1 |
| 5 | GAP | adapter 必須保留 `call_structured_json → self.call_text` 接縫 | A.4 |
| 6 | GAP | 漏列測試：`test_case_35_env_driven_model_hot_swap`、`test_agent.py:225`、`test_devops.py:11`、telemetry lazy import 與名稱格式 | A.5、E.2 |
| 7 | GAP | 結構化呼叫的 token／延遲放大與取消 | A.6 #8 |
| 8 | GAP | `model_used` 會顯示給使用者（`/status`）並被儀表板解析 | A.6 #7 |
| 9 | GAP | 測試環境實際未停用 Langfuse（主 session 已實測 `development True`） | E.2、Q11 |
| 10 | GAP | telemetry「每次檢查、一次建構」 | E.2 |
| 11 | GAP | slim 映像無 git、依賴宣告分散 | E.7、Q12 |
| 12 | GAP | mypy `ignore_missing_imports` 讓邊界型別失效，需 `py.typed` | E.7 |
| 13 | SUGGESTION | prompt/skill 抽取以 Q6 為前提；shim 列入不抽清單 | F、G |
| 14 | SUGGESTION | LangGraph 消費端需求（streaming/tool calling、CallbackHandler、contextvar） | E.6、Q3、Q4 |

審查結論：盤點內容大致正確，抽取順序合理；上述缺口補齊後可進入第 0 步（補 characterization tests）。
