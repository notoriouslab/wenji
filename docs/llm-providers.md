# LLM 設定教學：Cloudflare 主力、Groq 備援

wenji 不接 LLM 也能搜尋。接上之後，可以用一般問句提問，由 LLM 依照找到的條文整理答案。這份教學使用兩家的免費方案，預算有限的組織也能使用。

需要 wenji 0.7.0 以上，以及一個已經建好的資料庫。額度、模型與政策的查證日期都是 **2026-12-27**，之後可能變動，請以各家官網為準。

## 先決定：資料可以送出去嗎？

提問時，**問題和找到的條文內容**會送到 LLM 供應商。追問時，前幾輪對話也會一起送出。搜尋和建立索引則完全在自己的主機上執行。

| 供應商 | 官方說明 |
|---|---|
| Cloudflare Workers AI | 不保留一般請求的輸入與輸出，不用來訓練模型（[資料政策](https://developers.cloudflare.com/workers-ai/platform/data-usage/)） |
| Groq | 預設不保留；排查故障或調查濫用時，可能保留最多 30 天，存放在美國。可在[資料設定頁](https://console.groq.com/settings/data-controls)開啟 Zero Data Retention 停用（[資料政策](https://console.groq.com/docs/your-data)） |

如果條文不適合送給其中一家，就不要設定那一家。沒有設定備援時，wenji 只會使用主力。

## 1. 申請 Cloudflare（主力）

1. 註冊並登入 [Cloudflare](https://dash.cloudflare.com/)，進入 **Workers AI** 頁面。
2. 選 **Use REST API**，再選 **Create a Workers AI API Token**。
3. 權限維持預先填好的 Workers AI（Read 與 Edit），建立後複製 token。token 只會顯示一次。
4. 在同一頁複製 **Account ID**。

## 2. 申請 Groq（備援，可省略）

1. 註冊並登入 [Groq Console](https://console.groq.com/)。
2. 在 **API Keys** 頁面建立金鑰並複製。
3. 建議到[資料設定頁](https://console.groq.com/settings/data-controls)開啟 Zero Data Retention。

## 3. 寫入設定檔

先安裝繁體中文輸出需要的選用套件。少了它，下面的 `WENJI_LLM_OUTPUT_ZH` 會讓每次問答都只列出條文、沒有答案：

```bash
pip install 'wenji[s2twp]'
```

接著在 wenji 的工作目錄建立 `.env`，換掉三個 `<...>`。JSON 外面的單引號要保留。

```bash
# 主力：Cloudflare
WENJI_LLM_BASE_URL=https://api.cloudflare.com/client/v4/accounts/<Account ID>/ai/v1
WENJI_LLM_API_KEY=<Cloudflare token>
WENJI_LLM_MODEL=@cf/google/gemma-4-26b-a4b-it
WENJI_LLM_EXTRA_BODY='{"chat_template_kwargs": {"enable_thinking": false}}'

# 備援：Groq（不需要備援就刪掉這四行）
WENJI_LLM_FALLBACK_BASE_URL=https://api.groq.com/openai/v1
WENJI_LLM_FALLBACK_API_KEY=<Groq API key>
WENJI_LLM_FALLBACK_MODEL=qwen/qwen3.8-27b
WENJI_LLM_FALLBACK_EXTRA_BODY='{"reasoning_effort": "none"}'

# 兩家共用
WENJI_LLM_TIMEOUT=15
WENJI_LLM_OUTPUT_ZH=tw
```

最後限制只有自己能讀取這個檔案，也不要把它放進版本控制：

```bash
chmod 600 .env
```

- 兩個 `EXTRA_BODY` 都是關閉模型的「推理」階段。不關的話，Gemma 4 的回答時間會從幾秒變成約半分鐘。
- `WENJI_LLM_TIMEOUT` 是等多久沒有回應就換備援（秒，最多 30）。正常回答通常在 8 秒內完成；設太長，主力變慢時使用者就要多等。
- `WENJI_LLM_OUTPUT_ZH` 確保輸出是繁體中文：
  - `tw`：只換字，不換詞，保留原文的「台」。規章、公文請用這個。
  - `twp`：連用詞一起改成台灣資訊用語，會把「證明文件」變成「證明檔案」、「申請程序」變成「申請程式」。

## 4. 驗證

```bash
set -a; . ./.env; set +a
wenji doctor --db wenji.db --llm
```

`--llm` 會向每一家送出一個很短的問題。看到兩行 `OK` 就完成了：

```text
LLM:
  primary (@cf/google/gemma-4-26b-a4b-it): OK (0.5s)
  backup (qwen/qwen3.8-27b): OK (0.4s)
```

失敗時，括號裡是原因：

| 原因 | 處理方式 |
|---|---|
| `auth` | 金鑰錯誤、過期，或權限不足 |
| `model_unavailable` | 模型已下架，見下方「更換模型」 |
| `rejected` | 請求被拒絕。先檢查模型名稱和 Account ID，再檢查 `EXTRA_BODY` |
| `rate_limited` | 額度用完或太頻繁，稍後再試 |
| `timeout`、`network`、`server_error` | 連線或供應商暫時有問題，稍後再試 |
| `bad_response` | 有回應但沒有內容，可能是推理沒有關閉 |
| `output_conversion` | 沒有安裝轉繁套件，執行 `pip install 'wenji[s2twp]'` |

如果顯示 `LLM: not configured`，表示 `.env` 沒有載入，或主力的三個必要設定不完整。

最後在同一個終端機啟動網站，到 `/ask` 頁面問一題：

```bash
wenji serve --db wenji.db
```

## 免費額度與用完時的行為

| | Cloudflare | Groq（`qwen/qwen3.8-27b`） |
|---|---|---|
| 免費額度 | 每日 10,000 neurons，台灣時間早上 8 點重置 | 每日 100 次、200,000 tokens；每分鐘 10 次、8,000 tokens |
| 大約可答 | 每日約 240 題 | 每日約 49 題，**每分鐘只有 1–2 題** |

可答題數以一份約 50 篇的規章資料庫實測換算。文章越長，每題用量越多：在一個約 12,000 篇的長文章資料庫，用量較高的問題換算下來，Cloudflare 每日約 150 題。同一個帳號下的所有網站共用額度，問過的相同問題會直接使用快取，不耗額度。

- **主力失敗**：自動改用備援，並在一段時間內優先使用備援，之後再試主力。
- **兩家都失敗**：仍會列出找到的條文，只是沒有整理好的答案。搜尋不受影響。
- **不會自動扣款**：Cloudflare 免費方案（Workers Free）額度用完時，請求會失敗；付費方案（Workers Paid）超出後則會計費。

備援的額度很小，只適合短暫故障時應急，不能長期代替主力。

## 平時如何檢查

`/healthz` 會顯示目前由哪一家回答，以及最近一次失敗的原因。它不會呼叫 LLM，可以放心定期查詢：

```bash
curl -s http://127.0.0.1:8000/healthz
```

`active` 是 `backup` 時，代表主力最近失敗過，請看 `last_failure` 的原因。

wenji 目前不會主動通知。建議定期執行 `wenji doctor --llm`，任何一家失敗時，結束代碼是 1，可以搭配排程使用。

## 更換模型

供應商會不定期下架模型。Groq 把 `qwen/qwen3.8-27b` 列為**預覽版**，可能在短時間內停用。看到 `model_unavailable` 時：

1. 到 [Cloudflare 模型列表](https://developers.cloudflare.com/workers-ai/models/)或 [Groq 模型列表](https://console.groq.com/docs/models)挑選新模型。
2. 修改 `.env` 的 `MODEL`。各模型關閉推理的寫法不同，請一併確認 `EXTRA_BODY`。
3. 重新執行 `wenji doctor --llm`，再重新啟動網站。
4. 用幾個已經知道答案的問題試問，確認數字正確。模型能回應，不代表答得對。

## 查詢紀錄（選用）

想知道哪些問題答不好，可以開啟查詢紀錄。預設關閉。

```bash
WENJI_QUERY_LOG_DB=/path/to/queries.db   # 不可和語料資料庫同一個檔案
WENJI_QUERY_LOG_DAYS=90                  # 保留天數，1–365
```

- **會記錄**：問題（前 500 字）、時間、命中的文章、結果。
- **不會記錄**：IP、登入身分、對話歷史、答案內容。
- 開啟後，首頁、搜尋結果頁和問答頁會自動顯示告知，無法單獨關閉。
- 過期紀錄會自動刪除。檔案只有執行網站的帳號能讀寫。

使用者仍可能在問題裡寫下姓名或電話，因此請限制能讀取這個檔案的人，備份也要比照處理。wenji 自己的存取日誌會自動去掉問題內容，但前面的反向代理（nginx、Cloudflare Tunnel 等）可能另外記錄網址，請自行確認。

找出最近沒有答好的問題：

```bash
sqlite3 /path/to/queries.db "
  SELECT ts, outcome, question FROM query_log
  WHERE outcome IN ('no_results', 'not_mentioned', 'llm_failed')
  ORDER BY id DESC LIMIT 50;"
```

| `outcome` | 意思 |
|---|---|
| `answered` | 有回答（不保證正確） |
| `not_mentioned` | 找到文章，但 LLM 表示資料中沒有提到；一次問多件事時，可能只有其中一件沒答到 |
| `no_results` | 沒有找到任何文章 |
| `llm_failed` | LLM 失敗，只列出條文 |
| `interrupted` | 使用者在回答完成前離開 |
| `results` | 一般搜尋，有找到文章 |
