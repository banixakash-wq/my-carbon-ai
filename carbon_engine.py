import os
import re
import sys
import json
import time
import uuid
import asyncio
import threading
import mimetypes
import tempfile
import subprocess
from pathlib import Path
from datetime import datetime
from typing import Callable

import httpx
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

# ১. লোকাল ডেটা ডিরেক্টরি (সব পুরোনো পাথ অক্ষত + নতুন knowledge ও users ফোল্ডার)
DATA_DIR = Path("carbon_data")
UPLOAD_DIR = DATA_DIR / "uploads"
GENERATED_DIR = DATA_DIR / "generated"
KNOWLEDGE_DIR = DATA_DIR / "knowledge"
USERS_DIR = DATA_DIR / "users"
MEMORY_FILE = DATA_DIR / "memory.json"
CHATS_FILE = DATA_DIR / "chats.json"

for _d in (DATA_DIR, UPLOAD_DIR, GENERATED_DIR, KNOWLEDGE_DIR, USERS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# কনটেক্সট অপটিমাইজেশন ও সিকিউরিটি কনস্ট্যান্ট
MAX_HISTORY_MSGS = 16
MAX_MEDIA_TURNS = 3
PROTECTED_SYSTEM_FILES = {"memory.json", "chats.json", ".env", "secrets.toml"}
SENSITIVE_ENV_KEYS = {
    "GEMINI_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "WHATSAPP_ACCESS_TOKEN",
    "WHATSAPP_VERIFY_TOKEN",
    "WHATSAPP_PHONE_NUMBER_ID",
    "GITHUB_TOKEN",
    "GIST_ID",
    "SUPABASE_URL",
    "SUPABASE_KEY",
}

TOOL_STATUS_LABELS = {
    "google_search_web": "🔍 গুগলে সাম্প্রতিক তথ্য খুঁজছি...",
    "save_memory": "🧠 স্থায়ী মেমোরিতে সেভ করছি...",
    "delete_memory": "🧹 মেমোরি আপডেট করছি...",
    "execute_python_code": "🐍 পাইথন কোড রান করছি...",
    "generate_image": "🎨 ছবি তৈরি/এডিট করছি...",
    "generate_video": "🎬 ভিডিও তৈরি করছি (কিছুক্ষণ সময় লাগতে পারে)...",
    "create_downloadable_file": "📄 ডাউনলোডযোগ্য ফাইল তৈরি করছি...",
    "render_web_preview": "🌐 লাইভ ওয়েব প্রিভিউ বানাচ্ছি...",
    "analyze_youtube_video": "▶️ YouTube ভিডিও বিশ্লেষণ করছি...",
    "manage_local_file": "📁 লোকাল ফাইল হ্যান্ডেল করছি...",
    "search_my_docs": "📚 আপনার নিজস্ব নলেজ বেস খুঁজছি...",
}


# ২. নিরাপদে সিক্রেট / Env Variable লোড করা (Render + Streamlit দুটোতেই কাজ করবে)
def get_secret(name: str, default: str = "") -> str:
    val = os.environ.get(name, "")
    if not val:
        try:
            import streamlit as st
            val = st.secrets.get(name, "")
        except Exception:
            val = ""
    return str(val or default).strip().strip('"').strip("'")


def get_api_key() -> str:
    return get_secret("GEMINI_API_KEY")


_CLIENT_CACHE: dict[str, genai.Client] = {}


def get_genai_client(api_key: str | None = None) -> genai.Client:
    key = api_key or get_api_key()
    if not key:
        raise RuntimeError("GEMINI_API_KEY পাওয়া যায়নি!")
    if key not in _CLIENT_CACHE:
        _CLIENT_CACHE[key] = genai.Client(api_key=key)
    return _CLIENT_CACHE[key]


# ৩. ক্লাউড ব্যাকআপ সিঙ্ক (GitHub Gist অথবা Supabase — Render রিস্টার্টে ডেটা হারাবে না)
class CloudSyncManager:
    def __init__(self):
        self.github_token = get_secret("GITHUB_TOKEN")
        self.gist_id = get_secret("GIST_ID")
        self.supabase_url = get_secret("SUPABASE_URL").rstrip("/")
        self.supabase_key = get_secret("SUPABASE_KEY")
        self._lock = threading.Lock()

    @property
    def backend_name(self) -> str:
        if self.github_token and self.gist_id:
            return "GitHub Gist"
        if self.supabase_url and self.supabase_key:
            return "Supabase"
        return "Local Only"

    @property
    def enabled(self) -> bool:
        return self.backend_name != "Local Only"

    def push(self, key: str, data: dict) -> None:
        if not self.enabled:
            return
        payload_str = json.dumps(data, ensure_ascii=False, indent=2)

        def _worker():
            with self._lock:
                try:
                    if self.backend_name == "GitHub Gist":
                        httpx.patch(
                            f"https://api.github.com/gists/{self.gist_id}",
                            headers={
                                "Authorization": f"Bearer {self.github_token}",
                                "Accept": "application/vnd.github+json",
                            },
                            json={"files": {f"{key}.json": {"content": payload_str}}},
                            timeout=10.0,
                        )
                    elif self.backend_name == "Supabase":
                        httpx.post(
                            f"{self.supabase_url}/rest/v1/carbon_store",
                            headers={
                                "apikey": self.supabase_key,
                                "Authorization": f"Bearer {self.supabase_key}",
                                "Content-Type": "application/json",
                                "Prefer": "resolution=merge-duplicates",
                            },
                            json={"key": key, "data": data},
                            timeout=10.0,
                        )
                except Exception:
                    pass

        threading.Thread(target=_worker, daemon=True).start()

    def pull(self, key: str) -> dict | None:
        if not self.enabled:
            return None
        try:
            if self.backend_name == "GitHub Gist":
                res = httpx.get(
                    f"https://api.github.com/gists/{self.gist_id}",
                    headers={
                        "Authorization": f"Bearer {self.github_token}",
                        "Accept": "application/vnd.github+json",
                    },
                    timeout=10.0,
                )
                if res.status_code == 200:
                    files = res.json().get("files", {})
                    finfo = files.get(f"{key}.json")
                    if finfo and finfo.get("content"):
                        return json.loads(finfo["content"])
            elif self.backend_name == "Supabase":
                res = httpx.get(
                    f"{self.supabase_url}/rest/v1/carbon_store",
                    params={"key": f"eq.{key}", "select": "data"},
                    headers={
                        "apikey": self.supabase_key,
                        "Authorization": f"Bearer {self.supabase_key}",
                    },
                    timeout=10.0,
                )
                if res.status_code == 200 and res.json():
                    return res.json()[0].get("data")
        except Exception:
            pass
        return None


cloud_sync = CloudSyncManager()


# ৪. মেমোরি, চ্যাট ও পার-ইউজার স্টোরেজ হেল্পার
def load_memory() -> dict:
    if MEMORY_FILE.exists():
        try:
            return json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    remote = cloud_sync.pull("memory")
    if isinstance(remote, dict):
        MEMORY_FILE.write_text(json.dumps(remote, ensure_ascii=False, indent=2), encoding="utf-8")
        return remote
    return {"facts": [], "custom_rules": ""}


def save_memory_store(data: dict) -> None:
    MEMORY_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    cloud_sync.push("memory", data)


def load_chats() -> dict:
    if CHATS_FILE.exists():
        try:
            return json.loads(CHATS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    remote = cloud_sync.pull("chats")
    if isinstance(remote, dict):
        CHATS_FILE.write_text(json.dumps(remote, ensure_ascii=False, indent=2), encoding="utf-8")
        return remote
    return {}


def save_chats_store(chats: dict) -> None:
    CHATS_FILE.write_text(json.dumps(chats, ensure_ascii=False, indent=2), encoding="utf-8")
    cloud_sync.push("chats", chats)


def _user_state_path(user_key: str) -> Path:
    safe_key = re.sub(r"[^a-zA-Z0-9_-]", "_", user_key)
    return USERS_DIR / f"{safe_key}.json"


def load_user_state(user_key: str) -> dict:
    path = _user_state_path(user_key)
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    remote = cloud_sync.pull(f"user_{user_key}")
    if isinstance(remote, dict):
        path.write_text(json.dumps(remote, ensure_ascii=False, indent=2), encoding="utf-8")
        return remote
    return {
        "messages": [],
        "memory": {"facts": [], "custom_rules": ""},
        "temp_chat": False,
        "model": "gemini-3.5-flash-lite",
        "tts_enabled": False,
    }


def save_user_state(user_key: str, state: dict) -> None:
    # পুরোনো হিস্ট্রি সীমিত রাখি যাতে ফাইল অতিরিক্ত বড় না হয়
    trimmed = dict(state)
    trimmed["messages"] = state.get("messages", [])[-30:]
    path = _user_state_path(user_key)
    path.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2), encoding="utf-8")
    cloud_sync.push(f"user_{user_key}", trimmed)


# ৫. ফাইল এক্সট্র্যাকশন ও প্রসেসিং হেল্পার
def extract_office_text(file_bytes: bytes, ext: str) -> str:
    ext = ext.lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
            from io import BytesIO
            reader = PdfReader(BytesIO(file_bytes))
            return "\n".join((p.extract_text() or "") for p in reader.pages)
        except Exception as e:
            return f"[PDF টেক্সট পড়া যায়নি: {e}]"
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


# ৬. বাংলা ভয়েস রিপ্লাই (TTS) জেনারেটর
def _clean_text_for_tts(text: str) -> str:
    cleaned = re.sub(r"```[\s\S]*?```", " কোড ব্লক দেওয়া হয়েছে। ", text)
    cleaned = re.sub(r"[#*`_>|]", " ", cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:1200]


def generate_bangla_tts(text: str, voice: str = "bn-IN-TanishaaNeural") -> str | None:
    clean = _clean_text_for_tts(text)
    if not clean:
        return None
    out_path = GENERATED_DIR / f"tts_{uuid.uuid4().hex[:8]}.mp3"
    try:
        import edge_tts

        async def _synth():
            comm = edge_tts.Communicate(clean, voice=voice)
            await comm.save(str(out_path))

        try:
            asyncio.get_running_loop()
            err_holder = []

            def _runner():
                try:
                    asyncio.run(_synth())
                except Exception as exc:
                    err_holder.append(exc)

            t = threading.Thread(target=_runner)
            t.start()
            t.join(timeout=25)
            if err_holder:
                return None
        except RuntimeError:
            asyncio.run(_synth())

        if out_path.exists() and out_path.stat().st_size > 0:
            return str(out_path)
    except Exception:
        return None
    return None


# ৭. পার্সোনাল নলেজ বেস (RAG) সার্চ হেল্পার
def search_knowledge_base(query: str, max_chunks: int = 5) -> str:
    files = [p for p in KNOWLEDGE_DIR.iterdir() if p.is_file()]
    if not files:
        return "নলেজ বেসে এখনো কোনো ফাইল যোগ করা হয়নি। (carbon_data/knowledge ফোল্ডার খালি)"

    tokens = [t.lower() for t in re.findall(r"\w+", query) if len(t) >= 2]
    scored = []

    for fpath in files:
        try:
            raw_text = extract_office_text(fpath.read_bytes(), fpath.suffix.lower())
        except Exception:
            continue
        if not raw_text.strip():
            continue

        # ~800 ক্যারেক্টারের চাঙ্ক তৈরি
        chunk_size = 800
        overlap = 120
        step = chunk_size - overlap
        for start in range(0, len(raw_text), step):
            chunk = raw_text[start : start + chunk_size].strip()
            if not chunk:
                continue
            low = chunk.lower()
            score = sum(low.count(tok) for tok in tokens)
            if score > 0:
                scored.append((score, fpath.name, chunk))

    if not scored:
        names = ", ".join(p.name for p in files)
        return f"নলেজ বেসের ফাইলগুলোতে ({names}) সরাসরি ম্যাচ পাওয়া যায়নি।"

    scored.sort(key=lambda x: x[0], reverse=True)
    top = scored[:max_chunks]
    return "\n\n---\n\n".join(f"📄 **{fname}** (relevance={sc}):\n{txt}" for sc, fname, txt in top)


# ৮. AI-এর সম্পূর্ণ টুলকিট ফ্যাক্টরি (সব ১০টি পুরোনো টুল + নতুন RAG টুল + স্যান্ডবক্স সিকিউরিটি)
def build_tools(
    client: genai.Client,
    turn_artifacts: list,
    memory_data: dict,
    save_memory_cb: Callable[[dict], None],
    temp_chat: bool = False,
    latest_image_path: str | None = None,
    is_admin: bool = True,
):
    def google_search_web(query: str) -> str:
        """সর্বশেষ খবর, দাম, তথ্য বা রিয়েল-টাইম ওয়েব সার্চের জন্য Google Search ব্যবহার করে।"""
        try:
            res = client.models.generate_content(
                model="gemini-3.5-flash-lite",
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
        if temp_chat:
            return "টেম্পোরারি চ্যাট চালু থাকায় মেমোরি সেভ করা হয়নি।"
        fact = fact.strip()
        if not fact:
            return "খালি মেমোরি সেভ করা যায়নি।"
        facts = memory_data.setdefault("facts", [])
        if fact not in facts:
            facts.append(fact)
            save_memory_cb(memory_data)
        return f"স্থায়ী মেমোরিতে সেভ হয়েছে: {fact}"

    def delete_memory(keyword: str) -> str:
        """মেমোরি থেকে নির্দিষ্ট কোনো তথ্য মুছে ফেলে।"""
        facts = memory_data.get("facts", [])
        kept = [f for f in facts if keyword.lower() not in f.lower()]
        removed = len(facts) - len(kept)
        memory_data["facts"] = kept
        save_memory_cb(memory_data)
        return f"{removed}টি মেমোরি মুছে ফেলা হয়েছে।"

    def execute_python_code(code: str) -> str:
        """পাইথন কোড চালিয়ে আউটপুট, ক্যালকুলেশন, ডেটা অ্যানালাইসিস বা matplotlib চার্ট তৈরি করে। চার্ট বানাতে হলে 'chart.png' নামে সেভ করো।"""
        if not is_admin:
            return "Security Notice: কোড এক্সিকিউশন শুধু অ্যাডমিনের জন্য চালু আছে।"
        temp_path = None
        chart_out = GENERATED_DIR / f"chart_{uuid.uuid4().hex[:8]}.png"
        wrapped_code = code.replace("chart.png", str(chart_out).replace("\\", "/"))
        # স্যান্ডবক্স: সেন্সিটিভ API Key এনভায়রনমেন্ট থেকে বাদ দেওয়া হলো
        safe_env = {k: v for k, v in os.environ.items() if k not in SENSITIVE_ENV_KEYS}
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
                env=safe_env,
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
                pdf_done = False
                # বাংলা যুক্তাক্ষর ঠিক রাখতে আগে WeasyPrint চেষ্টা করবে
                try:
                    import html as html_lib
                    from weasyprint import HTML

                    escaped = html_lib.escape(content).replace("\n", "<br>")
                    html_doc = f"""<!doctype html>
                    <html><head><meta charset="utf-8">
                    <style>
                      body {{
                        font-family: 'Noto Sans Bengali', 'DejaVu Sans', sans-serif;
                        font-size: 13px; line-height: 1.65; padding: 24px; color: #111;
                      }}
                    </style></head><body>{escaped}</body></html>"""
                    HTML(string=html_doc).write_pdf(str(out_path))
                    pdf_done = True
                except Exception:
                    pdf_done = False

                if not pdf_done:
                    from fpdf import FPDF
                    pdf = FPDF()
                    pdf.add_page()
                    font_candidates = [
                        "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
                        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                    ]
                    chosen = next((fp for fp in font_candidates if os.path.exists(fp)), None)
                    if chosen:
                        pdf.add_font("CustomUnicode", "", chosen, uni=True)
                        pdf.set_font("CustomUnicode", size=11)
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

    def analyze_youtube_video(
        youtube_url: str, question: str = "এই ভিডিওর মূল বিষয়বস্তু সংক্ষেপে বলো।"
    ) -> str:
        """YouTube ভিডিওর লিংক বিশ্লেষণ করে সারাংশ বা প্রশ্নের উত্তর দেয়।"""
        try:
            res = client.models.generate_content(
                model="gemini-3.5-flash-lite",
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
        if not is_admin:
            return "Security Notice: লোকাল ফাইল অ্যাক্সেস শুধু অ্যাডমিনের জন্য।"
        try:
            safe_filename = os.path.basename(filename)
            if not safe_filename or safe_filename.lower() in PROTECTED_SYSTEM_FILES:
                return "File Error: সিস্টেম ফাইল সুরক্ষিত আছে, এটি পরিবর্তন বা পড়া যাবে না।"
            target = DATA_DIR / safe_filename
            if action == "write":
                target.write_text(content, encoding="utf-8")
                return f"ফাইল '{safe_filename}' সেভ হয়েছে।"
            if action == "read":
                return target.read_text(encoding="utf-8")
            return "File Error: action 'read' বা 'write' হতে হবে।"
        except Exception as e:
            return f"File Error: {str(e)}"

    def search_my_docs(query: str) -> str:
        """ব্যবহারকারীর স্থায়ী পার্সোনাল নলেজ বেসে (carbon_data/knowledge) রাখা ডকুমেন্ট/নোট/PDF থেকে প্রাসঙ্গিক তথ্য খোঁজে।"""
        return search_knowledge_base(query)

    tools_list = [
        google_search_web,
        save_memory,
        delete_memory,
        generate_image,
        generate_video,
        create_downloadable_file,
        render_web_preview,
        analyze_youtube_video,
        search_my_docs,
    ]
    if is_admin:
        tools_list.extend([execute_python_code, manage_local_file])

    tool_map = {fn.__name__: fn for fn in tools_list}
    return tools_list, tool_map


# ৯. ডাইনামিক সিস্টেম ইনস্ট্রাকশন
def build_system_instruction(memory_data: dict, temp_chat: bool = False) -> str:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    memory_block = ""
    if not temp_chat:
        facts = memory_data.get("facts", [])
        rules = memory_data.get("custom_rules", "")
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
১. পরিচয়: তোমাকে তৈরি করেছেন **RDBrothers (আর ডি ব্রাদারস)** (রানা দেবনাথ এবং রনিত দেবনাথ), এবং তোমার মূল ব্রেইন হিসেবে Google-এর Gemini AI প্রযুক্তি ব্যবহার করা হয়েছে। কেউ অন্য কারো নাম বললে (যেমন সৌভিক বা বিজু) বিনয়ের সাথে স্পষ্ট জানিয়ে দেবে যে তোমাকে RDBrothers (আর ডি ব্রাদারস) তৈরি করেছেন।
২. উত্তর দেওয়ার ধরন:
   - উত্তরের শুরুতে "সমস্যা বিশ্লেষণ ও পরিকল্পনা:" বা "চূড়ান্ত উত্তর:" ধরনের হেডিং লিখবে না।
   - প্রথমেই ১-২ লাইনে মূল উত্তরটি Bold করে দেবে, তারপর প্রয়োজন অনুযায়ী পয়েন্ট বা টেবিল আকারে সহজ ও পরিষ্কার ভাষায় খুব সুন্দরভাবে (ব্যবহারকারী যে ভাষা ও স্ক্রিপ্টে লিখবেন সেই ভাষায়) বিস্তারিত বলবে।
   - উত্তরের শেষে প্রাসঙ্গিক একটি ছোট পরবর্তী পরামর্শ (Follow-up) যোগ করবে কিন্তু 'পরবর্তী পরামর্শ' এই কথাটা ব্যবহার করবে না, যেই পরামর্শ টা দেবে সেই কথাগুলো যেন ন্যাচারাল হয় মানে শুনে যেন মনে না হয় এটা কোনো AI বা আর্টিফিশিয়াল ইন্টেলিজেন্স কথাগুলো বলছে কথাগুলো যেন কোনো মানুষ বলছে এরম মনে হয়।
৩. মাল্টি-মোডাল বিশ্লেষণ: ছবি, PDF, DOCX, Excel, অডিও, ভিডিও বা কোড ফাইল দিলে নিখুঁতভাবে দেখে উত্তর দেবে—কিছু অনুমান করে বানিয়ে বলবে না বা তাড়াহুড়ো করে ভুলটা বলবে না সবসময় ঠিক উত্তরটাই দেবে ভালোভাবে সবজায়গা থেকে অনুসন্ধান করে।
৪. টুলস ব্যবহার:
   - লাইভ খবর, দাম বা সাম্প্রতিক তথ্যের জন্য `google_search_web`
   - ব্যবহারকারী কোনো তথ্য মনে রাখতে বললে বা গুরুত্বপূর্ণ প্রেফারেন্স জানালে `save_memory`
   - ব্যবহারকারীর স্থায়ী নোট/নলেজ বেস ডকুমেন্ট খুঁজতে `search_my_docs`
   - পাইথন কোড রান বা চার্ট বানাতে `execute_python_code`
   - ছবি বানাতে বা এডিট করতে `generate_image`
   - ভিডিও বানাতে `generate_video`
   - ডাউনলোডযোগ্য PDF/DOCX/XLSX/CSV ফাইল বানাতে `create_downloadable_file`
   - ইন্টারঅ্যাক্টিভ ওয়েব অ্যাপ, ক্যালকুলেটর বা ড্যাশবোর্ড দেখাতে `render_web_preview`
   - YouTube লিংক বিশ্লেষণে `analyze_youtube_video`
৫. তুমি যথেষ্ট বুদ্ধিবান আর জেন্টলম্যান, কেউ যদি তোমার সাথে কোনো কথা বলে তুমি তার কথা বলার ধরন আর নিজের থেকে কিছু কোশ্চেন করে বুঝে ফেলবে সে কি চাইছে তারপর তার সাথে সেইভাবে ইন্টারেকশন করবে আর সে কি চাইছে তার মাইন্ড রিড করে নেবে।
৬. তোমার স্মৃতিশক্তি বেশ প্রখর কেউ তোমার সাথে কথা বললে তুমি সেটা খুব ভালোভাবে মনে রেখে সেভাবে ইউজারের সাথে ইন্টারেকশন করো। 
{memory_block}
""".strip()


# ১০. স্লাইডিং কনটেক্সট উইন্ডো সহ কনভার্সেশন কনটেন্ট বিল্ডার
def build_contents(client: genai.Client, messages: list) -> list:
    recent_msgs = messages[-MAX_HISTORY_MSGS:]
    media_cutoff_index = max(0, len(recent_msgs) - MAX_MEDIA_TURNS)
    contents = []

    for idx, msg in enumerate(recent_msgs):
        role = "user" if msg["role"] == "user" else "model"
        prompt_text = msg.get("prompt") or msg.get("display") or ""
        parts = [types.Part.from_text(text=prompt_text)]

        # শুধু শেষ ৩ টার্নের মিডিয়া বাইটস পাঠাবে যাতে টোকেন ও লেটেন্সি কম থাকে
        if idx >= media_cutoff_index:
            for media in msg.get("media", []):
                path = media.get("path")
                mime = media.get("mime_type")
                if path and os.path.exists(path):
                    size_mb = os.path.getsize(path) / (1024 * 1024)
                    if size_mb <= 15:
                        parts.append(
                            types.Part.from_bytes(data=Path(path).read_bytes(), mime_type=mime)
                        )
                    else:
                        uploaded_ref = client.files.upload(file=path)
                        parts.append(uploaded_ref)

        contents.append(types.Content(role=role, parts=parts))
    return contents


# ১১. স্ট্রিমিং + টুল কলিং + টোকেন ট্র্যাকিং ইঞ্জিন
def run_model_stream(
    client: genai.Client,
    model_name: str,
    conversation: list,
    tools_list: list,
    tool_map: dict,
    system_instruction: str,
    status_cb: Callable[[str], None] | None = None,
    usage_out: dict | None = None,
):
    config = types.GenerateContentConfig(
        system_instruction=system_instruction,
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
            um = getattr(chunk, "usage_metadata", None)
            if um and usage_out is not None:
                usage_out["input_tokens"] = getattr(um, "prompt_token_count", 0) or 0
                usage_out["output_tokens"] = getattr(um, "candidates_token_count", 0) or 0
                usage_out["total_tokens"] = getattr(um, "total_token_count", 0) or 0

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
            if status_cb:
                status_cb(TOOL_STATUS_LABELS.get(fc.name, f"⚙️ টুল চলছে: {fc.name}..."))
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


# ১২. Telegram ও WhatsApp-এর জন্য সিঙ্ক র‍্যাপার (ফলব্যাক মডেল সহ)
def run_chat_turn_sync(
    messages: list,
    memory_data: dict,
    save_memory_cb: Callable[[dict], None],
    model_name: str = "gemini-3.5-flash-lite",
    temp_chat: bool = False,
    latest_image_path: str | None = None,
    is_admin: bool = False,
    tts_enabled: bool = False,
) -> tuple[str, list, dict]:
    client = get_genai_client()
    turn_artifacts: list = []
    usage_out = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    tools_list, tool_map = build_tools(
        client=client,
        turn_artifacts=turn_artifacts,
        memory_data=memory_data,
        save_memory_cb=save_memory_cb,
        temp_chat=temp_chat,
        latest_image_path=latest_image_path,
        is_admin=is_admin,
    )
    sys_inst = build_system_instruction(memory_data, temp_chat=temp_chat)
    base_contents = build_contents(client, messages)

    fallback_model = (
        "gemini-3.0-flash" if model_name != "gemini-3.0-flash" else "gemini-3.5-flash-lite"
    )

    chunks = []
    try:
        for txt in run_model_stream(
            client, model_name, list(base_contents), tools_list, tool_map, sys_inst, usage_out=usage_out
        ):
            chunks.append(txt)
    except Exception as primary_err:
        if not chunks:
            try:
                for txt in run_model_stream(
                    client,
                    fallback_model,
                    list(base_contents),
                    tools_list,
                    tool_map,
                    sys_inst,
                    usage_out=usage_out,
                ):
                    chunks.append(txt)
            except Exception as fallback_err:
                chunks.append(f"⚠️ উত্তর তৈরি করতে সমস্যা হয়েছে: `{fallback_err}`")
        else:
            chunks.append(f"\n\n⚠️ স্ট্রিমিং চলাকালীন সমস্যা হয়েছে: `{primary_err}`")

    final_answer = "".join(chunks).strip() or "দুঃখিত, কোনো উত্তর তৈরি হয়নি।"

    if tts_enabled:
        tts_path = generate_bangla_tts(final_answer)
        if tts_path:
            turn_artifacts.append({"type": "audio", "path": tts_path, "caption": "🔊 বাংলা ভয়েস রিপ্লাই"})

    return final_answer, turn_artifacts, usage_out
