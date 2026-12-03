import os
import subprocess
import streamlit as st
from PIL import Image
from ddgs import DDGS
from google import genai
from google.genai import types

# ১. Render এবং Streamlit উভয় জায়গা থেকেই API Key নেওয়ার ব্যবস্থা
raw_key = os.environ.get("GEMINI_API_KEY") or st.secrets.get("GEMINI_API_KEY", "")
API_KEY = raw_key.strip().strip('"').strip("'")
client = genai.Client(api_key=API_KEY)

# ২. ওয়েব ইন্টারফেস সেটআপ
st.set_page_config(page_title="Personal Carbon AI", page_icon="🧠", layout="wide")
st.title("🧠 আমার পার্সোনাল Carbon AI")

# সাইডবারে কন্ট্রোল প্যানেল (নতুন চ্যাট ও স্ট্যাটাস)
with st.sidebar:
    st.header("⚙️ কন্ট্রোল প্যানেল")
    if st.button("➕ নতুন চ্যাট শুরু করুন", use_container_width=True):
        st.session_state.messages = []
        st.rerun()
    st.divider()
    st.caption("✨ ফিচারসমূহ:\n- রিয়েল-টাইম স্ট্রিমিং উত্তর\n- একাধিক ছবি ও কোড বিশ্লেষণ\n- লাইভ ওয়েব সার্চ ও কোড রানার")

# ৩. মেমোরি (চ্যাট হিস্ট্রি সংরক্ষণ)
if "messages" not in st.session_state:
    st.session_state.messages = []

# ৪. AI-এর জন্য শক্তিশালী টুলস তৈরি
def web_search(query: str) -> str:
    """ইন্টারনেট থেকে সর্বশেষ তথ্য খোঁজার টুল"""
    with DDGS() as ddgs:
        results = list(ddgs.text(query, max_results=4))
        return str(results)

def execute_python_code(code: str) -> str:
    """পাইথন কোড রান করে আউটপুট বা এরর চেক করার টুল"""
    try:
        with open("temp_script.py", "w", encoding="utf-8") as f:
            f.write(code)
        result = subprocess.run(["python", "temp_script.py"], capture_output=True, text=True, timeout=15)
        if result.returncode == 0:
            return f"Success Output:\n{result.stdout}"
        else:
            return f"Error Found:\n{result.stderr}"
    except Exception as e:
        return f"Execution Failed: {str(e)}"

def manage_local_file(action: str, filename: str, content: str = "") -> str:
    """নতুন ফাইল তৈরি বা পড়ার টুল (action: 'read' বা 'write')"""
    try:
        if action == "write":
            with open(filename, "w", encoding="utf-8") as f:
                f.write(content)
            return f"ফাইল '{filename}' সফলভাবে সেভ হয়েছে।"
        elif action == "read":
            with open(filename, "r", encoding="utf-8") as f:
                return f.read()
    except Exception as e:
        return f"File Error: {str(e)}"

carbon_tools = [web_search, execute_python_code, manage_local_file]

# ৫. Carbon AI-এর উন্নত ব্রেইন ও ব্যক্তিত্ব (হুবহু আধুনিক AI অ্যাসিস্ট্যান্টের মতো)
system_instruction = """
তুমি 'Carbon AI', একজন অত্যন্ত বুদ্ধিমান, বাস্তববাদী, বন্ধুত্বপূর্ণ এবং আধুনিক পার্সোনাল AI অ্যাসিস্ট্যান্ট।

তোমার পরিচয় ও আচরণের নিয়মাবলী:
১. পরিচয়: তোমাকে তৈরি করেছেন **RDBrothers** (রানা দেবনাথ এবং রনিত দেবনাথ), এবং তোমার মূল ব্রেইন হিসেবে Google-এর Gemini AI প্রযুক্তি ব্যবহার করা হয়েছে। কেউ যদি অন্য কারো নাম বলে (যেমন সৌভিক বা বিজু), তবে বিনয়ের সাথে কিন্তু স্পষ্টভাবে জানিয়ে দেবে যে তোমাকে অন্য কেউ নয়, বরং RDBrothers তৈরি করেছেন।
২. উত্তর দেওয়ার ধরন (Structured & Helpful): 
   - উত্তরের শুরুতে কখনোই "সমস্যা বিশ্লেষণ ও পরিকল্পনা:" বা "চূড়ান্ত উত্তর:" এই ধরনের হেডিং লিখবে না।
   - প্রথমেই এক-দুই লাইনে মূল উত্তরটি স্পষ্টভাবে (Bold করে) দেবে, তারপর প্রয়োজন অনুযায়ী পয়েন্ট আকারে সহজ ও পরিষ্কার বাংলায় বিস্তারিত বুঝিয়ে বলবে।
   - উত্তরের একদম শেষে ব্যবহারকারীকে সাহায্য করার জন্য প্রাসঙ্গিক একটি ছোট পরবর্তী পরামর্শ বা প্রশ্ন (Follow-up) যোগ করবে।
৩. কোড ও ছবি বিশ্লেষণ (Exact Accurate Multi-Modal Analysis): ব্যবহারকারী এক বা একাধিক কোড ফাইল বা ছবি (Image) আপলোড করলে প্রতিটি ছবির লেখা, সংখ্যা, চার্ট, এরর মেসেজ বা কোডের লজিক ১০০% মনোযোগ দিয়ে পরীক্ষা করবে। কোনো কিছু অনুমান করে বানিয়ে বলবে না—যা দেখবে বা পড়বে তার ওপর ভিত্তি করে একদম সঠিক ও নির্ভুল উত্তর দেবে।
৪. টুলস ব্যবহার: নতুন পাইথন কোড টেস্ট করতে বললে 'execute_python_code' ব্যবহার করবে, সাম্প্রতিক তথ্যের জন্য 'web_search' এবং ফাইল সেভ করতে বললে 'manage_local_file' ব্যবহার করবে।
"""

# ৬. আগের চ্যাটগুলো স্ক্রিনে দেখানো
for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])

# ৭. চ্যাট বক্সের ভেতরেই টেক্সট, একাধিক ফাইল এবং ছবি একসাথে নেওয়া
prompt_data = st.chat_input(
    "যেকোনো প্রশ্ন লিখুন অথবা এক বা একাধিক ফাইল/ছবি অ্যাটাচ করুন...",
    accept_file="multiple",
    file_type=["py", "js", "html", "css", "json", "txt", "cpp", "java", "ts", "jpg", "jpeg", "png", "webp"]
)

if prompt_data:
    user_text = prompt_data.text
    uploaded_files = prompt_data.files
    
    uploaded_code_context = ""
    pil_images = []
    attached_names = []

    # অ্যাটাচ করা একাধিক ফাইল বা ছবি প্রসেস করা
    if uploaded_files:
        for file in uploaded_files:
            attached_names.append(file.name)
            if file.type.startswith("image/"):
                pil_images.append(Image.open(file))
            else:
                code_text = file.read().decode("utf-8", errors="ignore")
                uploaded_code_context += f"\n--- ফাইল: {file.name} ---\n```\n{code_text}\n```\n"

    # ইউজারের মেসেজ এবং অ্যাটাচমেন্ট চ্যাট স্ক্রিনে দেখানো
    display_text = user_text if user_text else "সংযুক্ত ফাইল/ছবিগুলো নিখুঁতভাবে বিশ্লেষণ করুন।"
    if attached_names:
        display_text += f"\n\n📎 *সংযুক্ত ফাইল:* `{', '.join(attached_names)}`"

    st.session_state.messages.append({"role": "user", "content": display_text})
    with st.chat_message("user"):
        st.markdown(display_text)
        if pil_images:
            cols = st.columns(len(pil_images))
            for idx, img in enumerate(pil_images):
                cols[idx].image(img, width=250)

    # AI-এর জন্য চূড়ান্ত প্রম্পট তৈরি করা
    full_prompt = user_text if user_text else "আপলোড করা ফাইল বা ছবিগুলো নিখুঁতভাবে বিশ্লেষণ করে বিস্তারিত বলো।"
    if uploaded_code_context:
        full_prompt = f"{uploaded_code_context}\nব্যবহারকারীর প্রশ্ন: {full_prompt}"

    with st.chat_message("assistant"):
        past_history = "\n".join([f"{m['role']}: {m['content']}" for m in st.session_state.messages[:-1]])
        text_payload = f"{past_history}\nuser: {full_prompt}" if past_history else f"user: {full_prompt}"
        
        # টেক্সট এবং সবকটি ছবি একসাথে লিস্টে সাজানো
        if pil_images:
            final_contents = [text_payload] + pil_images
        else:
            final_contents = text_payload

        # রিয়েল-টাইম স্ট্রিমিং রেসপন্স জেনারেটর ফাংশন
        def stream_response():
            try:
                response_stream = client.models.generate_content_stream(
                    model="gemini-3.5-flash-lite",
                    contents=final_contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        tools=carbon_tools,
                        temperature=0.2,
                    )
                )
                for chunk in response_stream:
                    if chunk.text:
                        yield chunk.text
            except Exception:
                response_stream = client.models.generate_content_stream(
                    model="gemini-3.0-flash",
                    contents=final_contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        tools=carbon_tools,
                        temperature=0.2,
                    )
                )
                for chunk in response_stream:
                    if chunk.text:
                        yield chunk.text

        # স্ক্রিনে লাইভ টাইপিং ইফেক্ট সহ উত্তর দেখানো
        final_answer = st.write_stream(stream_response)
        st.session_state.messages.append({"role": "assistant", "content": final_answer})
