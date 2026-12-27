# Tasks — llm-failover-and-query-log

六個 phase，每個 phase 結束即為 commit boundary。純邏輯先寫會失敗的測試再實作。
每個 phase 的 Gate 都包含：`pytest -q` 全綠、`ruff check src/wenji tests/wenji`、`ruff format --check src/wenji tests/wenji`、`bash scripts/audit_release.sh` exit 0。

## Phase 1 — 條文餵入（D5）

- [x] 1.1 `tests/wenji/test_ask.py` 新增失敗測試：短文章納入全部段落；長文章先放命中段再補後段、前段且條文總字數不超過 4,000（`…` 不計）；某候選放不下時仍嘗試後面較小的候選；第 1 名無命中段時不由第 3 名遞補；第一命中段超過 4,000 字時截斷並只放該段；無命中段時 `chunk_texts == []`；第 3 名維持 3 段與 1,200 字
- [x] 1.1a 調整三個受新規格影響的既有測試：`test_ask_compose_prompt_truncates_long_chunks` 改為驗第 3 名的 1,200 字截斷；檢查 `len(c.chunk_texts) <= MAX_CHUNKS_PER_CITATION` 的斷言改為驗總字數上限；`test_ask_cache_key_unchanged_for_single_turn_requests` 的斷言仍成立，只更新 docstring 中「0.5.x 快取可繼續命中」的說法
- [x] 1.2 `ask/__init__.py` 新增 `EXPANDED_SOURCE_RANKS = 2`、`EXPANDED_SOURCE_CHARS = 4000`，在 `_build_citations` 實作 D5 規則 1–4
- [x] 1.3 `_compose_prompt` 對前 2 名依 `chunk_indexes` 由小到大排列，且不再套用 1,200 字截斷；第 3 名之後不變
- [x] 1.4 在 `ask/__init__.py` 定義 `ASK_PROMPT_REVISION = 2`，`_cache_key` 加入 `"prompt_revision": ASK_PROMPT_REVISION`，更新 docstring；測試：修改常數後鍵值不同、對話歷史仍影響鍵值
- [x] 1.5 `src/wenji/web/static/ask.js` 的 `renderCitations` 每篇只顯示命中段（依 `matched_chunk_count`）
- [x] 1.6 命中檢查：以 `notes/clause-feed/feed2.py` 的 15 題為準，改為呼叫實作後的 `Asker._compose_prompt`；15 題中答案條文進入提示詞的題數為 13，並附逐題清單
- [x] 1.7 G4 前後對照：以 Groq `qwen/qwen3.8-27b` 跑同樣 15 題的舊、新提示詞。兩側使用同一個裝有 PyPI 0.6.3 的虛擬環境：直接執行產生舊提示詞，設 `PYTHONPATH=$PWD/src` 產生新提示詞（`notes/clause-feed/gen.py`）。逐題判定：關鍵數字全對且無捏造為對；關鍵數字缺漏或答「資料中未提及」為錯。結果存 `notes/clause-feed/results.md`。採用條件：沒有任何一題由對變錯，且答對題數增加。不符合就還原 1.2–1.4 並回報
- [x] 1.8 Gate

**Phase 1 結果**：條文進入提示詞 10 → 13 題；主力 Gemma 4 與備援 Qwen 3.8 各跑 15 題，兩者都是答對 9 → 12 題，由對變錯 0 題。檢索到的文章與引用連結不變。Gemma 4 每題 29.0 → 41.6 neurons，回答時間中位 1.1 → 1.5 秒。仍答錯的 3 題：1 題條文已在提示詞但模型未採用，1 題正確文章排第 5 名，1 題正確文章不在前 5 名。

## Phase 2 — 備援切換（D1、D2）

- [x] 2.1 新增 `tests/wenji/test_llm_failover.py`，用 `httpx.MockTransport` 與假時鐘寫失敗測試：D1 表格每個 `reason` 的分類與冷卻秒數；`retry-after` 的 30 與 3600 邊界及無法解析的值
- [x] 2.2 `aggregate/llm.py`：`LLMClientError` 加 `reason`、`retry_after`；`chat` 與 `chat_stream` 依 D1 表格設定，狀態碼與 `retry-after` 取自 `httpx.HTTPStatusError.response`；訊息中的 Bearer 遮蔽保留
- [x] 2.3 失敗測試：主力失敗改用備援；冷卻中的排後面但仍會嘗試；兩家都失敗時拋出最後的例外；第一段文字前失敗會切換、之後失敗不切換；成功後清除冷卻
- [x] 2.4 `aggregate/llm.py` 新增 `FallbackLLMClient(providers: list[tuple[str, LLMClient]], clock=time.monotonic)`，提供 `chat`、`chat_stream`、`status`
- [x] 2.5 新增 `aggregate/provider.py`：移入 `_llm_client_from_env` 與 `_ALLOWED_LLM_BASE_URL_PREFIXES`，加上變數前綴參數（預設 `"WENJI_LLM_"`，既有的無參數呼叫不變）；新增 `llm_from_env()`，讀取主力與備援並回傳 `FallbackLLMClient` 或 `None`。`config/llm.py` 的 `load_llm_extra_body_from_env` 加上變數名稱參數，預設值不變。`web/app.py` 匯入 `_llm_client_from_env`，`state["llm_client"]` 改用 `llm_from_env()`
- [x] 2.6 測試：未設備援時只有一個 provider；備援變數不完整時記 warning 且不含變數值；備援網址不在允許清單時忽略；只設備援時回 `None`；`WENJI_LLM_FALLBACK_EXTRA_BODY` 只影響備援的請求
- [x] 2.7 `Asker.ask` 增加 `db_lock` 參數，LLM 呼叫移到鎖外；`POST /api/ask` 改傳 `_query_lock`，並與兩個彙整端點一起改以 `run_in_threadpool` 執行同步工作，`_get_asker()` 也包含在內。並行測試以真實 uvicorn 執行（`TestClient` 測不出 event loop 被卡住）：`/api/ask` 與 `/api/aggregate/concept` 的 LLM 阻塞期間，`/api/search` 都能在 2 秒內完成。先確認此測試在舊程式上會失敗
- [x] 2.8 Gate

## Phase 3 — 失效可見（D3）

- [x] 3.1 `/healthz` 加入 `llm` 區塊；測試四種情況：未設定、正常、主力冷卻中、注入的客戶端沒有 `status()`
- [x] 3.2 測試：`/healthz` 回應不含 base URL、模型名稱、金鑰；`status` 在兩家都失敗時仍為 `"ok"`
- [x] 3.3 `cli/doctor.py` 加 `--llm`，使用 `aggregate/provider.py`；測試：全部成功 exit 0、一家失敗 exit 1、未設定時 exit code 不變、不加旗標時不發出網路請求
- [x] 3.4 Gate

## Phase 4 — 查詢紀錄（D4）

- [x] 4.1 新增 `tests/wenji/test_query_log.py` 失敗測試：欄位內容、500 字截斷、10 筆上限、過期刪除、24 小時清理間隔、檔案權限 0600、天數設定的有效與無效值、並行寫入 50 筆不遺失
- [x] 4.2 新增 `observability/query_log.py`：`QueryLog(path, days)`、`record(kind, question, article_ids, outcome)`、`load_query_log_from_env()`
- [x] 4.3 `web/app.py` 啟動時建立；路徑無法寫入時拋出 `StartupError`，訊息含 `WENJI_QUERY_LOG_DB`
- [x] 4.4 在 D4 列出的四個記錄點寫入；串流以 generator 的 `finally` 記錄，以「是否已收到 `done`」的旗標區分 `interrupted`
- [x] 4.5 為判定 `llm_failed`，`StreamEvent` 增加 `failed: bool = False`，`ask_stream` 送出 `done` 時帶 `failed=stream_failed`，SSE 輸出格式不變；POST 依 D4 以 `answer is None` 且有命中文章判定
- [x] 4.6 測試：D4 每種 `outcome` 各一；首頁搜尋一次只有一列；記錄失敗時請求仍成功；首頁在搜尋引擎未就緒時不記錄；帶篩選的首頁搜尋記錄篩選後的文章；未開啟時不建立任何檔案；資料表欄位恰為六個
- [x] 4.7 首頁、搜尋結果頁、問答頁加入告知；測試：開啟時出現且天數正確，關閉時不出現
- [x] 4.8 Gate

## Phase 5 — 轉繁模式（D6）與教學（D7）

- [x] 5.1 失敗測試：`tw` 模式下「證明文件」「申請程序」「台北」不變、「这些来源规范」變「這些來源規範」；`twp` 與舊變數結果相同；兩個變數並存時的優先順序；主力與備援都有轉換；無效值記 warning 並改看舊變數
- [x] 5.2 `core/zh.py` 新增 `to_traditional_keep_wording`（`s2tw` 並保留「台」），`to_traditional` 不變；`aggregate/provider.py` 讀取 `WENJI_LLM_OUTPUT_ZH`，並套用到主力與備援
- [x] 5.3 撰寫 `docs/llm-providers.md`，涵蓋 D7 列出的六項內容；`README.md` 加一行連結；更新 `.env.example`
- [x] 5.4 照教學從頭操作一次：全新虛擬環境、只複製文件中的指令，直到 `wenji doctor --llm` 顯示兩家成功。若某家回 `rate_limited`，依冷卻時間等待後重試一次；其他失敗視為教學有誤，修正後重做
- [x] 5.5 Gate

## Phase 6 — 發版與驗收

- [x] 6.1 版本改 0.7.0、更新 `CHANGELOG.md`、更新 `src/wenji/web/templates/ask.html` 中 `ask.js` 的 `?v=` 參數；PR 的 CI 全綠
- [x] 6.2 本機端到端：把主力模型名稱改成不存在的值，確認問答由備援回答、`/healthz` 顯示 `active: backup` 與 `model_unavailable`
- [x] 6.3 以本機私有的長文章資料庫（路徑記在 `notes/clause-feed/README.md`）抽 5 題做前後對照，沒有任何一題由對變錯（R7）
- [x] 6.4 發版與部署需另行取得同意。部署後確認：搜尋結果與升級前一致、查詢紀錄只在指定站台開啟、告知有顯示
- [x] 6.5 用 `notes/clause-feed/` 的腳本以新提示詞直接呼叫兩家 API，由回應的 `usage` 計算每題平均用量與每日可服務題數，更新 `docs/llm-providers.md`（R1）

**Phase 6 結果（2026-12-27）**
- 6.1：版本、更新紀錄與靜態檔版號已更新；PR 的 CI 全綠。
- 6.4：0.7.0 已發布到 PyPI 並部署。15 題搜尋中 13 題與升級前完全相同；另 2 題文章相同、同分的相鄰名次互換，以相同雜湊種子比對 0.6.3 與 0.7.0 則結果一致。查詢紀錄只在指定站台開啟，告知有顯示。
- 6.2：以已停用的模型當主力，問答由備援答對，`/healthz` 顯示 `active: backup` 與 `model_unavailable`。
- 6.3：長文章資料庫 18 題的檢索結果與引用位置新舊一致；取提示詞增加最多的 5 題以 Gemma 4 對照，沒有由對變錯，新答案增加的具體說法逐一核對，詞句都出自原文；其中 1 題有一句的發言者歸屬有疑義（原文代名詞不明，較可能是另一位學者的主張），不影響主要結論。這 5 題平均每題 45.8 → 67.1 neurons。
- 瀏覽器實測時，Cloudflare 真的短暫變慢：30 秒逾時後由備援答出；備援也被限流時，畫面退回只列條文。Gemma 4 的 30 次完整回答有 29 次在 7.4 秒內，教學的 `WENJI_LLM_TIMEOUT` 因此建議 15 秒。
- 6.5：額度數字依兩家 API 回傳的用量計算，已寫入教學。

## Coverage

| Decision / Risk | Tasks |
|---|---|
| D1 | 2.1–2.6、6.2 |
| D2 | 2.7 |
| D3 | 3.1–3.3、6.2 |
| D4 | 4.1–4.7 |
| D5 | 1.1–1.7 |
| D6 | 5.1、5.2 |
| D7 | 5.3、5.4 |
| R1 | 6.5 |
| R2 | 1.7 |
| R3 | 2.3、2.7 |
| R4 | 4.1、4.7、5.3 |
| R5 | 3.2 |
| R6 | 2.6、5.3 |
| R7 | 6.3 |
