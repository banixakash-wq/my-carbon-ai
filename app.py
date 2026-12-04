import os
import uuid
import mimetypes
from pathlib import Path
from datetime import datetime

import streamlit as st
import streamlit.components.v1 as components

from carbon_engine import (
    KNOWLEDGE_DIR,
    cloud_sync,
    get_api_key,
    get_genai_client,
    load_memory,
    save_memory_store,
    load_chats,
    save_chats_store,
    extract_office_text,
    save_uploaded_blob,
    build_tools,
    build_system_instruction,
    build_contents,
    run_model_stream,
    generate_bangla_tts,
)

# ১. পেজ সেটআপ (সবসময় প্রথম Streamlit কমান্ড)
st.set_page_config(page_title="Personal Carbon AI Pro", page_icon="🧠", layout="wide")

# ২. নিরাপদে API Key লোড করা
API_KEY = get_api_key()
if not API_KEY:
    st.error("⚠️ GEMINI_API_KEY পাওয়া যায়নি! Render Environment Variables অথবা `.streamlit/secrets.toml`-এ কী সেট করুন।")
    st.stop()


@st.cache_resource
def get_client(api_key: str):
    return get_genai_client(api_key)


client = get_client(API_KEY)


def init_state():
    if "memory_data" not in st.session_state:
        st.session_state.memory_data = load_memory()
    if "all_chats" not in st.session_state:
        st.session_state.all_chats = load_chats()
    if "current_chat_id" not in st.session_state:
        st.session_state.current_chat_id = str(uuid.uuid4())[:8]
    if "messages" not in st.session_state:
        st.session_state.messages = []
    if "temp_chat" not in st.session_state:
        st.session_state.temp_chat = False
    if "token_stats" not in st.session_state:
        st.session_state.token_stats = {"input": 0, "output": 0, "total": 0}


init_state()


def persist_current_chat():
    if st.session_state.temp_chat or not st.session_state.messages:
        return
    cid = st.session_state.current_chat_id
    first_user = next(
        (m["display"] for m in st.session_state.messages if m["role"] == "user"),
        "নতুন চ্যাট",
    )
    title = first_user.split("\n")[0][:36]
    st.session_state.all_chats[cid] = {
        "title": title,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "messages": st.session_state.messages,
    }
    save_chats_store(st.session_state.all_chats)


# ৩. সাইডবার (সব পুরোনো কন্ট্রোল + নতুন RAG, TTS, টোকেন ও ক্লাউড স্ট্যাটাস)
with st.sidebar:
    st.header("⚙️ Carbon AI কন্ট্রোল")

    col1, col2 = st.columns(2)
    with col1:
        if st.button("➕ নতুন চ্যাট", use_container_width=True):
            st.session_state.current_chat_id = str(uuid.uuid4())[:8]
            st.session_state.messages = []
            st.session_state.temp_chat = False
            st.rerun()
    with col2:
        if st.button("🕵️ টেম্প চ্যাট", use_container_width=True):
            st.session_state.current_chat_id = "temp_" + str(uuid.uuid4())[:6]
            st.session_state.messages = []
            st.session_state.temp_chat = True
            st.rerun()

    if st.session_state.temp_chat:
        st.info("🕵️ টেম্পোরারি চ্যাট চালু আছে (হিস্ট্রি বা মেমোরি সেভ হবে না)")

    preset_model = st.selectbox(
        "🤖 মূল মডেল",
        options=["gemini-3.5-flash-lite", "gemini-3.0-flash", "Custom"],
        index=0,
    )
    if preset_model == "Custom":
        selected_model = st.text_input("কাস্টম মডেল ID লিখুন", value="gemini-3.5-flash-lite").strip()
    else:
        selected_model = preset_model

    # নতুন: বাংলা ভয়েস রিপ্লাই (TTS) কন্ট্রোল
    tts_enabled = st.toggle("🔊 বাংলা ভয়েস রিপ্লাই (TTS)", value=False)
    tts_voice = "bn-IN-TanishaaNeural"
    if tts_enabled:
        voice_choice = st.selectbox(
            "ভয়েস বেছে নিন",
            options=["মহিলা (Tanishaa)", "পুরুষ (Bashkar)"],
            index=0,
        )
        tts_voice = "bn-IN-TanishaaNeural" if "Tanishaa" in voice_choice else "bn-IN-BashkarNeural"

    st.divider()

    with st.expander("🧠 পার্মানেন্ট মেমোরি ও রুলস", expanded=False):
        rules_input = st.text_area(
            "কাস্টম নিয়ম (সবসময় মেনে চলবে)",
            value=st.session_state.memory_data.get("custom_rules", ""),
            height=90,
            placeholder="যেমন: সবসময় সংক্ষেপে উত্তর দেবে, ট্রেডিং কোডে রিস্ক ক্যালকুলেশন রাখবে...",
        )
        if st.button("💾 রুলস সেভ করুন", use_container_width=True):
            st.session_state.memory_data["custom_rules"] = rules_input.strip()
            save_memory_store(st.session_state.memory_data)
            st.success("সেভ হয়েছে!")

        facts = st.session_state.memory_data.get("facts", [])
        if facts:
            st.caption("সেভ করা মেমোরি:")
            for idx, fact in enumerate(facts):
                fc1, fc2 = st.columns([5, 1])
                fc1.markdown(f"- {fact}")
                if fc2.button("✕", key=f"del_mem_{idx}"):
                    facts.pop(idx)
                    save_memory_store(st.session_state.memory_data)
                    st.rerun()
        else:
            st.caption("এখনো কোনো মেমোরি সেভ হয়নি। চ্যাটে বললেই AI নিজে সেভ করে নেবে।")

    # নতুন: স্থায়ী নলেজ বেস (RAG) ম্যানেজার
    with st.expander("📚 পার্মানেন্ট নলেজ বেস (RAG)", expanded=False):
        kb_uploads = st.file_uploader(
            "স্থায়ী নোট/PDF/DOCX/Excel যোগ করুন",
            type=["pdf", "docx", "xlsx", "xls", "txt", "md", "csv", "py", "json"],
            accept_multiple_files=True,
        )
        if kb_uploads:
            for up in kb_uploads:
                dest = KNOWLEDGE_DIR / os.path.basename(up.name)
                if not dest.exists():
                    dest.write_bytes(up.getvalue())
            st.success("নলেজ বেসে সেভ হয়েছে!")

        kb_files = sorted([p for p in KNOWLEDGE_DIR.iterdir() if p.is_file()])
        if kb_files:
            for k_idx, kf in enumerate(kb_files):
                kc1, kc2 = st.columns([5, 1])
                kc1.caption(f"📄 {kf.name}")
                if kc2.button("✕", key=f"del_kb_{k_idx}"):
                    kf.unlink(missing_ok=True)
                    st.rerun()
        else:
            st.caption("কোনো স্থায়ী ফাইল নেই। এখানে ফাইল রাখলে AI যেকোনো চ্যাটে সেখান থেকে উত্তর দিতে পারবে।")

    with st.expander("💬 পুরোনো চ্যাট হিস্ট্রি", expanded=True):
        sorted_chats = sorted(
            st.session_state.all_chats.items(),
            key=lambda x: x[1].get("updated_at", ""),
            reverse=True,
        )
        if not sorted_chats:
            st.caption("কোনো সেভ করা চ্যাট নেই।")
        for cid, cdata in sorted_chats[:15]:
            c1, c2 = st.columns([5, 1])
            if c1.button(cdata.get("title", cid), key=f"load_{cid}", use_container_width=True):
                st.session_state.current_chat_id = cid
                st.session_state.messages = cdata.get("messages", [])
                st.session_state.temp_chat = False
                st.rerun()
            if c2.button("🗑️", key=f"rm_{cid}"):
                st.session_state.all_chats.pop(cid, None)
                save_chats_store(st.session_state.all_chats)
                if st.session_state.current_chat_id == cid:
                    st.session_state.messages = []
                    st.session_state.current_chat_id = str(uuid.uuid4())[:8]
                st.rerun()

    # নতুন: টোকেন ও ক্লাউড সিঙ্ক স্ট্যাটাস
    st.divider()
    st.caption(f"☁️ ব্যাকআপ মোড: **{cloud_sync.backend_name}**")
    ts = st.session_state.token_stats
    st.caption(f"📊 সেশন টোকেন: In `{ts['input']}` | Out `{ts['output']}` | Total `{ts['total']}`")


# ৪. আর্টিফ্যাক্ট রেন্ডারার (পুরোনো সব টাইপ + নতুন অডিও TTS)
def render_artifacts(artifacts: list, msg_key: str):
    for idx, art in enumerate(artifacts):
        atype = art.get("type")
        path = art.get("path")
        unique_key = f"dl_{msg_key}_{idx}"
        if atype == "image" and path and os.path.exists(path):
            st.image(path, caption=art.get("caption", ""), width=420)
            st.download_button(
                "⬇️ ছবি ডাউনলোড করুন",
                data=Path(path).read_bytes(),
                file_name=os.path.basename(path),
                mime="image/png",
                key=unique_key,
            )
        elif atype == "video" and path and os.path.exists(path):
            st.video(path)
            st.download_button(
                "⬇️ ভিডিও ডাউনলোড করুন",
                data=Path(path).read_bytes(),
                file_name=os.path.basename(path),
                mime="video/mp4",
                key=unique_key,
            )
        elif atype == "audio" and path and os.path.exists(path):
            st.caption(art.get("caption", "🔊 ভয়েস রিপ্লাই"))
            st.audio(path, format="audio/mp3")
        elif atype == "html":
            st.caption(f"🌐 {art.get('title', 'Interactive Preview')}")
            components.html(art.get("html", ""), height=480, scrolling=True)
            if path and os.path.exists(path):
                st.download_button(
                    "⬇️ HTML কোড ডাউনলোড করুন",
                    data=Path(path).read_bytes(),
                    file_name=os.path.basename(path),
                    mime="text/html",
                    key=unique_key,
                )
        elif atype == "file" and path and os.path.exists(path):
            mime, _ = mimetypes.guess_type(path)
            st.download_button(
                art.get("label", f"⬇️ ডাউনলোড: {os.path.basename(path)}"),
                data=Path(path).read_bytes(),
                file_name=os.path.basename(path),
                mime=mime or "application/octet-stream",
                key=unique_key,
            )


# ৫. মূল UI ও চ্যাট হিস্ট্রি প্রদর্শন
st.title("🧠 আমার পার্সোনাল Carbon AI Pro")

for m_idx, msg in enumerate(st.session_state.messages):
    with st.chat_message(msg["role"]):
        st.markdown(msg["display"])
        imgs = [m for m in msg.get("media", []) if m.get("mime_type", "").startswith("image/")]
        if imgs:
            cols = st.columns(len(imgs))
            for idx, img in enumerate(imgs):
                if os.path.exists(img["path"]):
                    cols[idx].image(img["path"], width=250)
        if msg.get("artifacts"):
            render_artifacts(msg["artifacts"], msg_key=f"hist_{m_idx}")

# ৬. ভয়েস ও ক্যামেরা ইনপুট পপওভার
voice_payload = None
camera_payload = None
with st.popover("🎙️ ভয়েস / 📷 ক্যামেরা দিয়ে কথা বলুন"):
    v_audio = st.audio_input("মাইক্রোফোনে ভয়েস রেকর্ড করুন")
    if v_audio and st.button("📨 ভয়েস পাঠান", use_container_width=True):
        voice_payload = v_audio
    st.divider()
    c_photo = st.camera_input("ক্যামেরা দিয়ে ছবি তুলুন")
    cam_q = st.text_input("ছবি সম্পর্কে প্রশ্ন (ঐচ্ছিক)", value="এই ছবিতে কী দেখা যাচ্ছে ব্যাখ্যা করো।")
    if c_photo and st.button("📨 ক্যামেরার ছবি পাঠান", use_container_width=True):
        camera_payload = (c_photo, cam_q)

# ৭. টেক্সট + মাল্টি-ফাইল চ্যাট ইনপুট
prompt_data = st.chat_input(
    "প্রশ্ন লিখুন অথবা ছবি, PDF, DOCX, Excel, অডিও, ভিডিও বা কোড ফাইল অ্যাটাচ করুন...",
    accept_file="multiple",
    file_type=[
        "py", "js", "html", "css", "json", "txt", "md", "cpp", "java", "ts", "csv",
        "pdf", "docx", "xlsx", "xls",
        "jpg", "jpeg", "png", "webp",
        "mp3", "wav", "m4a", "ogg",
        "mp4", "webm", "mov",
    ],
)

# ৮. ইনপুট প্রসেসিং ও AI রেসপন্স
if prompt_data or voice_payload or camera_payload:
    user_text = ""
    media_entries = []
    extracted_context = ""
    attached_names = []
    latest_image_path = None

    if voice_payload:
        v_bytes = voice_payload.getvalue()
        v_path = save_uploaded_blob(v_bytes, "voice_input.wav")
        media_entries.append({"path": v_path, "mime_type": "audio/wav"})
        attached_names.append("voice_input.wav")
        user_text = "আমার ভয়েস মেসেজটি শুনে সরাসরি উত্তর দাও।"

    elif camera_payload:
        c_file, c_q = camera_payload
        c_bytes = c_file.getvalue()
        c_path = save_uploaded_blob(c_bytes, "camera_photo.jpg")
        media_entries.append({"path": c_path, "mime_type": "image/jpeg"})
        attached_names.append("camera_photo.jpg")
        latest_image_path = c_path
        user_text = c_q.strip() or "এই ছবিটি বিশ্লেষণ করো।"

    elif prompt_data:
        user_text = (prompt_data.text or "").strip()
        for file in prompt_data.files or []:
            attached_names.append(file.name)
            f_bytes = file.getvalue()
            ext = os.path.splitext(file.name)[1].lower()
            mime = file.type or mimetypes.guess_type(file.name)[0] or "application/octet-stream"

            if mime.startswith(("image/", "audio/", "video/")) or ext == ".pdf":
                saved_path = save_uploaded_blob(f_bytes, file.name)
                if ext == ".pdf":
                    mime = "application/pdf"
                media_entries.append({"path": saved_path, "mime_type": mime})
                if mime.startswith("image/"):
                    latest_image_path = saved_path
            else:
                text_content = extract_office_text(f_bytes, ext)
                extracted_context += f"\n--- ফাইল: {file.name} ---\n```\n{text_content}\n```\n"

    display_text = user_text if user_text else "সংযুক্ত ফাইলগুলো নিখুঁতভাবে বিশ্লেষণ করুন।"
    if attached_names:
        display_text += f"\n\n📎 *সংযুক্ত:* `{', '.join(attached_names)}`"

    full_prompt = user_text if user_text else "আপলোড করা ফাইল বা মিডিয়া নিখুঁতভাবে বিশ্লেষণ করে বিস্তারিত বলো।"
    if extracted_context:
        full_prompt = f"{extracted_context}\nব্যবহারকারীর প্রশ্ন: {full_prompt}"

    user_message = {
        "role": "user",
        "display": display_text,
        "prompt": full_prompt,
        "media": media_entries,
        "artifacts": [],
    }
    st.session_state.messages.append(user_message)

    with st.chat_message("user"):
        st.markdown(display_text)
        imgs = [m for m in media_entries if m["mime_type"].startswith("image/")]
        if imgs:
            cols = st.columns(len(imgs))
            for idx, img in enumerate(imgs):
                cols[idx].image(img["path"], width=250)

    if not latest_image_path:
        for prev in reversed(st.session_state.messages):
            for m in prev.get("media", []):
                if m.get("mime_type", "").startswith("image/") and os.path.exists(m["path"]):
                    latest_image_path = m["path"]
                    break
            if latest_image_path:
                break

    base_contents = build_contents(client, st.session_state.messages)
    turn_artifacts = []
    usage_out = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    tools_list, tool_map = build_tools(
        client=client,
        turn_artifacts=turn_artifacts,
        memory_data=st.session_state.memory_data,
        save_memory_cb=save_memory_store,
        temp_chat=st.session_state.temp_chat,
        latest_image_path=latest_image_path,
        is_admin=True,
    )
    sys_inst = build_system_instruction(
        st.session_state.memory_data, temp_chat=st.session_state.temp_chat
    )

    with st.chat_message("assistant"):
        status_box = st.status("🧠 Carbon AI ভাবছে...", expanded=False)

        def on_tool_status(msg: str):
            status_box.update(label=msg, state="running")
            status_box.write(msg)

        def stream_response():
            fallback_model = (
                "gemini-3.0-flash"
                if selected_model != "gemini-3.0-flash"
                else "gemini-3.5-flash-lite"
            )
            yielded_any = False
            try:
                for text_chunk in run_model_stream(
                    client,
                    selected_model,
                    list(base_contents),
                    tools_list,
                    tool_map,
                    sys_inst,
                    status_cb=on_tool_status,
                    usage_out=usage_out,
                ):
                    yielded_any = True
                    yield text_chunk
            except Exception as primary_err:
                if not yielded_any:
                    try:
                        for text_chunk in run_model_stream(
                            client,
                            fallback_model,
                            list(base_contents),
                            tools_list,
                            tool_map,
                            sys_inst,
                            status_cb=on_tool_status,
                            usage_out=usage_out,
                        ):
                            yield text_chunk
                    except Exception as fallback_err:
                        yield f"⚠️ উত্তর তৈরি করতে সমস্যা হয়েছে: `{fallback_err}`"
                else:
                    yield f"\n\n⚠️ স্ট্রিমিং চলাকালীন সমস্যা হয়েছে: `{primary_err}`"

        final_answer = st.write_stream(stream_response) or ""
        status_box.update(label="✅ সম্পন্ন হয়েছে", state="complete", expanded=False)

        # টোকেন আপডেট
        st.session_state.token_stats["input"] += usage_out["input_tokens"]
        st.session_state.token_stats["output"] += usage_out["output_tokens"]
        st.session_state.token_stats["total"] += usage_out["total_tokens"]

        # বাংলা ভয়েস রিপ্লাই (যদি চালু থাকে)
        if tts_enabled and final_answer.strip():
            tts_path = generate_bangla_tts(final_answer, voice=tts_voice)
            if tts_path:
                turn_artifacts.append(
                    {"type": "audio", "path": tts_path, "caption": "🔊 বাংলা ভয়েস রিপ্লাই"}
                )

        if turn_artifacts:
            render_artifacts(turn_artifacts, msg_key=f"live_{len(st.session_state.messages)}")

        st.session_state.messages.append(
            {
                "role": "assistant",
                "display": final_answer,
                "prompt": final_answer,
                "media": [],
                "artifacts": turn_artifacts,
            }
        )
        persist_current_chat()
