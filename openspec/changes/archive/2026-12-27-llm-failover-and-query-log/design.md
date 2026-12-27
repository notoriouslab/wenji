# Design — llm-failover-and-query-log

## Context

- `LLMClient`（`src/wenji/aggregate/llm.py`）是單一端點的 `httpx` 包裝。所有失敗都歸為 `LLMClientError`，沒有原因分類。
- `web/app.py` 的 `state["llm_client"]` 由 `Asker` 與 `Aggregator` 共用，測試會注入自訂的假物件。
- `POST /api/ask` 整段在 `_query_lock` 內執行，包含等待 LLM。它與兩個彙整端點（`POST /api/aggregate/topic`、`/concept`）都是 `async def`，卻同步呼叫 LLM，等待期間會卡住 event loop，全站請求都無法處理。`GET /api/ask/stream` 只在存取資料庫時持鎖。
- 提示詞目前餵入每篇文章 BM25 前 3 段，每段截到 1,200 字。

### 外部依賴實證（2026-12-27）

| 依賴 | 證據 |
|------|------|
| Cloudflare `@cf/google/gemma-4-26b-a4b-it` 關推理 | 實際呼叫：10 題中位 4.3 秒；`{"chat_template_kwargs": {"enable_thinking": false}}` 有效 |
| Groq `qwen/qwen3.8-27b` 關推理 | 實際呼叫：7 題中位 0.7 秒；`{"reasoning_effort": "none"}` 有效 |
| Groq 免費層限制 | 官方 rate-limits 頁：每分鐘 10 次與 8K tokens、每日 100 次與 200K tokens；429 回應帶 `retry-after` |
| 模型下架的回應 | 實際收到 OpenRouter 404、Cloudflare 410 |
| OpenCC `s2tw` | 實測「證明文件 申請程序」不變；「台北」會變「臺北」；「后台」會變「後臺」 |
| Cloudflare 免費額度用完的回應 | 官方只寫「operations will fail with an error」，**未實測狀態碼**。D1 的規則是任何失敗都會切換，因此不依賴它 |

## Decisions

### D1：備援切換放在 LLM 客戶端這一層

| 方案 | 優點 | 缺點 |
|------|------|------|
| **A. 新類別 `FallbackLLMClient`，介面與 `LLMClient` 相同（採用）** | `Asker`、`Aggregator` 不用改；可獨立測試 | 多一個類別 |
| B. 在 `Asker` 與 `Aggregator` 各自重試 | 不增加類別 | 切換邏輯重複，兩處容易走鐘 |
| C. 用外部閘道（例如 Cloudflare AI Gateway） | 不用寫切換程式 | 多一個必要服務；閘道本身失效時沒有備援 |

設定沿用主力的命名方式，只支援一組備援：
`WENJI_LLM_FALLBACK_BASE_URL`、`WENJI_LLM_FALLBACK_API_KEY`、`WENJI_LLM_FALLBACK_MODEL`、`WENJI_LLM_FALLBACK_EXTRA_BODY`。
讀取環境變數與建立客戶端的程式放在新模組 `src/wenji/aggregate/provider.py`，由網站與 `wenji doctor` 共用，CLI 不需要匯入網站模組。`_ALLOWED_LLM_BASE_URL_PREFIXES` 一併移入。`web/app.py` 保留 `_llm_client_from_env` 這個名稱（由新模組匯入），既有測試不用改。

`WENJI_LLM_TIMEOUT` 與輸出轉繁設定（`WENJI_LLM_OUTPUT_ZH`、`WENJI_LLM_OUTPUT_S2TWP`）由兩家共用，都只在 `provider.py` 讀取。必要變數會去除前後空白，只有空白視為未設定。備援的 base URL 套用與主力相同的 `_ALLOWED_LLM_BASE_URL_PREFIXES` 檢查。三個必要變數只設了一部分時，記一筆列出缺少變數名稱的 warning，並視為沒有備援。只設備援、沒設主力時，視為 LLM 未設定。

`LLMClientError` 新增兩個屬性：`reason: str`（預設 `"error"`）與 `retry_after: float | None`（預設 `None`）。`LLMClient` 捕捉 `httpx.HTTPStatusError` 時，從 `exc.response` 讀取狀態碼與 `retry-after` 標頭；無法解析成秒數時設為 `None`。預設值與上下限由 `FallbackLLMClient` 套用。

| `reason` | 條件 | 冷卻秒數 |
|----------|------|---------|
| `auth` | 401、403 | 600 |
| `model_unavailable` | 404、410 | 600 |
| `rate_limited` | 429 | `retry-after` 秒數，限制在 30–3600；沒有或無法解析時為 60 |
| `rejected` | 其他 4xx | 0 |
| `server_error` | 5xx | 30 |
| `timeout` | `httpx.TimeoutException` | 30 |
| `network` | 其他 `httpx.HTTPError` | 30 |
| `bad_response` | 回應格式不符、內容為空 | 0 |
| `output_conversion` | 輸出轉繁失敗，例如沒有安裝選用套件 | 0 |
| `error` | 未分類（呼叫端自行建立的例外） | 0 |

切換規則：

1. 嘗試順序：先試不在冷卻中的供應商，再試冷卻中的；同組內主力優先。**每次 LLM 呼叫中，每家最多試一次；不會因為冷卻而拒絕服務。**
2. 任何 `reason` 都會換下一家。冷卻時間只影響之後請求的嘗試順序。
3. `chat_stream` 在產出第一段文字之前失敗，換下一家；產出之後失敗，直接拋出，不切換。拼接兩個模型的半段答案會產生看似完整、實際矛盾的內容。
4. 全部失敗時，拋出最後一次的 `LLMClientError`。
5. 成功一次就清除該供應商的冷卻。
6. 冷卻與狀態以一個 `threading.Lock` 保護；等待網路回應時不持有該鎖。

供應商實測（2026-12-27）：Cloudflare 對已停用的模型回 410、金鑰錯誤回 401，對不存在的模型名稱回 400；Groq 分別回 404 與 401。因此模型名稱打錯時，Cloudflare 的 `reason` 是 `rejected`，仍會切換但不冷卻。

備援被限流時（Groq 約 0.4 秒內回 429）不等待重試：`retry-after` 約 22–41 秒，使用者等不了這麼久。此時回傳引用條文、`answer` 為 null，與單一供應商失敗時相同。

### D2：等待 LLM 不擋住其他請求

有備援後，非串流的單次 LLM 呼叫最長約等 60 秒（兩家各 30 秒）；帶對話歷史的追問會呼叫兩次（改寫、作答），約 120 秒。這是近似值：30 秒是 `httpx` 每個階段（連線、寫入、讀取）各自的逾時，不是總時長；串流則是每次讀取 30 秒。沒有硬性總時長上限是既有行為，本次不變。現況下 `POST /api/ask` 與彙整端點會在這段期間擋住全站。原因有兩個：event loop 被同步呼叫卡住，以及 `/api/ask` 持有查詢鎖。兩個都要處理。

| 方案 | 優點 | 缺點 |
|------|------|------|
| **A. 三個端點以 `starlette.concurrency.run_in_threadpool` 執行同步工作；`Asker.ask` 增加 `db_lock` 參數，只在存取資料庫時持鎖（採用）** | 與 `ask_stream` 作法一致；端點維持 `async def`，請求解析不變 | 要調整 `ask` 的區塊順序 |
| B. 維持現狀，縮短備援的逾時 | 改動最小 | 仍會擋住搜尋；較慢的供應商會被誤判失敗 |
| C. 移除 POST 端點 | 最乾淨 | 破壞既有 API 與前端後援 |

`db_lock` 預設 `None`（不持鎖），直接使用函式庫的呼叫端不受影響。彙整端點使用各自的資料庫連線，不需要查詢鎖。`_get_asker()` 第一次呼叫會載入嵌入模型，必須一起放進 threadpool。

### D3：失效狀態的呈現

| 方案 | 優點 | 缺點 |
|------|------|------|
| **A. `/healthz` 回報記憶體中的狀態，`doctor --llm` 主動呼叫（採用）** | 查 `/healthz` 不耗額度；doctor 能驗證設定是否正確 | 兩者的資料來源不同 |
| B. `/healthz` 每次主動呼叫 LLM | 永遠即時 | 監看程式會耗盡免費額度 |
| C. 狀態寫入資料庫供 doctor 讀取 | doctor 可顯示歷史 | 增加寫入與 schema，只為顯示一行字 |

`wenji doctor` 是獨立程序，讀不到網站記憶體，因此它回報的是「現在實測能不能用」，「最近一次失敗原因」由 `/healthz` 回報。

`/healthz` 的 `status` 語意不變，維持 `"ok"`，避免 LLM 故障使監看程式重啟網站。新增：

```json
"llm": {
  "configured": true,
  "active": "backup",
  "providers": [
    {"role": "primary", "cooling_down": true,
     "last_failure": {"reason": "model_unavailable", "at": "2026-12-27T03:00:00+00:00"}},
    {"role": "backup", "cooling_down": false, "last_failure": null}
  ]
}
```

- `active`：最近一次成功的供應商角色；尚無成功時為 `null`。
- `/healthz` 不受 API key 保護，因此**不輸出**供應商網址、模型名稱、金鑰、原始錯誤訊息。
- 未設定 LLM 時為 `{"configured": false, "active": null, "providers": []}`。
- 注入的客戶端沒有 `status()` 方法時，為 `{"configured": true, "active": null, "providers": []}`。

`wenji doctor --llm`：對每一家送出一個固定短句，印出角色、模型名稱、耗時或 `reason`。任一家失敗時 exit 1；未設定 LLM 時印出提示，不影響 exit code。不加 `--llm` 時行為不變，不連網。資料庫檢查照常先執行，任一項檢查失敗即為 exit 1。

### D4：查詢紀錄存在獨立的 SQLite 檔

| 方案 | 優點 | 缺點 |
|------|------|------|
| **A. 獨立 SQLite 檔（採用）** | 重建或更換語料庫不會遺失；可單獨刪除、設權限；方便統計 | 多一個檔案 |
| B. 語料庫內新增資料表 | 不增加檔案 | 更換語料庫就遺失；分享語料庫會連帶外洩紀錄 |
| C. JSONL 檔 | 最簡單 | 刪除過期資料要重寫整個檔案；並行寫入要自行處理 |

設定：`WENJI_QUERY_LOG_DB`（檔案路徑，未設即關閉）、`WENJI_QUERY_LOG_DAYS`（預設 90，允許 1–365；非整數或超出範圍時用 90 並記 warning）。

資料表 `query_log`：

| 欄位 | 內容 |
|------|------|
| `id` | INTEGER PRIMARY KEY |
| `ts` | UTC ISO 8601，精確到秒 |
| `kind` | `ask` 或 `search` |
| `question` | 使用者輸入，截到 500 字 |
| `article_ids` | 命中文章 id 的 JSON 陣列，取套用所有篩選（標籤、類型、年份、demo 來源）之後的前 10 筆，依排名 |
| `outcome` | 見下表 |

| 記錄點 | `kind` |
|--------|--------|
| `POST /api/ask`、`GET /api/ask/stream` | `ask` |
| `GET /api/search`、首頁 `GET /` 且 `q` 非空 | `search` |

| `outcome` | `kind` | 條件（由上而下，先符合者為準） |
|-----------|--------|------|
| `no_results` | 兩者 | 沒有命中任何文章 |
| `results` | `search` | 有命中 |
| `interrupted` | `ask` | 串流在 `done` 之前結束，例如使用者關閉頁面 |
| `llm_failed` | `ask` | LLM 失敗，包括只輸出一部分就中斷 |
| `not_mentioned` | `ask` | 答案含「資料中未提及」（與 `ask.js` 的 `NO_ANSWER` 相同） |
| `answered` | `ask` | 其餘 |

- **不記錄** IP、User-Agent、登入身分、cookie、對話歷史、答案內容。追問只記該輪的原句。
- `llm_failed` 的判定來源：`Asker.ask_stream` 送出 `done` 時帶 `failed=stream_failed`，網站端據此判定；網站端的 generator 收到 `done` 時**先設旗標再送出**，`finally` 執行時旗標未設即為 `interrupted`；在 `meta` 之前就中斷、還不知道是否命中時，也記 `interrupted`，`article_ids` 為空陣列；POST 看 `answer is None` 且有命中文章（LLM 失敗的結果不進快取，所以這個條件不會誤判快取內容）。
- 快取命中也記錄。參數驗證失敗或服務未就緒（4xx、5xx）不記錄；首頁在搜尋引擎未就緒或搜尋出錯時雖回 200，也不記錄。
- 檔案權限 `0600`。啟動時若路徑無法建立或寫入，網站拒絕啟動並指出變數名稱：操作者明確要求記錄，不能默默沒記。
- 執行中寫入失敗只記 warning，不影響使用者的請求。
- 串流因伺服器錯誤（例如搜尋出錯）中止時，比照 5xx 不記錄；只有使用者離開才是 `interrupted`。
- uvicorn 的存取日誌預設含 IP 與完整查詢字串，會讓「不記錄身分」不成立。開啟查詢紀錄時，自動從存取日誌移除 `?` 之後的內容。反向代理等外部服務的日誌由操作者處理（教學寫明）。
- 清理時間在交易提交成功後才更新，失敗時下次寫入會重試。寫入最多等資料庫鎖 0.5 秒。
- 空白問題不記錄。`WENJI_QUERY_LOG_DB` 指向語料庫本身時拒絕啟動。
- 開啟 SQLite 的 `secure_delete`，過期的問題會從檔案內容中抹除，而不只是標記為可覆寫。
- 使用者中途離開時，Starlette 不會立刻關閉同步 generator，`finally` 可能很久之後才執行。串流回應改用 `_EventStreamResponse`，連線結束時明確關閉 generator，紀錄與資料庫連線都立即收尾。
- 每次寫入開新連線，以程序內的鎖序列化。過期資料於啟動時刪除，之後於寫入時檢查，距上次清理滿 24 小時再清一次。
- 開啟時，首頁、搜尋結果頁與問答頁的輸入框附近自動顯示：「為改進搜尋品質，本站會記錄輸入的問題，保留 {days} 天，不記錄身分。請勿輸入個人資料。」此告知不能單獨關閉。

### D5：放寬前兩名文章的條文餵入

以 15 題規章問句比對「答案條文是否出現在提示詞」。同一個資料庫、同一套檢索，未呼叫 LLM。題目與腳本含私有語料，放在本機 `notes/clause-feed/`，由 `.gitignore` 排除：

| 方案 | 命中 | 條文字數中位 | 條文字數最大 |
|------|------|-------------|-------------|
| 現行：每篇前 3 段、每段 1,200 字 | 10/15 | 2,798 | 5,418 |
| 每段上限改 3,000 字 | 12/15 | 4,488 | 7,782 |
| 第 1 名放寬到 4,000 字 | 12/15 | 4,393 | 6,388 |
| **前 2 名各放寬到 4,000 字（採用）** | **13/15** | 5,400 | 7,075 |
| 前 2 名各放寬到 6,000 字 | 13/15 | 5,400 | 7,075 |

採用 4,000 字：命中最多，而且最大字數比「每段 3,000 字」低。剩下 2 題的正確文章分別在第 5 名與前 5 名之外。

規則，常數為 `EXPANDED_SOURCE_RANKS = 2`、`EXPANDED_SOURCE_CHARS = 4000`：

1. 每篇先依現行方式取 BM25 前 3 段，稱為命中段。沒有命中段時退回文件級摘要，與現行相同，不擴充。
2. 檢索排名第 1、2 名的文章。名次以檢索結果為準：第 1 名沒有命中段時，不會由第 3 名遞補。
   - 全文（去除 markdown 後各段字數總和）不超過 4,000 字：納入全部段落。
   - 超過 4,000 字：候選順序為所有命中段（依 BM25 排名），接著是第一命中段的後一段、前一段，第二命中段的後一段、前一段，第三命中段的後一段、前一段。依序嘗試，已放過的略過；放入後總字數會超過 4,000 的略過，並**繼續嘗試下一個候選**。
   - 第一個命中段本身超過 4,000 字時，截到 4,000 字再附 `…`，且只放這一段。`…` 不計入上限。
3. 第 3 名之後：維持前 3 段、每段截到 1,200 字。
4. `chunk_indexes` 與 `chunk_texts` 的順序：命中段在前並依 BM25 排名，其餘依段落順序。`chunk_index` 仍等於第一個命中段，引用連結不變。
5. 提示詞內，第 1、2 名文章的段落改依原文順序排列。
6. citation 新增 `matched_chunk_count`（預設 0），表示 `chunk_texts` 前幾段是命中段。前端引用欄只顯示命中段；補充段不列為引用條文。若只取前 3 段，15 題的 30 個前兩名引用中有 8 個會誤列補充段。放不進 4,000 字的命中段沒有送給 LLM，也不顯示。
7. 前後段與全文以命中段的 rowid 往兩側讀取，遇到不同 `article_id` 即停。匯入時同一篇的段落連續寫入（兩個運行中的資料庫共 11,879 篇，無例外）；`article_id` 在 FTS 表沒有索引，直接以它篩選會掃整張表（12.4 萬段實測 249 ms，rowid 讀取 0.4 ms）。

快取鍵加入 `prompt_revision`（常數 `ASK_PROMPT_REVISION = 2`，定義在 `ask/__init__.py`）。問答快取保留 30 天，沒有這一步，已快取的「資料中未提及」會繼續回放。這取代「單輪問題的快取鍵與 0.5.x 相同」的既有要求。

### D6：轉繁模式改為可選

| 方案 | 優點 | 缺點 |
|------|------|------|
| **A. 新變數 `WENJI_LLM_OUTPUT_ZH`，值為 `tw` 或 `twp`；舊變數不變（採用）** | 名稱符合行為；既有部署不受影響 | 兩個變數並存 |
| B. 舊變數 `WENJI_LLM_OUTPUT_S2TWP` 直接改用 `s2tw` | 不增加變數 | 名稱與行為不符；改變既有部署的輸出 |
| C. 只轉換偵測到簡體的片段 | 對繁體零影響 | 「后」「里」「干」等繁簡同形字無法可靠判斷 |

- `tw`：OpenCC `s2tw`，另外保留原文的「台」。逐字比對轉換前後，原字為「台」、結果為「臺」的位置還原為「台」。機構名稱與地名常用「台」，不應被改寫。轉換前後長度不同時無法逐字比對，直接採用轉換結果。
- `twp`：與 `WENJI_LLM_OUTPUT_S2TWP=1` 相同，沿用現有的 `to_traditional` 函式。`tw` 使用新函式 `to_traditional_keep_wording`。
- 兩個變數都設時，以 `WENJI_LLM_OUTPUT_ZH` 為準。值不是 `tw` 或 `twp` 時，記 warning 並忽略該變數，改看舊變數。

### D7：設定教學獨立成一份中文文件

| 方案 | 優點 | 缺點 |
|------|------|------|
| **A. 新增 `docs/llm-providers.md`，中文（採用）** | 目標讀者是中文組織的管理者，可一路照做 | 多一份文件 |
| B. 寫進 `docs/deployment.md` | 集中 | 該檔為英文維運參考，步驟式教學會讓它失焦 |
| C. 寫進 README | 最容易看到 | README 需保持精簡 |

內容：申請 Cloudflare token 的步驟、主力與備援的完整環境變數、以 `wenji doctor --llm` 驗證、免費額度與用完時的行為、資料會送往哪些供應商、查詢紀錄的開啟與查閱。額度與模型名稱標註查證日期，並說明模型下架時如何更換。README 只加一行連結。

## Risks

| # | 風險 | 對策 |
|---|------|------|
| R1 | 提示詞變長，免費額度可服務的題數下降：依 Phase 1 的 15 題實測用量，Cloudflare 每題 29.0 → 41.6 neurons，每日約 340 → 240 題；Groq 每題 4,123 tokens，每日約 49 題；實測每分鐘上限為 7,000 個輸入 tokens，只夠 1–2 題 | 教學寫明；以供應商回傳的 `usage` 實測後更新文件（task 6.5） |
| R2 | 提示詞變長使原本答對的題目變差 | G4 前後對照：同一批題目、同一模型；任一題由對變錯就不採用（task 1.7） |
| R3 | 非串流請求最長約等 60 秒，追問約 120 秒；串流沒有總時長上限 | 冷卻機制讓後續請求直接走可用的一家；D2 確保不擋搜尋 |
| R4 | 使用者在問題中輸入個資 | 頁面告知、500 字上限、90 天刪除、檔案 0600；教學提醒管理者 |
| R5 | `/healthz` 對外公開，洩漏內部資訊 | 只輸出角色、原因分類與時間；測試斷言不含網址、模型名稱、金鑰 |
| R6 | 備援供應商的資料政策與主力不同 | 不設就不會啟用；教學要求先確認資料可送往該供應商 |
| R7 | 長文章語料（單篇數萬字）的餵入效果未知 | 4,000 字上限控制用量；上線前以長文章語料抽 5 題做前後對照（task 6.3） |
