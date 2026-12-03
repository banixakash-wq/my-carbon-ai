import os
import subprocess
import streamlit as st
from ddgs import DDGS
from google import genai
from google.genai import types

# ১. Render এবং Streamlit উভয় জায়গা থেকেই API Key নেওয়ার ব্যবস্থা (বাড়তি স্পেস/কোটেশন পরিষ্কার সহ)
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

# ৫. Carbon AI-এর মূল ব্রেইন ও ইন্সট্রাকশন
system_instruction = """
তুমি একটি অত্যন্ত বুদ্ধিমান এবং স্বয়ংক্রিয় 'Carbon AI' অ্যাসিস্ট্যান্ট। 
যেকোনো কাজের ক্ষেত্রে নিচের নিয়মগুলো কঠোরভাবে মেনে চলবে:
১. সরাসরি উত্তর না দিয়ে প্রথমে সমস্যাটি গভীরভাবে বিশ্লেষণ করো এবং ধাপে ধাপে পরিকল্পনা করো।
২. যদি কোনো কোড লিখতে বলা হয়, তবে 'execute_python_code' টুল ব্যবহার করে কোডটি রান করে দেখবে কোনো এরর আছে কি না।
৩. এরর পেলে নিজেই কোডটি সংশোধন করে আবার রান করবে, যতক্ষণ না নিখুঁত আউটপুট আসে।
৪. সাম্প্রতিক তথ্যের প্রয়োজন হলে 'web_search' টুল ব্যবহার করবে এবং ফাইল সেভ করতে বললে 'manage_local_file' ব্যবহার করবে।
৫. সবশেষে ব্যবহারকারীকে সহজ ও পরিষ্কার বাংলায় চূড়ান্ত উত্তর দেবে।
"""

# ৬. আগের চ্যাটগুলো স্ক্রিনে দেখানো
for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        st.markdown(msg["content"])

# ৭. ইউজারের নতুন প্রশ্ন নেওয়া ও সমাধান করা
if user_input := st.chat_input("আপনার যেকোনো জটিল কাজ বা কোডিং সমস্যা লিখুন..."):
    st.session_state.messages.append({"role": "user", "content": user_input})
    with st.chat_message("user"):
        st.markdown(user_input)

    with st.chat_message("assistant"):
        with st.spinner("Carbon AI গভীরভাবে চিন্তা করছে এবং টুলস ব্যবহার করে কাজ যাচাই করছে..."):
            chat_history = "\n".join([f"{m['role']}: {m['content']}" for m in st.session_state.messages])
            
            # প্রধান মডেল ব্যস্ত থাকলে অটোমেটিক ব্যাকআপ মডেলে সুইচ করার ব্যবস্থা
            try:
                response = client.models.generate_content(
                    model="gemini-3.5-flash-lite",
                    contents=chat_history,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        tools=carbon_tools,
                        temperature=0.2,
                    )
                )
            except Exception:
                response = client.models.generate_content(
                    model="gemini-3.0-flash",
                    contents=chat_history,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        tools=carbon_tools,
                        temperature=0.2,
                    )
                )
            
            final_answer = response.text
            st.markdown(final_answer)
            st.session_state.messages.append({"role": "assistant", "content": final_answer})
