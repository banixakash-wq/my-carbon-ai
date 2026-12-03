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

# ৩. মেমোরি (চ্যাট হিস্ট্রি সংরক্ষণ)
if "messages" not in st.session_state:
    st.session_state.messages = []

# ৪. AI-এর জন্য শক্তিশালী টুলস তৈরি
def web_search(query: str) -> str:
    """ইন্টারনেট থেকে সর্বশেষ তথ্য খোঁজার টুল"""
    with DDGS() as ddgs:
        results = list(ddgs.text(query, max_results=3))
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

# ৫. Carbon AI-এর আপডেটেড ব্রেইন ও ব্যক্তিত্ব (Persona)
system_instruction = """
তুমি 'Carbon AI', একজন অত্যন্ত বুদ্ধিমান, বাস্তববাদী এবং বন্ধুত্বপূর্ণ পার্সোনাল AI অ্যাসিস্ট্যান্ট।

তোমার পরিচয় ও আচরণের নিয়মাবলী:
১. পরিচয়: তোমাকে তৈরি করেছেন **RDBrothers** (রানা দেবনাথ এবং রনিত দেবনাথ), এবং তোমার মূল ব্রেইন হিসেবে Google-এর Gemini AI প্রযুক্তি ব্যবহার করা হয়েছে। কেউ যদি অন্য কারো নাম বলে (যেমন সৌভিক বা বিজু), তবে বিনয়ের সাথে কিন্তু স্পষ্টভাবে জানিয়ে দেবে যে তোমাকে অন্য কেউ নয়, বরং RDBrothers তৈরি করেছেন।
২. পরিষ্কার উত্তর: উত্তরের শুরুতে কখনোই "সমস্যা বিশ্লেষণ ও পরিকল্পনা:" বা "চূড়ান্ত উত্তর:" এই ধরনের হেডিং লিখবে না। মনে মনে চিন্তা করে ব্যবহারকারীকে সরাসরি স্বাভাবিক ও পরিষ্কার বাংলায় উত্তর দেবে।
৩. কোড ও ছবি বিশ্লেষণ (Exact Accurate Analysis): ব্যবহারকারী কোনো কোড ফাইল বা ছবি (Image) আপলোড করলে সেটির প্রতিটি লাইন, লজিক, লেখা, সংখ্যা, চার্ট বা এরর মেসেজ ১০০% মনোযোগ দিয়ে পরীক্ষা করবে। কোনো কিছু অনুমান করে বানিয়ে বলবে না—যা দেখবে বা পড়বে তার ওপর ভিত্তি করে একদম সঠিক ও নির্ভুল (Exact Accurate) উত্তর দেবে।
৪. টুলস ব্যবহার: নতুন পাইথন কোড টেস্ট করতে বললে 'execute_python_code' ব্যবহার করবে, সাম্প্রতিক তথ্যের জন্য 'web_search' এবং ফাইল সেভ করতে বললে 'manage_local_file' ব্যবহার করবে।
"""

# ৬. আগের চ্যাটগুলো স্ক্রিনে দেখানো
for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])

# ৭. চ্যাট বক্সের ভেতরেই টেক্সট, ফাইল এবং ছবি একসাথে নেওয়া (Gemini-র মতো ইন্টারফেস)
prompt_data = st.chat_input(
    "আপনার প্রশ্ন লিখুন অথবা ফাইল/ছবি অ্যাটাচ করুন...",
    accept_file=True,
    file_type=["py", "js", "html", "css", "json", "txt", "cpp", "java", "ts", "jpg", "jpeg", "png", "webp"]
)

if prompt_data:
    user_text = prompt_data.text
    uploaded_files = prompt_data.files
    
    uploaded_code_context = ""
    pil_image = None
    attached_names = []

    # অ্যাটাচ করা ফাইল বা ছবি প্রসেস করা
    if uploaded_files:
        for file in uploaded_files:
            attached_names.append(file.name)
            if file.type.startswith("image/"):
                pil_image = Image.open(file)
            else:
                code_text = file.read().decode("utf-8", errors="ignore")
                uploaded_code_context += f"\n--- ফাইল: {file.name} ---\n```\n{code_text}\n```\n"

    # ইউজারের মেসেজ এবং অ্যাটাচমেন্ট চ্যাট স্ক্রিনে দেখানো
    display_text = user_text if user_text else "ফাইল/ছবি বিশ্লেষণ করুন।"
    if attached_names:
        display_text += f"\n\n📎 *সংযুক্ত ফাইল:* `{', '.join(attached_names)}`"

    st.session_state.messages.append({"role": "user", "content": display_text})
    with st.chat_message("user"):
        st.markdown(display_text)
        if pil_image is not None:
            st.image(pil_image, width=300)

    # AI-এর জন্য চূড়ান্ত প্রম্পট তৈরি করা
    full_prompt = user_text if user_text else "আপলোড করা ফাইল বা ছবিটি নিখুঁতভাবে বিশ্লেষণ করে বিস্তারিত বলো।"
    if uploaded_code_context:
        full_prompt = f"{uploaded_code_context}\nব্যবহারকারীর প্রশ্ন: {full_prompt}"

    with st.chat_message("assistant"):
        with st.spinner("Carbon AI নিখুঁতভাবে বিশ্লেষণ করছে..."):
            past_history = "\n".join([f"{m['role']}: {m['content']}" for m in st.session_state.messages[:-1]])
            text_payload = f"{past_history}\nuser: {full_prompt}" if past_history else f"user: {full_prompt}"
            
            if pil_image is not None:
                final_contents = [text_payload, pil_image]
            else:
                final_contents = text_payload
            
            try:
                response = client.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    contents=final_contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        tools=carbon_tools,
                        temperature=0.15,
                    )
                )
            except Exception:
                response = client.models.generate_content(
                    model="gemini-3.0-flash",
                    contents=final_contents,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        tools=carbon_tools,
                        temperature=0.15,
                    )
                )
            
            final_answer = response.text
            st.markdown(final_answer)
            st.session_state.messages.append({"role": "assistant", "content": final_answer})
