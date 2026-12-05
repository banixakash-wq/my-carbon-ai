import os
import sys
import time
import mimetypes
from pathlib import Path
from collections import deque, defaultdict
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, BackgroundTasks, HTTPException
from fastapi.responses import PlainTextResponse

from carbon_engine import (
    get_secret,
    cloud_sync,
    load_user_state,
    save_user_state,
    extract_office_text,
    save_uploaded_blob,
    run_chat_turn_sync,
)

# এনভায়রনমেন্ট কনফিগ
TELEGRAM_BOT_TOKEN = get_secret("TELEGRAM_BOT_TOKEN")
TELEGRAM_ADMIN_IDS = {
    x.strip() for x in get_secret("TELEGRAM_ADMIN_IDS").split(",") if x.strip()
}

WHATSAPP_ACCESS_TOKEN = get_secret("WHATSAPP_ACCESS_TOKEN")
WHATSAPP_PHONE_NUMBER_ID = get_secret("WHATSAPP_PHONE_NUMBER_ID")
WHATSAPP_VERIFY_TOKEN = get_secret("WHATSAPP_VERIFY_TOKEN", "carbon_verify_123")
WHATSAPP_ADMIN_NUMBERS = {
    x.strip() for x in get_secret("WHATSAPP_ADMIN_NUMBERS").split(",") if x.strip()
}

WEBHOOK_BASE_URL = (
    get_secret("WEBHOOK_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")
).rstrip("/")

# ডুপ্লিকেট মেসেজ ও স্প্যাম প্রতিরোধ (In-Memory Bounded Cache)
PROCESSED_IDS_QUEUE = deque(maxlen=1000)
PROCESSED_IDS_SET: set[str] = set()
RATE_LIMIT_TRACKER: dict[str, list[float]] = defaultdict(list)
MAX_REQ_PER_MIN = 10


def is_duplicate(event_id: str) -> bool:
    if event_id in PROCESSED_IDS_SET:
        return True
    if len(PROCESSED_IDS_QUEUE) == PROCESSED_IDS_QUEUE.maxlen:
        oldest = PROCESSED_IDS_QUEUE.popleft()
        PROCESSED_IDS_SET.discard(oldest)
    PROCESSED_IDS_QUEUE.append(event_id)
    PROCESSED_IDS_SET.add(event_id)
    return False


def is_rate_limited(user_key: str, is_admin: bool) -> bool:
    if is_admin:
        return False
    now = time.time()
    recent = [t for t in RATE_LIMIT_TRACKER[user_key] if now - t < 60]
    RATE_LIMIT_TRACKER[user_key] = recent
    if len(recent) >= MAX_REQ_PER_MIN:
        return True
    recent.append(now)
    return False


def split_message(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts = []
    while text:
        if len(text) <= limit:
            parts.append(text)
            break
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return parts


def handle_common_command(text: str, user_key: str, state: dict) -> str | None:
    cmd = text.strip()
    low = cmd.lower()
    if low in ("/start", "/help"):
        return (
            "🧠 **Carbon AI Pro** (RDBrothers)\n\n"
            "যেকোনো প্রশ্ন, ছবি, ভয়েস নোট, PDF, DOCX বা Excel পাঠাও!\n\n"
            "কমান্ড তালিকা:\n"
            "• `/new` — নতুন চ্যাট শুরু\n"
            "• `/temp` — টেম্পোরারি চ্যাট অন/অফ\n"
            "• `/memory` — সেভ করা মেমোরি দেখা\n"
            "• `/tts` — বাংলা ভয়েস রিপ্লাই অন/অফ\n"
            "• `/model gemini-3.0-flash` — মডেল পরিবর্তন"
        )
    if low == "/new":
        state["messages"] = []
        state["temp_chat"] = False
        save_user_state(user_key, state)
        return "✅ নতুন চ্যাট শুরু হয়েছে!"
    if low == "/temp":
        state["temp_chat"] = not state.get("temp_chat", False)
        state["messages"] = []
        save_user_state(user_key, state)
        status = "চালু" if state["temp_chat"] else "বন্ধ"
        return f"🕵️ টেম্পোরারি চ্যাট এখন **{status}** আছে।"
    if low == "/tts":
        state["tts_enabled"] = not state.get("tts_enabled", False)
        save_user_state(user_key, state)
        status = "চালু" if state["tts_enabled"] else "বন্ধ"
        return f"🔊 বাংলা ভয়েস রিপ্লাই এখন **{status}** আছে।"
    if low == "/memory":
        facts = state.get("memory", {}).get("facts", [])
        if not facts:
            return "🧠 এখনো কোনো স্থায়ী মেমোরি সেভ নেই।"
        return "🧠 **তোমার সেভ করা মেমোরি:**\n" + "\n".join(f"- {f}" for f in facts)
    if low.startswith("/model "):
        new_model = cmd.split(" ", 1)[1].strip()
        if new_model:
            state["model"] = new_model
            save_user_state(user_key, state)
            return f"🤖 মডেল সেট হয়েছে: `{new_model}`"
    return None


def _find_latest_image(messages: list) -> str | None:
    for prev in reversed(messages):
        for m in prev.get("media", []):
            if m.get("mime_type", "").startswith("image/") and os.path.exists(m["path"]):
                return m["path"]
    return None


# =========================================================
# TELEGRAM BOT HANDLERS
# =========================================================
def tg_api(method: str) -> str:
    return f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"


def tg_download_file(file_id: str, fallback_name: str) -> tuple[bytes, str] | None:
    try:
        r = httpx.get(tg_api("getFile"), params={"file_id": file_id}, timeout=15.0)
        data = r.json()
        if not data.get("ok"):
            return None
        file_path = data["result"]["file_path"]
        dl = httpx.get(
            f"https://api.telegram.org/file/bot{TELEGRAM_BOT_TOKEN}/{file_path}", timeout=30.0
        )
        fname = os.path.basename(file_path) or fallback_name
        return dl.content, fname
    except Exception:
        return None


def tg_send_text(chat_id: int, text: str) -> None:
    for part in split_message(text, 3900):
        res = httpx.post(
            tg_api("sendMessage"),
            json={"chat_id": chat_id, "text": part, "parse_mode": "Markdown"},
            timeout=20.0,
        )
        if res.status_code != 200:
            httpx.post(
                tg_api("sendMessage"),
                json={"chat_id": chat_id, "text": part},
                timeout=20.0,
            )


def tg_send_artifacts(chat_id: int, artifacts: list) -> None:
    for art in artifacts:
        atype = art.get("type")
        path = art.get("path")
        if not path or not os.path.exists(path):
            continue
        try:
            with open(path, "rb") as fh:
                if atype == "image":
                    httpx.post(
                        tg_api("sendPhoto"),
                        data={"chat_id": chat_id, "caption": art.get("caption", "")[:900]},
                        files={"photo": (os.path.basename(path), fh)},
                        timeout=45.0,
                    )
                elif atype == "video":
                    httpx.post(
                        tg_api("sendVideo"),
                        data={"chat_id": chat_id, "caption": art.get("caption", "")[:900]},
                        files={"video": (os.path.basename(path), fh)},
                        timeout=90.0,
                    )
                elif atype == "audio":
                    httpx.post(
                        tg_api("sendAudio"),
                        data={"chat_id": chat_id, "title": "Carbon AI Voice"},
                        files={"audio": (os.path.basename(path), fh)},
                        timeout=45.0,
                    )
                else:
                    httpx.post(
                        tg_api("sendDocument"),
                        data={"chat_id": chat_id},
                        files={"document": (os.path.basename(path), fh)},
                        timeout=45.0,
                    )
        except Exception:
            pass


def process_telegram_update(update: dict) -> None:
    msg = update.get("message")
    if not msg:
        return

    chat_id = msg["chat"]["id"]
    from_id = str(msg.get("from", {}).get("id", chat_id))
    user_key = f"tg_{from_id}"
    is_admin = from_id in TELEGRAM_ADMIN_IDS

    if is_rate_limited(user_key, is_admin):
        tg_send_text(chat_id, "⏳ একটু ধীরে প্রশ্ন করো—মিনিটে সর্বোচ্চ ১০টি মেসেজ পাঠানো যাবে।")
        return

    state = load_user_state(user_key)
    user_text = (msg.get("text") or msg.get("caption") or "").strip()

    if user_text.startswith("/"):
        cmd_reply = handle_common_command(user_text, user_key, state)
        if cmd_reply:
            tg_send_text(chat_id, cmd_reply)
            return

    httpx.post(
        tg_api("sendChatAction"),
        json={"chat_id": chat_id, "action": "typing"},
        timeout=10.0,
    )

    media_entries = []
    extracted_context = ""
    latest_image_path = None

    # ছবি
    if msg.get("photo"):
        file_id = msg["photo"][-1]["file_id"]
        got = tg_download_file(file_id, "photo.jpg")
        if got:
            raw, fname = got
            saved = save_uploaded_blob(raw, fname)
            media_entries.append({"path": saved, "mime_type": "image/jpeg"})
            latest_image_path = saved

    # ভয়েস নোট বা অডিও
    voice_obj = msg.get("voice") or msg.get("audio")
    if voice_obj:
        got = tg_download_file(voice_obj["file_id"], "voice.ogg")
        if got:
            raw, fname = got
            saved = save_uploaded_blob(raw, fname)
            mime = voice_obj.get("mime_type") or "audio/ogg"
            media_entries.append({"path": saved, "mime_type": mime})
            if not user_text:
                user_text = "আমার ভয়েস মেসেজটি শুনে সরাসরি উত্তর দাও।"

    # ভিডিও
    if msg.get("video"):
        got = tg_download_file(msg["video"]["file_id"], "video.mp4")
        if got:
            raw, fname = got
            saved = save_uploaded_blob(raw, fname)
            media_entries.append({"path": saved, "mime_type": "video/mp4"})

    # ডকুমেন্ট (PDF, DOCX, Excel, Code)
    if msg.get("document"):
        doc = msg["document"]
        orig_name = doc.get("file_name") or "file.bin"
        got = tg_download_file(doc["file_id"], orig_name)
        if got:
            raw, _ = got
            ext = os.path.splitext(orig_name)[1].lower()
            mime = doc.get("mime_type") or mimetypes.guess_type(orig_name)[0] or "application/octet-stream"
            if mime.startswith(("image/", "audio/", "video/")) or ext == ".pdf":
                saved = save_uploaded_blob(raw, orig_name)
                if ext == ".pdf":
                    mime = "application/pdf"
                media_entries.append({"path": saved, "mime_type": mime})
                if mime.startswith("image/"):
                    latest_image_path = saved
            else:
                text_content = extract_office_text(raw, ext)
                extracted_context += f"\n--- ফাইল: {orig_name} ---\n```\n{text_content}\n```\n"

    if not user_text and not media_entries and not extracted_context:
        return

    full_prompt = user_text or "আপলোড করা ফাইল বা মিডিয়া নিখুঁতভাবে বিশ্লেষণ করে বিস্তারিত বলো।"
    if extracted_context:
        full_prompt = f"{extracted_context}\nব্যবহারকারীর প্রশ্ন: {full_prompt}"

    state["messages"].append(
        {
            "role": "user",
            "display": user_text or "📎 মিডিয়া",
            "prompt": full_prompt,
            "media": media_entries,
            "artifacts": [],
        }
    )

    if not latest_image_path:
        latest_image_path = _find_latest_image(state["messages"])

    def _save_user_mem(mem_dict: dict):
        state["memory"] = mem_dict
        save_user_state(user_key, state)

    answer, artifacts, _ = run_chat_turn_sync(
        messages=state["messages"],
        memory_data=state["memory"],
        save_memory_cb=_save_user_mem,
        model_name=state.get("model", "gemini-3.5-flash-lite"),
        temp_chat=state.get("temp_chat", False),
        latest_image_path=latest_image_path,
        is_admin=is_admin,
        tts_enabled=state.get("tts_enabled", False),
    )

    tg_send_text(chat_id, answer)
    if artifacts:
        tg_send_artifacts(chat_id, artifacts)

    if not state.get("temp_chat", False):
        state["messages"].append(
            {
                "role": "assistant",
                "display": answer,
                "prompt": answer,
                "media": [],
                "artifacts": artifacts,
            }
        )
        save_user_state(user_key, state)


# =========================================================
# WHATSAPP CLOUD API (META) HANDLERS
# =========================================================
WA_GRAPH_BASE = "https://graph.facebook.com/v21.0"


def wa_headers() -> dict:
    return {"Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}"}


def wa_download_media(media_id: str, fallback_ext: str = ".bin") -> tuple[bytes, str, str] | None:
    try:
        meta = httpx.get(f"{WA_GRAPH_BASE}/{media_id}", headers=wa_headers(), timeout=15.0).json()
        url = meta.get("url")
        mime = meta.get("mime_type", "application/octet-stream")
        if not url:
            return None
        dl = httpx.get(url, headers=wa_headers(), timeout=30.0)
        ext = mimetypes.guess_extension(mime) or fallback_ext
        return dl.content, f"wa_{media_id}{ext}", mime
    except Exception:
        return None


def wa_send_text(to_phone: str, text: str) -> None:
    if not WHATSAPP_ACCESS_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        print("WA ERROR: Missing token or phone number ID", flush=True)
        return
    for part in split_message(text, 3900):
        res = httpx.post(
            f"{WA_GRAPH_BASE}/{WHATSAPP_PHONE_NUMBER_ID}/messages",
            headers={**wa_headers(), "Content-Type": "application/json"},
            json={
                "messaging_product": "whatsapp",
                "to": to_phone,
                "type": "text",
                "text": {"body": part},
            },
            timeout=20.0,
        )
        print(f"WA SEND STATUS: {res.status_code} | {res.text}", flush=True)


def wa_send_artifacts(to_phone: str, artifacts: list) -> None:
    if not WHATSAPP_ACCESS_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        return
    for art in artifacts:
        atype = art.get("type")
        path = art.get("path")
        if not path or not os.path.exists(path):
            continue
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        wa_type = {"image": "image", "video": "video", "audio": "audio"}.get(atype, "document")
        try:
            with open(path, "rb") as fh:
                up = httpx.post(
                    f"{WA_GRAPH_BASE}/{WHATSAPP_PHONE_NUMBER_ID}/media",
                    headers=wa_headers(),
                    data={"messaging_product": "whatsapp"},
                    files={"file": (os.path.basename(path), fh, mime)},
                    timeout=60.0,
                )
            media_id = up.json().get("id")
            if not media_id:
                continue
            payload = {
                "messaging_product": "whatsapp",
                "to": to_phone,
                "type": wa_type,
                wa_type: {"id": media_id},
            }
            if wa_type == "document":
                payload[wa_type]["filename"] = os.path.basename(path)
            httpx.post(
                f"{WA_GRAPH_BASE}/{WHATSAPP_PHONE_NUMBER_ID}/messages",
                headers={**wa_headers(), "Content-Type": "application/json"},
                json=payload,
                timeout=20.0,
            )
        except Exception:
            pass


def process_whatsapp_message(msg: dict) -> None:
    from_phone = msg.get("from")
    if not from_phone:
        return

    user_key = f"wa_{from_phone}"
    is_admin = from_phone in WHATSAPP_ADMIN_NUMBERS

    if is_rate_limited(user_key, is_admin):
        wa_send_text(from_phone, "⏳ একটু ধীরে মেসেজ পাঠাও—মিনিটে সর্বোচ্চ ১০টি প্রশ্ন করা যাবে।")
        return

    state = load_user_state(user_key)
    mtype = msg.get("type", "")
    user_text = ""
    media_entries = []
    extracted_context = ""
    latest_image_path = None

    if mtype == "text":
        user_text = msg.get("text", {}).get("body", "").strip()
        if user_text.startswith("/"):
            cmd_reply = handle_common_command(user_text, user_key, state)
            if cmd_reply:
                wa_send_text(from_phone, cmd_reply)
                return

    elif mtype in ("image", "audio", "video", "document"):
        block = msg.get(mtype, {})
        user_text = (block.get("caption") or "").strip()
        media_id = block.get("id")
        if media_id:
            got = wa_download_media(media_id)
            if got:
                raw, fname, mime = got
                orig_name = block.get("filename") or fname
                ext = os.path.splitext(orig_name)[1].lower()
                if mtype in ("image", "audio", "video") or ext == ".pdf":
                    saved = save_uploaded_blob(raw, orig_name)
                    if ext == ".pdf":
                        mime = "application/pdf"
                    media_entries.append({"path": saved, "mime_type": mime})
                    if mtype == "image":
                        latest_image_path = saved
                    if mtype == "audio" and not user_text:
                        user_text = "আমার ভয়েস মেসেজটি শুনে সরাসরি উত্তর দাও।"
                else:
                    text_content = extract_office_text(raw, ext)
                    extracted_context += f"\n--- ফাইল: {orig_name} ---\n```\n{text_content}\n```\n"

    if not user_text and not media_entries and not extracted_context:
        return

    full_prompt = user_text or "আপলোড করা ফাইল বা মিডিয়া নিখুঁতভাবে বিশ্লেষণ করে বিস্তারিত বলো।"
    if extracted_context:
        full_prompt = f"{extracted_context}\nব্যবহারকারীর প্রশ্ন: {full_prompt}"

    state["messages"].append(
        {
            "role": "user",
            "display": user_text or "📎 মিডিয়া",
            "prompt": full_prompt,
            "media": media_entries,
            "artifacts": [],
        }
    )

    if not latest_image_path:
        latest_image_path = _find_latest_image(state["messages"])

    def _save_user_mem(mem_dict: dict):
        state["memory"] = mem_dict
        save_user_state(user_key, state)

    answer, artifacts, _ = run_chat_turn_sync(
        messages=state["messages"],
        memory_data=state["memory"],
        save_memory_cb=_save_user_mem,
        model_name=state.get("model", "gemini-3.5-flash-lite"),
        temp_chat=state.get("temp_chat", False),
        latest_image_path=latest_image_path,
        is_admin=is_admin,
        tts_enabled=state.get("tts_enabled", False),
    )

    wa_send_text(from_phone, answer)
    if artifacts:
        wa_send_artifacts(from_phone, artifacts)

    if not state.get("temp_chat", False):
        state["messages"].append(
            {
                "role": "assistant",
                "display": answer,
                "prompt": answer,
                "media": [],
                "artifacts": artifacts,
            }
        )
        save_user_state(user_key, state)


# =========================================================
# FASTAPI APP (UptimeRobot + Telegram + WhatsApp Webhooks)
# =========================================================
@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Render-এ চালু হলেই Telegram Webhook অটো-সেট করবে
    if TELEGRAM_BOT_TOKEN and WEBHOOK_BASE_URL:
        try:
            httpx.post(
                tg_api("setWebhook"),
                json={"url": f"{WEBHOOK_BASE_URL}/webhook/telegram"},
                timeout=15.0,
            )
        except Exception:
            pass
    yield


app = FastAPI(title="Carbon AI Pro Bridge", lifespan=lifespan)


@app.get("/")
@app.api_route("/health", methods=["GET", "HEAD"])
async def health_check():
    return {
        "status": "ok",
        "service": "Carbon AI Pro Bridge",
        "cloud_sync": cloud_sync.backend_name,
        "telegram_ready": bool(TELEGRAM_BOT_TOKEN),
        "whatsapp_ready": bool(WHATSAPP_ACCESS_TOKEN and WHATSAPP_PHONE_NUMBER_ID),
    }


@app.post("/webhook/telegram")
async def telegram_webhook(request: Request, background_tasks: BackgroundTasks):
    data = await request.json()
    update_id = f"tg_{data.get('update_id')}"
    if not is_duplicate(update_id):
        background_tasks.add_task(process_telegram_update, data)
    return {"ok": True}


@app.get("/webhook/whatsapp")
async def whatsapp_verify(request: Request):
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")
    if mode == "subscribe" and token == WHATSAPP_VERIFY_TOKEN and challenge:
        return PlainTextResponse(challenge)
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook/whatsapp")
async def whatsapp_webhook(request: Request, background_tasks: BackgroundTasks):
    data = await request.json()
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for msg in value.get("messages", []):
                mid = f"wa_{msg.get('id')}"
                if not is_duplicate(mid):
                    background_tasks.add_task(process_whatsapp_message, msg)
    return {"status": "received"}


# লোকাল পিসিতে টেস্ট করার জন্য অপশনাল Telegram Polling মোড
if __name__ == "__main__" and "--polling" in sys.argv:
    if not TELEGRAM_BOT_TOKEN:
        print("TELEGRAM_BOT_TOKEN set koro!")
        sys.exit(1)
    httpx.post(tg_api("deleteWebhook"), timeout=10.0)
    print("🤖 Carbon AI Telegram Bot (Polling Mode) cholche...")
    offset = 0
    while True:
        try:
            r = httpx.get(
                tg_api("getUpdates"),
                params={"timeout": 30, "offset": offset},
                timeout=35.0,
            ).json()
            for upd in r.get("result", []):
                offset = upd["update_id"] + 1
                uid = f"tg_{upd['update_id']}"
                if not is_duplicate(uid):
                    process_telegram_update(upd)
        except Exception as exc:
            print(f"Polling error: {exc}")
            time.sleep(3)
