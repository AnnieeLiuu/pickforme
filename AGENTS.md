# 🍱 PickForMe Project Guide for AI Coding Agents (AGENTS.md)

Welcome to **PickForMe** — a high-performance Japan Food AI Agent system built with FastAPI, Neon Cloud Postgres, Google Places API (New), Tabelog Scraper & Entity Resolver, and a Telegram Bot interface.

---

## 🚀 Key Architecture & Project Layout

- **Core Entry & Bot**: `src/main.py` (FastAPI Webhook), `src/bot/handlers.py` (Telegram handler), `src/agent/core.py` (Facade).
- **FSM Pipeline**: `src/agent/pipeline.py` & `src/agent/stages/` (Deterministic 4-Stage FSM: intent, places_search, enrichment, synthesis).
- **Multi-Provider LLM**: `src/agent/llm_client.py` (Groq primary ➡️ Gemini Flash ➡️ Ollama fallback, 429 Retry-After backoff).
- **Services & DB**: `src/services/` (Tabelog Scraper, Entity Resolver, Cuisine Guide), `src/db/` (Neon Postgres schema & repositories).

---

## 📚 Key Documentation Files

- **`docs/ARCHITECTURE.md`**: Master blueprint, system topologies, Neon DB DDL schema, and Scoped Anchor.
- **`docs/SOP_ROOT_CAUSE_DEBUGGING.md`**: 全景河流圖 (Global Blueprint River)、6維個案盤點矩陣與5步排查 SOP。
- **`docs/tabelog_structure.md`**: Detailed HTML DOM structure, CSS selectors, and parsing rules for Tabelog pages.
- **`config/prompts/agent_system.md`**: System prompt for Agent, including one-tap store name copying.

---

## 🛡️ Pre-push Quality Assurance Guidelines (CI Fail Prevention)

Before issuing any `git push` to remote (GitHub Actions CI), AI Agents and developers **MUST** run the following verification steps:

```bash
python -m ruff format src/ tests/ && python -m ruff check src/ tests/ && python -m mypy src/ && pytest
```

> [!NOTE]
> A Git pre-push hook (`.git/hooks/pre-push`) automatically intercepts and blocks pushes if any of the above checks fail locally.

---

## 📋 開發流程 (Workflow)

完整規則見 [`docs/WORKFLOW.md`](docs/WORKFLOW.md)，動手前先讀。要點：

1. **依改動大小分級**：小（單點修正，約 50 行內）只需簡短 issue 與 PR；中（改 pipeline 行為、多個檔案）在 issue 內寫計畫；大（架構、schema、新功能）才在 `docs/plans/` 寫計畫並請 subagent 審查。
2. **Issue 先行**：改程式、測試、設定或 CI／部署檔前，先開繁體中文 issue；PR 寫 `Closes #N`。純文件小修可免。
3. **修 bug 必加回歸測試**：還原真實輸入、docstring 寫根因，先確認修正前會失敗，全部離線 mock，不可破壞既有回歸測試。
4. **文件同步**：schema、config、路由變更時同步 `docs/ARCHITECTURE.md`；儀表板有改才重新生成 `public/index.html` 並用 Playwright 驗收。
5. **避免鑽牛角尖**：先評估「多常發生 × 多嚴重」，罕見情況只記錄不處理；修到觀察到的錯就停。

---

## 🛡️ AGENTS.md 防膨脹與輕量化憲章 (Anti-Bloat & Scope Control Mandate)

為避免 `AGENTS.md` 隨專案迭代被塞入過多微觀技術細節而膨脹、最終癱瘓 AI Agent 的 Context Window，**所有 AI Agents 必須嚴格遵守以下範疇界線**：

1. **憲章定位 (Meta-Guidelines Only)**：`AGENTS.md` **僅能承載跨模組的全局工程規範、CI/CD 政策、質量守門流程與開發 SOP**。
2. **嚴禁堆砌微觀細節與土炮字典 (No Micro-Details & No Hardcoded Mappings)**：
   - 嚴禁將個別函式筆記、正則小撇步、特定 HTML CSS 選擇器或 API 技巧追加至本文件。
   - **🚫 Anti-Hardcoded Mapping 鐵則**：嚴禁硬編碼跨語言異體字或同義字字典；必須採倒排索引動態構建，或交由語言模型/外部標準 API 解析。
3. **知識職責分流原則 (Separation of Concerns)**：
   - Bug 個案防禦 ➡️ 單元測試與 [`tests/test_real_world_regressions.py`](tests/test_real_world_regressions.py)。
   - 開發流程細節 ➡️ [`docs/WORKFLOW.md`](docs/WORKFLOW.md)。
   - 排查 SOP 與全景圖 ➡️ [`docs/SOP_ROOT_CAUSE_DEBUGGING.md`](docs/SOP_ROOT_CAUSE_DEBUGGING.md)。
   - 現行系統架構 ➡️ [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。
   - 重大架構取捨 ➡️ [`docs/adr/`](docs/adr/) 與 [`CHANGELOG.md`](CHANGELOG.md)。
   - HTML 剖析規則 ➡️ [`docs/tabelog_structure.md`](docs/tabelog_structure.md)。
4. **篇幅警戒線 (Length Limit)**：
   - 本文件物理總行數（以 Python `len(open('AGENTS.md', encoding='utf-8').readlines())` 或 VS Code 編輯器真實行號為準，包含空行）應嚴格維持在 **106 行以內**。若非涉及專案級全局開發方針的重大修訂，**嚴禁隨意擴增此文件**。
