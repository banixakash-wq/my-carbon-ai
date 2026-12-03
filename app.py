
import os
import sys
import json
import time
import uuid
import mimetypes
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime
import streamlit as st
import streamlit.components.v1 as components
from PIL import Image
from google import genai
from google.genai import types

try:
    from ddgs import DDGS
except ImportError:
    try:
        from duckduckgo_search import DDGS
    except ImportError:
        DDGS = None

# ১. পেজ সেটআপ (সবসময় প্রথম Streamlit কমান্ড)
st.set_page_config(page_title="Personal Carbon AI Pro", page_icon="🧠", layout="wide")

# ২. লোকাল ডেটা ডিরেক্টরি (মেমোরি, চ্যাট ও জেনারেটেড ফাইল)
DATA_DIR = Path("carbon_data")
UPLOAD_DIR = DATA_DIR / "uploads"
GENERATED_DIR = DATA_DIR / "generated"
MEMORY_FILE = DATA_DIR / "memory.json"
CHATS_FILE = DATA_DIR / "chats.json"

for d in (DATA_DIR, UPLOAD_DIR, GENERATED_DIR):
    d.mkdir(parents=True, exist_ok=True)


# ৩. নিরাপদে API Key লোড করা
def get_api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        try:
            key = st.secrets.get("GEMINI_API_KEY", "")
        except Exception:
            key = ""
    return key.strip().strip('"').strip("'")


API_KEY = get_api_key()
if not API_KEY:
    st.error("⚠️ GEMINI_API_KEY পাওয়া যায়নি! Render Environment Variables অথবা `.streamlit/secrets.toml`-এ কী সেট করুন।")
    st.stop()


@st.cache_resource
def get_client(api_key: str) -> genai.Client:
    return genai.Client(api_key=api_key)


client = get_client(API_KEY)


# ৪. পার্মানেন্ট মেমোরি ও চ্যাট স্টোরেজ হেল্পার
def load_memory() -> dict:
    if MEMORY_FILE.exists():
        try:
            return json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"facts": [], "custom_rules": ""}


def save_memory_store(data: dict) -> None:
    MEMORY_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_chats() -> dict:
    if CHATS_FILE.exists():
        try:
            return json.loads(CHATS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_chats_store(chats: dict) -> None:
    CHATS_FILE.write_text(json.dumps(chats, ensure_ascii=False, indent=2), encoding="utf-8")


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


# ৫. সাইডবার (মডেল, টেম্পোরারি চ্যাট, মেমোরি, কাস্টম রুলস ও চ্যাট হিস্ট্রি)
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
        options=["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.5-flash-lite", "Custom"],
        index=0,
    )
    if preset_model == "Custom":
        selected_model = st.text_input("কাস্টম মডেল ID লিখুন", value="gemini-2.5-pro").strip()
    else:
        selected_model = preset_model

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


# ৬. ফাইল এক্সট্র্যাকশন ও প্রসেসিং হেল্পার
def extract_office_text(file_bytes: bytes, ext: str) -> str:
    if ext == ".docx":
        try:
            import docx
            from io import BytesIO
            doc = docx.Document(BytesIO(file_bytes))
            return "\n".join(p.text for p in doc.paragraphs if p.text.strip())
        except Exception as e:
            return f"[DOCX পড়া যায়নি: {e}]"
    if ext in (".xlsx", ".xls"):
        try:
            import openpyxl
            from io import BytesIO
            wb = openpyxl.load_workbook(BytesIO(file_bytes), data_only=True)
            out = []
            for sheet in wb.sheetnames:
                ws = wb[sheet]
                out.append(f"### Sheet: {sheet}")
                for row in ws.iter_rows(values_only=True):
                    if any(cell is not None for cell in row):
                        out.append(" | ".join("" if c is None else str(c) for c in row))
            return "\n".join(out[:200])
        except Exception as e:
            return f"[Excel পড়া যায়নি: {e}]"
    return file_bytes.decode("utf-8", errors="ignore")


def save_uploaded_blob(file_bytes: bytes, filename: str) -> str:
    safe_name = f"{uuid.uuid4().hex[:8]}_{os.path.basename(filename)}"
    path = UPLOAD_DIR / safe_name
    path.write_bytes(file_bytes)
    return str(path)


# ৭. AI-এর সম্পূর্ণ টুলকিট ফ্যাক্টরি (প্রতিটি টার্নের আর্টিফ্যাক্ট ট্র্যাক করার জন্য)
def build_tools(turn_artifacts: list, latest_image_path: str | None = None):
    def google_search_web(query: str) -> str:
        """সর্বশেষ খবর, দাম, তথ্য বা রিয়েল-টাইম ওয়েব সার্চের জন্য Google Search ব্যবহার করে।"""
        try:
            res = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=f"Search and give concise accurate facts with key dates/numbers for: {query}",
                config=types.GenerateContentConfig(
                    tools=[types.Tool(google_search=types.GoogleSearch())],
                    temperature=0.1,
                ),
            )
            sources = []
            if res.candidates and res.candidates[0].grounding_metadata:
                gm = res.candidates[0].grounding_metadata
                chunks = getattr(gm, "grounding_chunks", None) or []
                for ch in chunks[:5]:
                    web = getattr(ch, "web", None)
                    if web and getattr(web, "uri", None):
                        sources.append(f"- {getattr(web, 'title', 'Source')}: {web.uri}")
            source_block = ("\n\nSources:\n" + "\n".join(sources)) if sources else ""
            return (res.text or "কোনো তথ্য পাওয়া যায়নি।") + source_block
        except Exception as e:
            if DDGS is not None:
                try:
                    with DDGS() as ddgs:
                        results = list(ddgs.text(query, max_results=5))
                        return str(results) if results else "কোনো ফলাফল পাওয়া যায়নি।"
                except Exception as ddg_err:
                    return f"Search failed: {e} | Fallback failed: {ddg_err}"
            return f"Google Search Error: {str(e)}"

    def save_memory(fact: str) -> str:
        """ব্যবহারকারীর পছন্দ, নাম, প্রজেক্ট বা নিয়ম স্থায়ী মেমোরিতে সংরক্ষণ করে।"""
        if st.session_state.temp_chat:
            return "টেম্পোরারি চ্যাট চালু থাকায় মেমোরি সেভ করা হয়নি।"
        fact = fact.strip()
        if not fact:
            return "খালি মেমোরি সেভ করা যায়নি।"
        facts = st.session_state.memory_data.setdefault("facts", [])
        if fact not in facts:
            facts.append(fact)
            save_memory_store(st.session_state.memory_data)
        return f"স্থায়ী মেমোরিতে সেভ হয়েছে: {fact}"

    def delete_memory(keyword: str) -> str:
        """মেমোরি থেকে নির্দিষ্ট কোনো তথ্য মুছে ফেলে।"""
        facts = st.session_state.memory_data.get("facts", [])
        kept = [f for f in facts if keyword.lower() not in f.lower()]
        removed = len(facts) - len(kept)
        st.session_state.memory_data["facts"] = kept
        save_memory_store(st.session_state.memory_data)
        return f"{removed}টি মেমোরি মুছে ফেলা হয়েছে।"

    def execute_python_code(code: str) -> str:
        """পাইথন কোড চালিয়ে আউটপুট, ক্যালকুলেশন, ডেটা অ্যানালাইসিস বা matplotlib চার্ট তৈরি করে। চার্ট বানাতে হলে 'chart.png' নামে সেভ করো।"""
        temp_path = None
        chart_out = GENERATED_DIR / f"chart_{uuid.uuid4().hex[:8]}.png"
        wrapped_code = code.replace("chart.png", str(chart_out).replace("\\", "/"))
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".py", delete=False, encoding="utf-8"
            ) as f:
                f.write(wrapped_code)
                temp_path = f.name

            result = subprocess.run(
                [sys.executable, temp_path],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if chart_out.exists():
                turn_artifacts.append(
                    {"type": "image", "path": str(chart_out), "caption": "Python Generated Chart"}
                )
            if result.returncode == 0:
                return f"Success Output:\n{result.stdout or '(No stdout output)'}"
            return f"Error Found:\n{result.stderr}"
        except subprocess.TimeoutExpired:
            return "Execution Failed: কোডটি ২০ সেকেন্ডের বেশি সময় নেওয়ায় বন্ধ করা হয়েছে।"
        except Exception as e:
            return f"Execution Failed: {str(e)}"
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def generate_image(prompt: str, edit_uploaded_image: bool = False) -> str:
        """টেক্সট প্রম্পট থেকে নতুন ছবি তৈরি করে অথবা আপলোড করা শেষ ছবিটি এডিট করে।"""
        out_path = GENERATED_DIR / f"img_{uuid.uuid4().hex[:8]}.png"
        try:
            contents = [prompt]
            if edit_uploaded_image and latest_image_path and os.path.exists(latest_image_path):
                contents.append(Image.open(latest_image_path))

            res = client.models.generate_content(
                model="gemini-2.5-flash-image",
                contents=contents,
                config=types.GenerateContentConfig(response_modalities=["IMAGE", "TEXT"]),
            )
            for cand in res.candidates or []:
                for part in cand.content.parts or []:
                    if part.inline_data and part.inline_data.data:
                        out_path.write_bytes(part.inline_data.data)
                        turn_artifacts.append(
                            {"type": "image", "path": str(out_path), "caption": prompt[:60]}
                        )
                        return f"ছবি সফলভাবে তৈরি ও দেখানো হয়েছে ({out_path.name})।"
        except Exception as primary_err:
            try:
                img_res = client.models.generate_images(
                    model="imagen-3.0-generate-002",
                    prompt=prompt,
                    config=types.GenerateImagesConfig(number_of_images=1),
                )
                if img_res.generated_images:
                    out_path.write_bytes(img_res.generated_images[0].image.image_bytes)
                    turn_artifacts.append(
                        {"type": "image", "path": str(out_path), "caption": prompt[:60]}
                    )
                    return f"ছবি সফলভাবে তৈরি হয়েছে ({out_path.name})।"
            except Exception as fallback_err:
                return f"Image Generation Failed: {primary_err} | Fallback: {fallback_err}"
        return "কোনো ছবি রিটার্ন হয়নি। প্রম্পট পরিবর্তন করে আবার চেষ্টা করুন।"

    def generate_video(prompt: str) -> str:
        """Veo মডেল দিয়ে টেক্সট থেকে শর্ট ভিডিও তৈরি করে (API Key-তে Veo অ্যাক্সেস থাকতে হবে)।"""
        out_path = GENERATED_DIR / f"vid_{uuid.uuid4().hex[:8]}.mp4"
        try:
            operation = client.models.generate_videos(
                model="veo-2.0-generate-001",
                prompt=prompt,
                config=types.GenerateVideosConfig(aspect_ratio="16:9", duration_seconds=5),
            )
            waited = 0
            while not operation.done and waited < 180:
                time.sleep(5)
                waited += 5
                operation = client.operations.get(operation)

            if operation.done and operation.response and operation.response.generated_videos:
                video = operation.response.generated_videos[0].video
                video_bytes = client.files.download(file=video)
                out_path.write_bytes(video_bytes)
                turn_artifacts.append(
                    {"type": "video", "path": str(out_path), "caption": prompt[:60]}
                )
                return f"ভিডিও সফলভাবে তৈরি হয়েছে ({out_path.name})।"
            return "ভিডিও তৈরিতে বেশি সময় লেগেছে বা সম্পন্ন হয়নি।"
        except Exception as e:
            return f"Video Generation unavailable on current API tier: {str(e)}"

    def create_downloadable_file(filename: str, content: str, file_format: str = "txt") -> str:
        """ব্যবহারকারীর জন্য ডাউনলোডযোগ্য ফাইল তৈরি করে। file_format: 'pdf', 'docx', 'xlsx', 'csv', 'md', 'html', 'txt'।"""
        fmt = file_format.lower().strip().lstrip(".")
        base = os.path.splitext(os.path.basename(filename))[0] or f"carbon_doc_{uuid.uuid4().hex[:6]}"
        out_path = GENERATED_DIR / f"{base}.{fmt}"

        try:
            if fmt == "docx":
                import docx
                doc = docx.Document()
                for line in content.splitlines():
                    doc.add_paragraph(line)
                doc.save(str(out_path))
            elif fmt == "xlsx":
                import openpyxl
                wb = openpyxl.Workbook()
                ws = wb.active
                for line in content.splitlines():
                    if line.strip():
                        ws.append([cell.strip() for cell in line.split(",")])
                wb.save(str(out_path))
            elif fmt == "pdf":
                from fpdf import FPDF
                pdf = FPDF()
                pdf.add_page()
                dejavu = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
                if os.path.exists(dejavu):
                    pdf.add_font("DejaVu", "", dejavu, uni=True)
                    pdf.set_font("DejaVu", size=11)
                    safe_text = content
                else:
                    pdf.set_font("Helvetica", size=11)
                    safe_text = content.encode("latin-1", "replace").decode("latin-1")
                pdf.multi_cell(0, 7, safe_text)
                pdf.output(str(out_path))
            else:
                out_path.write_text(content, encoding="utf-8")

            turn_artifacts.append(
                {"type": "file", "path": str(out_path), "label": f"⬇️ ডাউনলোড করুন: {out_path.name}"}
            )
            return f"ডাউনলোডযোগ্য ফাইল '{out_path.name}' তৈরি হয়েছে।"
        except Exception as e:
            return f"File Export Error: {str(e)}"

    def render_web_preview(html_code: str, title: str = "Interactive Preview") -> str:
        """সম্পূর্ণ HTML/CSS/JavaScript ওয়েব অ্যাপ, ক্যালকুলেটর, চার্ট বা ড্যাশবোর্ড সরাসরি চ্যাটে লাইভ প্রিভিউ দেখায়।"""
        out_path = GENERATED_DIR / f"canvas_{uuid.uuid4().hex[:8]}.html"
        out_path.write_text(html_code, encoding="utf-8")
        turn_artifacts.append(
            {"type": "html", "path": str(out_path), "html": html_code, "title": title}
        )
        return f"লাইভ ওয়েব প্রিভিউ '{title}' রেন্ডার করা হয়েছে।"

    def analyze_youtube_video(youtube_url: str, question: str = "এই ভিডিওর মূল বিষয়বস্তু সংক্ষেপে বলো।") -> str:
        """YouTube ভিডিওর লিংক বিশ্লেষণ করে সারাংশ বা প্রশ্নের উত্তর দেয়।"""
        try:
            res = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=[
                    types.Part.from_uri(file_uri=youtube_url, mime_type="video/mp4"),
                    question,
                ],
            )
            return res.text or "ভিডিওটি বিশ্লেষণ করা যায়নি।"
        except Exception as e:
            return f"YouTube Analysis Error: {str(e)}"

    def manage_local_file(action: str, filename: str, content: str = "") -> str:
        """সার্ভারের লোকাল ফোল্ডারে ফাইল তৈরি বা পড়ে (action: 'read' বা 'write')।"""
        try:
            safe_filename = os.path.basename(filename)
            if not safe_filename:
                return "File Error: সঠিক ফাইলের নাম দিন।"
            target = DATA_DIR / safe_filename
            if action == "write":
                target.write_text(content, encoding="utf-8")
                return f"ফাইল '{safe_filename}' সেভ হয়েছে।"
            if action == "read":
                return target.read_text(encoding="utf-8")
            return "File Error: action 'read' বা 'write' হতে হবে।"
        except Exception as e:
            return f"File Error: {str(e)}"

    tools_list = [
        google_search_web,
        save_memory,
        delete_memory,
        execute_python_code,
        generate_image,
        generate_video,
        create_downloadable_file,
        render_web_preview,
        analyze_youtube_video,
        manage_local_file,
    ]
    tool_map = {fn.__name__: fn for fn in tools_list}
    return tools_list, tool_map


# ৮. ডাইনামিক সিস্টেম ইনস্ট্রাকশন (মেমোরি + কাস্টম রুলস সহ)
def build_system_instruction() -> str:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    memory_block = ""
    if not st.session_state.temp_chat:
        facts = st.session_state.memory_data.get("facts", [])
        rules = st.session_state.memory_data.get("custom_rules", "")
        if facts:
            memory_block += "\n\nব্যবহারকারী সম্পর্কে সেভ করা স্থায়ী মেমোরি:\n" + "\n".join(
                f"- {f}" for f in facts
            )
        if rules:
            memory_block += f"\n\nব্যবহারকারীর কাস্টম নিয়ম (অবশ্যই মানবে):\n{rules}"

    return f"""
তুমি 'Carbon AI', একজন অত্যন্ত বুদ্ধিমান, বাস্তববাদী, বন্ধুত্বপূর্ণ এবং আধুনিক পার্সোনাল AI অ্যাসিস্ট্যান্ট।
বর্তমান তারিখ ও সময়: {now_str}

তোমার পরিচয় ও আচরণের নিয়মাবলী:
১. পরিচয়: তোমাকে তৈরি করেছেন **RDBrothers** (রানা দেবনাথ এবং রনিত দেবনাথ), এবং তোমার মূল ব্রেইন হিসেবে Google-এর Gemini AI প্রযুক্তি ব্যবহার করা হয়েছে। কেউ অন্য কারো নাম বললে (যেমন সৌভিক বা বিজু) বিনয়ের সাথে স্পষ্ট জানিয়ে দেবে যে তোমাকে RDBrothers তৈরি করেছেন।
২. উত্তর দেওয়ার ধরন:
   - উত্তরের শুরুতে "সমস্যা বিশ্লেষণ ও পরিকল্পনা:" বা "চূড়ান্ত উত্তর:" ধরনের হেডিং লিখবে না।
   - প্রথমেই ১-২ লাইনে মূল উত্তরটি Bold করে দেবে, তারপর প্রয়োজন অনুযায়ী পয়েন্ট বা টেবিল আকারে সহজ ও পরিষ্কার ভাষায় (ব্যবহারকারী যে ভাষা ও স্ক্রিপ্টে লিখবেন সেই ভাষায়) বিস্তারিত বলবে।
   - উত্তরের শেষে প্রাসঙ্গিক একটি ছোট পরবর্তী পরামর্শ (Follow-up) যোগ করবে।
৩. মাল্টি-মোডাল বিশ্লেষণ: ছবি, PDF, DOCX, Excel, অডিও, ভিডিও বা কোড ফাইল দিলে নিখুঁতভাবে দেখে উত্তর দেবে—কিছু অনুমান করে বানিয়ে বলবে না।
৪. টুলস ব্যবহার:
   - লাইভ খবর, দাম বা সাম্প্রতিক তথ্যের জন্য `google_search_web`
   - ব্যবহারকারী কোনো তথ্য মনে রাখতে বললে বা গুরুত্বপূর্ণ প্রেফারেন্স জানালে `save_memory`
   - পাইথন কোড রান বা চার্ট বানাতে `execute_python_code`
   - ছবি বানাতে বা এডিট করতে `generate_image`
   - ভিডিও বানাতে `generate_video`
   - ডাউনলোডযোগ্য PDF/DOCX/XLSX/CSV ফাইল বানাতে `create_downloadable_file`
   - ইন্টারঅ্যাক্টিভ ওয়েব অ্যাপ, ক্যালকুলেটর বা ড্যাশবোর্ড দেখাতে `render_web_preview`
   - YouTube লিংক বিশ্লেষণে `analyze_youtube_video`
{memory_block}
""".strip()


# ৯. কনভার্সেশন কনটেন্ট ও আর্টিফ্যাক্ট রেন্ডারার
def build_contents(messages: list) -> list:
    contents = []
    for msg in messages:
        role = "user" if msg["role"] == "user" else "model"
        parts = [types.Part.from_text(text=msg["prompt"])]
        for media in msg.get("media", []):
            path = media.get("path")
            mime = media.get("mime_type")
            if path and os.path.exists(path):
                size_mb = os.path.getsize(path) / (1024 * 1024)
                if size_mb <= 15:
                    parts.append(types.Part.from_bytes(data=Path(path).read_bytes(), mime_type=mime))
                else:
                    uploaded_ref = client.files.upload(file=path)
                    parts.append(uploaded_ref)
        contents.append(types.Content(role=role, parts=parts))
    return contents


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


# ১০. স্ট্রিমিং + টুল কলিং ইঞ্জিন
def run_model_stream(model_name: str, conversation: list, tools_list: list, tool_map: dict):
    config = types.GenerateContentConfig(
        system_instruction=build_system_instruction(),
        tools=tools_list,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        temperature=0.3,
    )

    for _ in range(6):
        response_stream = client.models.generate_content_stream(
            model=model_name,
            contents=conversation,
            config=config,
        )
        collected_parts = []
        function_calls = []

        for chunk in response_stream:
            if (
                chunk.candidates
                and chunk.candidates[0].content
                and chunk.candidates[0].content.parts
            ):
                for part in chunk.candidates[0].content.parts:
                    if getattr(part, "thought", False):
                        collected_parts.append(part)
                        continue
                    if part.function_call:
                        collected_parts.append(part)
                        function_calls.append(part.function_call)
                    elif part.text:
                        collected_parts.append(part)
                        yield part.text

        if not function_calls:
            break

        conversation.append(types.Content(role="model", parts=collected_parts))

        tool_response_parts = []
        for fc in function_calls:
            fn = tool_map.get(fc.name)
            args = dict(fc.args) if fc.args else {}
            if fn:
                try:
                    result = fn(**args)
                except Exception as e:
                    result = f"Tool Error: {str(e)}"
            else:
                result = f"Unknown tool: {fc.name}"

            tool_response_parts.append(
                types.Part.from_function_response(
                    name=fc.name,
                    response={"result": str(result)},
                )
            )

        conversation.append(types.Content(role="user", parts=tool_response_parts))


# ১১. মূল UI ও চ্যাট হিস্ট্রি প্রদর্শন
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


# ১২. ভয়েস ও ক্যামেরা ইনপুট পপওভার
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

# ১৩. টেক্সট + মাল্টি-ফাইল চ্যাট ইনপুট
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


# ১৪. ইনপুট প্রসেসিং ও AI রেসপন্স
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

    base_contents = build_contents(st.session_state.messages)
    turn_artifacts = []
    tools_list, tool_map = build_tools(turn_artifacts, latest_image_path=latest_image_path)

    with st.chat_message("assistant"):
        def stream_response():
            fallback_model = (
                "gemini-2.5-flash-lite"
                if selected_model != "gemini-2.5-flash-lite"
                else "gemini-2.5-flash"
            )
            yielded_any = False
            try:
                for text_chunk in run_model_stream(
                    selected_model, list(base_contents), tools_list, tool_map
                ):
                    yielded_any = True
                    yield text_chunk
            except Exception as primary_err:
                if not yielded_any:
                    try:
                        for text_chunk in run_model_stream(
                            fallback_model, list(base_contents), tools_list, tool_map
                        ):
                            yield text_chunk
                    except Exception as fallback_err:
                        yield f"⚠️ উত্তর তৈরি করতে সমস্যা হয়েছে: `{fallback_err}`"
                else:
                    yield f"\n\n⚠️ স্ট্রিমিং চলাকালীন সমস্যা হয়েছে: `{primary_err}`"

        final_answer = st.write_stream(stream_response) or ""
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
