# GitHub Pages Deploy Hardening Plan（Pages 部署穩定化）

- **Date**: 2026-12-17
- **Status**: Completed（2026-12-17，commit `47a21a7`）— 持續觀察後續 push，見 §6.1
- **Scope**: 只改 `.github/workflows/ci.yml` 的 Pages 部分與 workflow 層級的 `concurrency`；不改 `src/`、測試或 `test` job。PR eval gate（另一份計畫）之後也會改這個檔案，本計畫只處理部署穩定性。

---

## 1. 問題

最近 5 次 push 觸發的 run 中，有 3 次失敗在 `Deploy to GitHub Pages`（`actions/deploy-pages@v4`），測試全數通過：

| Run | Commit | 結果 |
|---|---|---|
| 49811079191 | `0d6d93f` | ✗ deploy |
| 49822852999 | `c2c20b4` | ✓ |
| 49824580948 | `1aec3ba` | ✗ deploy（第 2 次 attempt 因同一 run 已有 2 份 artifact 再失敗） |
| 50050059355 | `c650501` | ✓ |
| 50062502857 | `64fe915` | ✗ deploy |

三次錯誤相同：

```
Fetching artifact metadata failed. Is githubstatus.com reporting issues with API requests, Pages, or Actions? Please re-run the deployment at a later time.
Error: No artifacts named "github-pages" were found for this workflow run.
```

**附帶問題**：失敗後若在原 run 按「Re-run failed jobs」，會在同一個 run 裡上傳第二份 `github-pages`，`deploy-pages` 因「多於一份同名 artifact」必然失敗（49824580948 第 2 次 attempt 證實）。目前唯一的補救是手動開新的 run（`workflow_dispatch`，例如 50065205630）。

## 2. 現況（`.github/workflows/ci.yml:10-17`、`:55-96`）

- 單一 job `pages`（`needs: test`、`if: github.ref == 'refs/heads/main'`、`environment: github-pages`），依序：checkout → setup-python → install → `scripts/run_eval.py`（讀 repo 層級 secret `DATABASE_URL`）→ `configure-pages@v5` → `upload-pages-artifact@v3` → `deploy-pages@v4`。
- Workflow 層級：`permissions: contents: read, pages: write, id-token: write`；`concurrency: group: "pages", cancel-in-progress: false`（同時套用到 PR 的 run）。
- `DATABASE_URL` 是 repo 層級 secret（`github-pages` environment 底下沒有 secret）；environment 只有 branch policy。`main` 沒有 branch protection 或 ruleset。

## 3. 原因

**GitHub 端的已知問題：上傳剛完成時，artifact 清單有延遲。** 對應 actions/deploy-pages#451（open，「deploy-pages 在同一 job 緊接 upload-pages-artifact 之後執行時，間歇性找不到 github-pages」）與 #458（open）。

- 我們的 log 吻合：run 50062502857 上傳於 13:22:12.32 完成，13:22:12.97 查詢回傳「Found 0」；該 artifact 事後仍存在於 API → 是清單延遲，不是上傳失敗。
- 延遲長短不定：成功的 50065205630 間隔僅 0.32 秒也查到；#451 中量測到 0.4～6 秒，偶爾約 46 秒；有人回報 `sleep 2` 後來也不夠。
- ~~舊版 action／舊 artifact 後端~~：**已排除**。#451、#458 回報在 upload-pages-artifact v5 ＋ deploy-pages v5.0.1 上同樣發生，#458 也表示降回 deploy-pages v4 無效。升級只是維護（Node 24），不是修正。

## 4. 修正

1. **拆成兩個 job**（GitHub 官方 starter workflow `pages/jekyll.yml` 的結構；`pages/static.yml` 是單一 job）：
   - `pages-build`：`needs: test`、`if: github.ref == 'refs/heads/main'`；checkout → setup-python → install → 產生儀表板 → `configure-pages@v6` → `upload-pages-artifact@v5`（`path: public`）。不設 environment。
   - `pages-deploy`：`needs: pages-build`；`environment: github-pages`；部署步驟。
   拆開會多出 runner 啟動時間，縮短但**不保證**消除延遲窗口（#458 有人以此解決）。
2. **延遲後重試（從一開始就加，而非事後備案）**：第一次 `deploy-pages` 設 `continue-on-error: true`；失敗時 `sleep 60` 再執行一次 `deploy-pages`。立即重試會讀到同一份過期清單，所以必須先等待。我們的失敗都停在 artifact 查詢、尚未建立 deployment，重試是安全的；重試也失敗時 job 照樣失敗。
3. **版本**：`upload-pages-artifact@v5`（仍接受 `path`，預設名稱仍為 `github-pages`）、`deploy-pages@v5`（預設找 `github-pages`）、`configure-pages@v6`。皆為 Node 24，`ubuntu-latest` 支援。v4 起預設排除隱藏檔；`public/` 只有 `index.html`，不受影響。
4. **Concurrency 移到 `pages-deploy`**：目前 workflow 層級的 `pages` group 也套用到 PR 的 run，PR 可能取代掉排隊中的 main 部署。改為只在 `pages-deploy` 設定 `group: pages`、`cancel-in-progress: false`，並移除 workflow 層級設定（兩層使用同一個 group 可能造成 deadlock）。附帶影響：不同 run 的 `test` job 不再互相排隊。
5. `permissions`、`on:` 觸發條件不變（workflow 層級權限即涵蓋兩個 job）。

**附帶好處**：部署失敗時可只重跑 `pages-deploy`，不會再上傳第二份 artifact——但 artifact 預設只保留 1 天（`retention-days: 1`），超過 24 小時就只能開新的 run。

## 5. 風險

- **Branch policy**：`github-pages` environment 有 custom branch policy；`pages-deploy` 經由 `needs: pages-build` 在 PR 上被乾淨地 skip（不是失敗），在 main 上照常部署。
- **Required checks 名稱**：job 名稱會改變；已查證 `main` 沒有 branch protection，也沒有 ruleset（2026-12-17），不受影響。
- **權限**：改 `.github/workflows/` 需要 `workflow` scope（已於 2026-12-16 補上）。
- **無法在本機驗證**：只能 push 後看實際 run。

## 6. 驗收

- 改後第一次 push：`test`、`pages-build`、`pages-deploy` 全綠；線上網站內容與 `public/index.html` 一致。
- 部署 log 中確認 artifact 在第一次查詢或重試時找到；記錄上傳完成到查詢的間隔。
- 重跑驗證：在 24 小時內對成功的 `pages-deploy` 按「Re-run job」，確認該 run 仍只有一份 artifact。
- 觀察接下來幾次 push 的結果並記錄於本計畫。
- **回滾**：`git revert` 該 commit；手動 `workflow_dispatch` 作為臨時補救（現況已可用）。

### 6.1 驗收結果（2026-12-17）

- Run 50066293213（commit `47a21a7`）：`test`、`pages-build`、`pages-deploy` 全綠；線上網站已更新。
- 上傳完成 13:41:39.07 → 部署查詢 13:41:46.40，間隔約 **7.3 秒**（拆分前同一 job 內約 0.65 秒）；第一次查詢即 `Found 1 artifact(s)`，未觸發重試。
- 對 `pages-deploy` 單獨按 re-run：attempt 2 成功，該 run 仍只有 **1 份** artifact。
- 後續 push 若再出現 artifact 相關失敗，記錄於此（是否觸發重試、重試是否成功）。

## 7. 文件同步

- `CHANGELOG.md`（Fixed）、本計畫 Status、盤點文件 §H.1。
- `docs/ARCHITECTURE.md` 目前寫「main 分支另跑 4-Tier eval 並部署 GitHub Pages」，不受影響。

## 8. 審查紀錄

**2026-12-17 — Independent Research Subagent 審查**（唯讀；查證失敗 run 的 log、三個 Pages action 的 action.yml 與 release、上游 issue）。結論：**ready with fixes**，已全部採納（主 session 另行查證 #451、#458 標題與狀態、`retention-days` 預設 1）：

| # | 類型 | 內容 | 修訂位置 |
|---|---|---|---|
| 1 | ERROR | 「舊版 action 是原因」被 #451、#458 推翻；升級只是維護 | §3 |
| 2 | GAP | 拆 job 不保證修好；延遲後重試要從一開始就加 | §4.2 |
| 3 | ERROR | 官方範本：`static.yml` 是單一 job，拆分結構來自 `jekyll.yml` | §4.1 |
| 4 | OK | 權限、environment 位置、v5 輸入／預設名稱、Node 24、隱藏檔、PR skip 皆無問題 | §4.3、§5 |
| 5 | GAP | 單獨重跑的好處受 artifact 保留 1 天限制 | §4 附帶好處 |
| 6 | SUGGESTION | concurrency 移到 deploy job，避免 PR 取代 main 部署、避免兩層同 group | §4.4 |
| 7 | GAP | 驗收補上 log 間隔記錄、重跑驗證、回滾方式 | §6 |
