# 意圖解析與料理指南改走 Groq，不再先打 Gemini

- **日期**：2026-12-25
- **狀態**：Approved（subagent 審查完成，見第 6 節）
- **Issue**：#6
- **取代**：`docs/plans/2026-11-20-task-specific-gemini-routing-and-search-hardening-plan.md` 第 2.1 節的「Target Scenarios Routed to `preferred_provider="gemini"`」

## 1. 問題

`gemini-3.8-flash` 最近持續回 503（high demand）。從 12/21 有 `agent_llm_calls` 紀錄以來，3 次呼叫全部 503，0 次成功；同期 `qwen/qwen3.8-27b` 5 次全部成功，中位數 1.2 秒。

Stage 1 意圖解析和料理指南（快取沒命中時）都指定 `preferred_provider="gemini"`，所以每個請求都要先在 Gemini 上等 9–36 秒，才切到 Qwen：

| run | Gemini 耗時 | 結果 |
|---|---|---|
| `85c50892`（仙台車站 牛舌） | 8.9 秒 | 503 |
| `47208239`（新宿拉麵） | 16.5 秒 | 503（第一次 503 就花約 14.4 秒，重試 0.6 秒） |
| `ecb6b3eb` | 35.8 秒 | 503 |

## 2. 決策

採用「直接改走 Groq」（使用者 2026-12-25 選定），不採用「保留 Gemini 但加總時間上限與暫時跳過」。

**取捨**：11/20 指定 Gemini，是因為 Qwen 會把台灣繁中料理名稱翻錯（例如「烏龍麵」→「烏龍ラーメン」），Gemini 能正確翻成「うどん」。改走 Groq 後，Gemini 恢復正常時也拿不到這個翻譯品質。

接受的理由：
- Gemini 目前 0% 成功，實際上每次都是 Qwen 在做意圖解析，**改了之後品質不會比現在差**，只是省掉等待時間。
- 11/20 同時加了 Stage 2「原詞 800m 補救搜尋」：關鍵字翻錯導致 800m 內不足 3 家時，會用使用者原本的料理名稱（例如「烏龍麵」）在同半徑再搜一次，這能救回一部分翻錯的情況。
- 流量很低（過去 30 天 6 次意圖解析），之後要恢復 Gemini 只需加回一個參數。

## 3. 改動

1. **`src/agent/stages/intent.py`**：`execute_state_1_intent` 呼叫 `call_structured_json` 時不再帶 `preferred_provider="gemini"`，改用預設主模型（`settings.LLM_PRIMARY_PROVIDER`，線上是 `groq`）。同時移除只為了相容舊測試 mock 而存在的 `except TypeError` 重呼叫：不帶這個參數後就不需要了，而且它會把呼叫內部真正發生的 `TypeError` 吞掉並重打一次 LLM。
2. **`src/services/cuisine_guide.py`**：兩處料理指南生成（`_scrape_official_authority_guide`、`_fetch_and_synthesize_via_grounding`）同樣改用預設主模型，並移除對應的 `except TypeError` 重呼叫。
3. **保留不動**：
   - `LLMClient.call_text` / `call_structured_json` 的 `preferred_provider` 參數保留，之後要恢復 Gemini 時直接用。
   - 503 退避重試 1 次（`_call_openai_compatible_api`）保留。
   - Groq 主模型的備援鏈 `Qwen → Gemini → 其他 Groq 模型 → Ollama` 不改。
4. **測試**：改寫 `tests/test_real_world_regressions.py` Case 59.1：
   - Stage 1 意圖解析與料理指南都**不帶** `preferred_provider`，呼叫順序是 Groq 先。
   - Groq 失敗時仍會切到 Gemini（備援鏈不變）。
   - docstring 註明根因（Gemini 持續 503，每個請求多等 9–36 秒）與 run id。
5. **文件**：`CHANGELOG.md`；11/20 計畫第 2.1 節與 `docs/plans/2026-12-16-harness-extraction-inventory.md` 中寫死 Gemini 路由的段落加註「已由本計畫取代」。`docs/ARCHITECTURE.md` 本來就寫「Groq 主模型 → Gemini → Ollama」，改完後程式與文件一致，不需修改。

## 4. 風險與邊界情況

以下情況都要 Qwen 也同時失敗才會發生，目前流量很低（30 天 6 次意圖解析），**只記錄，不在本次處理**：

- **Qwen 失敗時仍會打 Gemini**：Groq 主模型的備援鏈是 `Qwen → Gemini → 其他 Groq 模型 → Ollama`。Gemini 單次嘗試有 30 秒 httpx 逾時（每個請求分別計算，不是總時間上限），加上 503 重試 1 次，最多約 61.5 秒。
- **備援鏈可能整條跑兩次**：`call_structured_json` 在 JSON 模式整條鏈失敗後，會用純文字模式再跑一次（`llm_client.py` 的 `except Exception`），Gemini 會被打兩次。
- **`llm_client.py` 內部的 `except TypeError`**：`call_structured_json` 裡兩處為了相容舊測試 mock 而保留，本次不動。只有呼叫端那三處移除。
- **翻譯品質**：「烏龍麵」這類台灣用語可能被 Qwen 翻錯。Stage 2 原詞補救搜尋的保護有限：「原詞」來自 Stage 1 的 LLM 輸出（`run_ctx.cuisine`），同樣由 Qwen 產生；翻錯的關鍵字若仍搜到 3 家以上，補救不會觸發。接受這個取捨，因為 Gemini 目前 0% 成功，現況已經是 Qwen 在翻。
- **料理指南快取**：只影響快取沒命中時新生成的指南，已經存在 Neon 的指南不變。
- **離線 eval**：`src/eval/evaluator.py` 用 `AsyncMock` 回放，不受影響。

## 5. 驗證

- 本機 `ruff format`、`ruff check`、`mypy src/`、`pytest` 全部通過。
- 合併部署後送一則查詢，確認 `agent_llm_calls` 第一筆是 `qwen/qwen3.8-27b`，且 Langfuse 上沒有 Gemini 的 generation。

## 6. Subagent 審查（2026-12-25）

結論：方向正確，無阻擋問題。已依建議修正第 4 節（最壞耗時、備援鏈重跑、`llm_client.py` 內部 `except TypeError`、原詞補救的限制）與第 3 節文件清單。確認事項：
- `preferred_provider="gemini"` 只出現在三個呼叫點；測試與 eval 中 `call_structured_json` 的替身都是 `AsyncMock`，移除呼叫端 `except TypeError` 是安全的。
- Case 59.2 的原詞補救測試直接傳入 `raw_cuisine`，不受本次影響。
