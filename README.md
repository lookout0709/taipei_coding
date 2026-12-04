# taipei_coding

用 Python（Flask）寫的 LINE bot，收到文字訊息後交給 Claude 產生回覆，部署在 Render。

## 檔案

| 檔案 | 用途 |
|---|---|
| `app.py` | Webhook（`/callback`）、呼叫 Claude、回覆 LINE |
| `requirements.txt` | Python 套件 |
| `render.yaml` | Render 部署設定 |
| `.env.example` | 環境變數範本 |

## 功能

- 每個聊天室（一對一／群組）各自記住最近 20 則對話（存在記憶體，重新啟動會清空）
- 傳「重新開始」或 `/reset` 清除對話紀錄（群組裡要先呼叫 bot，例如「小妹 重新開始」）
- **看圖**：一對一傳圖片會直接描述或解題；群組裡先傳圖，再呼叫 bot 一起處理（圖片保留 10 分鐘）
- **網路搜尋**：需要最新資訊時 Claude 會自己上網查，並附上來源（`ENABLE_WEB_SEARCH=false` 可關閉）
- **群組**：只有被 @ 提到，或訊息以「小妹」「帥小妹」開頭時才回（可用 `BOT_PREFIXES` 修改，逗號分隔）
- 預設模型 `claude-opus-5-5`，可用環境變數 `CLAUDE_MODEL` 更換
- 收到訊息後先回 200 給 LINE、在背景處理；處理太久導致 reply token 失效時改用 push 傳送（會計入 LINE 每月訊息額度）

## 1. 準備金鑰

1. **LINE**：到 [LINE Developers Console](https://developers.line.biz/console/) 建立 Provider → Messaging API channel
   - Basic settings 頁取得 **Channel secret**
   - Messaging API 頁產生 **Channel access token (long-lived)**
   - 在 [LINE Official Account Manager](https://manager.line.biz/) 關閉「自動回應訊息」，開啟 Webhook
2. **Claude**：到 [Claude Console](https://platform.claude.com/) 建立 API key

## 2. 本機測試

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 填入三個金鑰
python app.py          # 跑在 http://localhost:5000
```

另開終端機用 ngrok 取得公開 HTTPS 網址：

```bash
ngrok http 5000
```

把 `https://xxxx.ngrok-free.app/callback` 填到 LINE Console 的 Webhook URL，按 Verify。

## 3. 部署到 Render

1. 把專案推到 GitHub
2. Render → New → Blueprint → 選這個 repo（會讀 `render.yaml`）
3. 填入 `LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`、`ANTHROPIC_API_KEY`；若金鑰是 `sk-ant-usr-` 開頭，另外填 `ANTHROPIC_WORKSPACE_ID`（Console → 設定 → 工作區的 ID，例如 Default 的 `wrkspc_...`）
4. 部署完成後，Webhook URL 改成 `https://<你的服務>.onrender.com/callback`

> **注意**：Render 免費方案閒置 15 分鐘會休眠，喚醒要數十秒，第一則訊息可能來不及回覆，對話紀錄也會清空。正式使用建議升級付費方案，或之後改用資料庫存對話。
