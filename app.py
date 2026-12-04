"""LINE bot：收到文字或圖片後，交給 Claude 產生回覆（可上網搜尋）。

- 一對一聊天：每則文字都回；傳圖片會直接描述或解題。
- 群組／多人聊天室：只有被 @ 提到，或訊息以 BOT_PREFIXES 開頭時才回。
  群組裡傳的圖片會先記住，下一次有人呼叫 bot 時一起交給 Claude。
"""

import base64
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from zoneinfo import ZoneInfo

import anthropic
from dotenv import load_dotenv
from flask import Flask, abort, request
from linebot.v3 import WebhookParser
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    ApiException,
    Configuration,
    MessagingApi,
    MessagingApiBlob,
    PushMessageRequest,
    ReplyMessageRequest,
    ShowLoadingAnimationRequest,
    TextMessage,
)
from linebot.v3.webhooks import (
    ImageMessageContent,
    MessageEvent,
    TextMessageContent,
)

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
# 群組裡用這些開頭呼叫 bot（逗號分隔），例如「小妹，今天天氣如何」
BOT_PREFIXES = [
    p.strip()
    for p in os.environ.get("BOT_PREFIXES", "小妹,帥小妹").split(",")
    if p.strip()
]
# 每個聊天室保留的最近訊息數（user + assistant 各算一則）
MAX_HISTORY = int(os.environ.get("MAX_HISTORY", "20"))
# 群組裡的圖片保留多久（秒），等人呼叫 bot 時一起處理
PENDING_IMAGE_TTL = 10 * 60
# 是否開放網路搜尋（每次搜尋另計費用）
ENABLE_WEB_SEARCH = os.environ.get("ENABLE_WEB_SEARCH", "true").lower() != "false"
# LINE 單則文字訊息上限為 5000 字
LINE_TEXT_LIMIT = 5000
# Claude 單張圖片上限 5 MB
MAX_IMAGE_BYTES = 5 * 1024 * 1024
TAIPEI = ZoneInfo("Asia/Taipei")
RESET_WORDS = ("/reset", "重新開始")
IMAGE_PLACEHOLDER = "[圖片]"
DEFAULT_IMAGE_QUESTION = "請描述這張圖片；如果是題目，請解題並說明步驟。"

app = Flask(__name__)
parser = WebhookParser(LINE_CHANNEL_SECRET)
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

WEB_SEARCH_TOOL = {
    "type": "web_search_20260209",
    "name": "web_search",
    "max_uses": 3,
    "user_location": {
        "type": "approximate",
        "city": "Taipei",
        "country": "TW",
        "timezone": "Asia/Taipei",
    },
}

# 以下狀態都存在記憶體：重新啟動（例如 Render 免費方案休眠）後會清空
histories: dict[str, deque] = defaultdict(lambda: deque(maxlen=MAX_HISTORY))
# 同一個聊天室的訊息依序處理，避免回覆順序錯亂
chat_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
# 群組裡最近一張還沒處理的圖片：chat_id -> (時間, image block)
pending_images: dict[str, tuple[float, dict]] = {}
# 群組成員顯示名稱快取：(chat_id, user_id) -> 名稱
name_cache: dict[tuple[str, str], str] = {}


# ---------- LINE 相關 ----------


def chat_info(event: MessageEvent) -> tuple[str, bool]:
    """回傳 (chat_id, 是否為群組)。一對一用 userId，群組／多人聊天室用 groupId / roomId。"""
    source = event.source
    group_id = getattr(source, "group_id", None) or getattr(source, "room_id", None)
    if group_id:
        return group_id, True
    return getattr(source, "user_id", None) or "unknown", False


def speaker_name(api: MessagingApi, event: MessageEvent) -> str:
    """取得群組裡發話者的顯示名稱；拿不到就用「某位成員」。"""
    source = event.source
    user_id = getattr(source, "user_id", None)
    chat_id, _ = chat_info(event)
    if not user_id:
        return "某位成員"
    key = (chat_id, user_id)
    if key not in name_cache:
        try:
            if getattr(source, "group_id", None):
                profile = api.get_group_member_profile(source.group_id, user_id)
            else:
                profile = api.get_room_member_profile(source.room_id, user_id)
            name_cache[key] = profile.display_name
        except ApiException as e:
            log.warning("get member profile failed: %s", e.status)
            return "某位成員"
    return name_cache[key]


def show_loading(api: MessagingApi, event: MessageEvent) -> None:
    """一對一聊天時顯示「輸入中」動畫（群組不支援）。"""
    user_id = getattr(event.source, "user_id", None)
    if not user_id:
        return
    try:
        api.show_loading_animation(
            ShowLoadingAnimationRequest(chat_id=user_id, loading_seconds=60)
        )
    except ApiException as e:
        log.warning("loading animation failed: %s", e.status)


def send(api: MessagingApi, event: MessageEvent, text: str) -> None:
    """優先用 reply（免費）；reply token 過期時改用 push（會計入每月訊息額度）。"""
    message = TextMessage(text=text[:LINE_TEXT_LIMIT])
    try:
        api.reply_message(
            ReplyMessageRequest(reply_token=event.reply_token, messages=[message])
        )
        return
    except ApiException as e:
        log.warning("reply failed (%s), falling back to push", e.status)
    chat_id, _ = chat_info(event)
    try:
        api.push_message(PushMessageRequest(to=chat_id, messages=[message]))
    except ApiException as e:
        log.error("push failed: %s %s", e.status, e.body)


def download_image(event: MessageEvent) -> dict | None:
    """下載 LINE 圖片並轉成 Claude 的 image block。"""
    with ApiClient(line_config) as api_client:
        data = bytes(MessagingApiBlob(api_client).get_message_content(event.message.id))
    if len(data) > MAX_IMAGE_BYTES:
        return None
    if data.startswith(b"\x89PNG"):
        media_type = "image/png"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        media_type = "image/gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        media_type = "image/webp"
    else:
        media_type = "image/jpeg"
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": base64.standard_b64encode(data).decode("ascii"),
        },
    }


def strip_trigger(message: TextMessageContent) -> tuple[bool, str]:
    """判斷群組訊息是否在呼叫 bot，並去掉 @提及 與呼叫用的開頭。"""
    text = message.text
    mentioned = False
    mention = getattr(message, "mention", None)
    if mention and mention.mentionees:
        # 從後面刪起，index 才不會跑掉
        for m in sorted(mention.mentionees, key=lambda m: m.index, reverse=True):
            if getattr(m, "is_self", False):
                mentioned = True
                text = text[: m.index] + text[m.index + m.length :]
    text = text.strip()
    if not mentioned:
        for prefix in sorted(BOT_PREFIXES, key=len, reverse=True):
            if text.startswith(prefix):
                text = text[len(prefix) :]
                mentioned = True
                break
    text = re.sub(r"^[\s,，:：、.。!！~～]+", "", text).strip()
    return mentioned, text


# ---------- Claude 相關 ----------


def build_system_prompt(is_group: bool) -> str:
    now = datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M（%A）")
    parts = [SYSTEM_PROMPT, f"現在是台灣時間 {now}。"]
    if ENABLE_WEB_SEARCH:
        parts.append(
            "遇到需要最新資訊的問題（新聞、天氣、股價、營業時間、近期活動等），"
            "請使用網路搜尋，並在回答最後簡短列出資料來源網站名稱。"
        )
    if is_group:
        parts.append(
            "這是多人的 LINE 群組，使用者訊息開頭的「名字：」是發話者的名稱。"
            "回答時針對呼叫你的人，必要時可稱呼對方名字。"
        )
    return "\n".join(parts)


def forget_old_images(history: deque) -> None:
    """只保留最新一張圖，舊的圖片改成文字佔位，避免每次重送大量圖片。"""
    for i, msg in enumerate(history):
        content = msg["content"]
        if isinstance(content, list) and any(b.get("type") == "image" for b in content):
            texts = [b["text"] for b in content if b.get("type") == "text"]
            history[i] = {
                "role": msg["role"],
                "content": " ".join([IMAGE_PLACEHOLDER, *texts]),
            }


def ask_claude(chat_id: str, user_content, is_group: bool, has_image: bool) -> str:
    history = histories[chat_id]
    messages = list(history) + [{"role": "user", "content": user_content}]
    # 截掉後第一則必須是 user
    while messages and messages[0]["role"] != "user":
        messages.pop(0)

    kwargs = dict(
        model=CLAUDE_MODEL,
        max_tokens=8000,
        system=build_system_prompt(is_group),
        # 聊天用低 effort 回得快；看圖解題用 medium 想得比較仔細
        output_config={"effort": "medium" if has_image else "low"},
        # 若主模型因安全分類拒答，伺服器端自動改用備援模型
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if ENABLE_WEB_SEARCH:
        kwargs["tools"] = [WEB_SEARCH_TOOL]

    try:
        response = claude.beta.messages.create(messages=messages, **kwargs)
        # 搜尋太多輪時伺服器會暫停，把暫停的回合送回去讓它接著做
        for _ in range(3):
            if response.stop_reason != "pause_turn":
                break
            messages = messages + [{"role": "assistant", "content": response.content}]
            response = claude.beta.messages.create(messages=messages, **kwargs)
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

    forget_old_images(history)
    history.append({"role": "user", "content": user_content})
    history.append({"role": "assistant", "content": reply})
    return reply


# ---------- 事件處理 ----------


def handle_text(api: MessagingApi, event: MessageEvent) -> None:
    chat_id, is_group = chat_info(event)

    if is_group:
        called, text = strip_trigger(event.message)
        if not called:
            return  # 群組裡沒叫 bot 就不回
    else:
        text = event.message.text.strip()
        show_loading(api, event)

    if text in RESET_WORDS:
        histories.pop(chat_id, None)
        pending_images.pop(chat_id, None)
        send(api, event, "好的，已清除對話紀錄，我們重新開始吧！")
        return

    image = None
    if is_group and chat_id in pending_images:
        saved_at, block = pending_images.pop(chat_id)
        if time.time() - saved_at <= PENDING_IMAGE_TTL:
            image = block

    if not text:
        if not image:
            send(api, event, "叫我嗎？請在後面加上你想問的問題 😊")
            return
        text = DEFAULT_IMAGE_QUESTION

    if is_group:
        text = f"{speaker_name(api, event)}：{text}"

    content = [image, {"type": "text", "text": text}] if image else text
    send(api, event, ask_claude(chat_id, content, is_group, has_image=bool(image)))


def handle_image(api: MessagingApi, event: MessageEvent) -> None:
    chat_id, is_group = chat_info(event)
    if not is_group:
        show_loading(api, event)

    try:
        image = download_image(event)
    except ApiException as e:
        log.error("download image failed: %s", e.status)
        if not is_group:
            send(api, event, "抱歉，圖片下載失敗，請再傳一次。")
        return

    if image is None:
        if not is_group:
            send(api, event, "圖片太大了（超過 5 MB），請換一張小一點的圖。")
        return

    if is_group:
        # 群組裡先記住，等有人呼叫 bot 時再一起處理
        pending_images[chat_id] = (time.time(), image)
        return

    content = [image, {"type": "text", "text": DEFAULT_IMAGE_QUESTION}]
    send(api, event, ask_claude(chat_id, content, is_group=False, has_image=True))


def process_events(events) -> None:
    with ApiClient(line_config) as api_client:
        api = MessagingApi(api_client)
        for event in events:
            if not isinstance(event, MessageEvent):
                continue
            if getattr(getattr(event, "delivery_context", None), "is_redelivery", False):
                continue  # LINE 重送的事件已處理過，避免重複回覆
            chat_id, _ = chat_info(event)
            try:
                with chat_locks[chat_id]:
                    if isinstance(event.message, TextMessageContent):
                        handle_text(api, event)
                    elif isinstance(event.message, ImageMessageContent):
                        handle_image(api, event)
            except Exception:
                log.exception("failed to handle event")


@app.get("/")
def health():
    return "ok"


@app.post("/callback")
def callback():
    signature = request.headers.get("X-Line-Signature", "")
    body = request.get_data(as_text=True)
    try:
        events = parser.parse(body, signature)
    except InvalidSignatureError:
        abort(400)
    # 搜尋或看圖可能要幾十秒；先回 200 給 LINE，在背景處理，避免 LINE 判定逾時而重送
    threading.Thread(target=process_events, args=(events,), daemon=True).start()
    return "OK"


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
