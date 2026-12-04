"""LINE bot：收到文字訊息後，交給 Claude 產生回覆。"""

import logging
import os
from collections import defaultdict, deque

import anthropic
from dotenv import load_dotenv
from flask import Flask, abort, request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent

load_dotenv()

logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)

LINE_CHANNEL_SECRET = os.environ["LINE_CHANNEL_SECRET"]
LINE_CHANNEL_ACCESS_TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "你是一個友善的 LINE 聊天助理。請用繁體中文回答，"
    "回覆精簡、口語化，適合在手機聊天室閱讀，避免使用 Markdown 標題與表格。",
)
# 每個聊天室保留的最近訊息數（user + assistant 各算一則）
MAX_HISTORY = int(os.environ.get("MAX_HISTORY", "20"))
# LINE 單則文字訊息上限為 5000 字
LINE_TEXT_LIMIT = 5000

app = Flask(__name__)
handler = WebhookHandler(LINE_CHANNEL_SECRET)
line_config = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
# 從環境變數 ANTHROPIC_API_KEY 讀取金鑰。
# 若金鑰沒有綁定工作區（例如 sk-ant-usr- 開頭的使用者金鑰），
# 需設定 ANTHROPIC_WORKSPACE_ID，每個請求都會帶上 anthropic-workspace-id header。
ANTHROPIC_WORKSPACE_ID = os.environ.get("ANTHROPIC_WORKSPACE_ID", "").strip()
claude = anthropic.Anthropic(
    default_headers=(
        {"anthropic-workspace-id": ANTHROPIC_WORKSPACE_ID}
        if ANTHROPIC_WORKSPACE_ID
        else None
    )
)

# 對話紀錄存在記憶體：重新啟動（例如 Render 免費方案休眠）後會清空
histories: dict[str, deque] = defaultdict(lambda: deque(maxlen=MAX_HISTORY))


def chat_id_of(event: MessageEvent) -> str:
    """一對一用 userId，群組／多人聊天室用 groupId / roomId。"""
    source = event.source
    return (
        getattr(source, "group_id", None)
        or getattr(source, "room_id", None)
        or getattr(source, "user_id", None)
        or "unknown"
    )


def ask_claude(chat_id: str, user_text: str) -> str:
    history = histories[chat_id]
    messages = list(history) + [{"role": "user", "content": user_text}]
    # 截掉後第一則必須是 user
    while messages and messages[0]["role"] != "user":
        messages.pop(0)

    try:
        response = claude.beta.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=4000,
            system=SYSTEM_PROMPT,
            messages=messages,
            # 聊天用低 effort：回得快，LINE 的 reply token 有時效
            output_config={"effort": "low"},
            # 若主模型因安全分類拒答，伺服器端自動改用備援模型
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.RateLimitError:
        log.warning("Claude rate limited")
        return "目前使用的人比較多，請稍後再試一次 🙏"
    except anthropic.APIStatusError as e:
        log.error("Claude API error %s: %s", e.status_code, e.message)
        return "抱歉，AI 暫時無法回應，請稍後再試。"
    except anthropic.APIConnectionError:
        log.error("Claude connection error")
        return "抱歉，連線 AI 服務失敗，請稍後再試。"

    if response.stop_reason == "refusal":
        return "抱歉，這個問題我沒辦法回答。"

    reply = "".join(b.text for b in response.content if b.type == "text").strip()
    if not reply:
        reply = "（沒有產生回覆，請換個說法再試一次）"

    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": reply})
    return reply


@app.get("/")
def health():
    return "ok"


@app.post("/callback")
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return "OK"


@handler.add(MessageEvent, message=TextMessageContent)
def handle_text(event: MessageEvent):
    text = event.message.text.strip()
    chat_id = chat_id_of(event)

    if text in ("/reset", "重新開始"):
        histories.pop(chat_id, None)
        reply = "好的，已清除對話紀錄，我們重新開始吧！"
    else:
        reply = ask_claude(chat_id, text)

    with ApiClient(line_config) as api_client:
        MessagingApi(api_client).reply_message(
            ReplyMessageRequest(
                reply_token=event.reply_token,
                messages=[TextMessage(text=reply[:LINE_TEXT_LIMIT])],
            )
        )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
